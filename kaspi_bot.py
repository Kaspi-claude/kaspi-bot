"""Kaspi Profit Bot: считает прибыль по заказам Kaspi и шлёт отчёты в Telegram.
Режим «только чтение»: в кабинете Kaspi ничего не меняется.

Запуск: python kaspi_bot.py test | check | report
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

# ====================== НАСТРОЙКИ ======================
KASPI_COMMISSION = 0.125   # комиссия Kaspi 12,5%
TAX = 0.02                 # налог ИП на упрощёнке (Жамбылская обл.) 2%

# (слово для поиска в названии товара без пробелов и дефисов, красивое имя, себестоимость в тенге)
PRODUCTS = [
    ("nv10", "NOVIS NV-010 серый", 70000),
    ("nv20", "Кухонный комбайн NOVIS NV-020 темно-серый", 60000),
    ("повербанк", "Повербанк", 5000),
    ("powerbank", "Повербанк", 5000),
]
# ========================================================

TZ = ZoneInfo("Asia/Almaty")
BASE = "https://kaspi.kz/shop/api/v2"
STATES = ["NEW", "SIGN_REQUIRED", "PICKUP", "DELIVERY", "KASPI_DELIVERY", "ARCHIVE"]
STATE_FILE = "sent_orders.json"
LOOKBACK_DAYS = 3  # Kaspi разрешает запрашивать не больше 14 дней за раз

KASPI_TOKEN = os.environ.get("KASPI_TOKEN", "")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")


def money(x):
    return f"{x:,.0f}".replace(",", " ") + " ₸"


def kaspi_get(path, params=None):
    headers = {
        "X-Auth-Token": KASPI_TOKEN,
        "Content-Type": "application/vnd.api+json",
        "Accept": "application/vnd.api+json",
    }
    last_err = None
    for attempt in range(3):
        try:
            r = requests.get(f"{BASE}{path}", headers=headers, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            last_err = f"HTTP {r.status_code}: {r.text[:300]}"
        except requests.RequestException as e:
            last_err = str(e)
        time.sleep(3)
    raise RuntimeError(f"Ошибка запроса к Kaspi {path}: {last_err}")


def telegram(text):
    if not TG_TOKEN or not TG_CHAT:
        print("[Telegram не настроен]\n" + text)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT, "text": text},
        timeout=30,
    )
    if r.status_code != 200:
        print("Ошибка Telegram:", r.status_code, r.text[:300])


def fetch_orders(since, until):
    """Возвращает список заказов (без дублей) за период."""
    since_ms = int(since.timestamp() * 1000)
    until_ms = int(until.timestamp() * 1000)
    found = {}
    for state in STATES:
        page = 0
        while True:
            data = kaspi_get("/orders", {
                "page[number]": page,
                "page[size]": 100,
                "filter[orders][state]": state,
                "filter[orders][creationDate][$ge]": since_ms,
                "filter[orders][creationDate][$le]": until_ms,
            })
            for o in data.get("data", []):
                found[o["id"]] = o
            page_count = (data.get("meta") or {}).get("pageCount", 1)
            page += 1
            if page >= page_count:
                break
    return list(found.values())


def is_active(order):
    a = order.get("attributes", {})
    status = (a.get("status") or "").upper()
    return not ("CANCEL" in status or "RETURN" in status)


def match_product(name):
    norm = re.sub(r"[\s\-_]", "", (name or "").lower())
    for key, pretty, cost in PRODUCTS:
        if key in norm:
            return pretty, cost
    return None, None


def get_entries(order_id, debug=False):
    data = kaspi_get(f"/orders/{order_id}/entries", {"include": "product"})
    if debug:
        print("СЫРОЙ ОТВЕТ ПО СОСТАВУ ЗАКАЗА (для проверки):")
        print(json.dumps(data, ensure_ascii=False, indent=2)[:3000])
    included = {(i.get("type"), i.get("id")): i for i in data.get("included", [])}
    result = []
    for e in data.get("data", []):
        a = e.get("attributes", {})
        qty = a.get("quantity") or 1
        total = a.get("totalPrice")
        if total is None:
            total = (a.get("basePrice") or 0) * qty
        name = None
        prod = ((e.get("relationships") or {}).get("product") or {}).get("data") or {}
        inc = included.get((prod.get("type"), prod.get("id")))
        if inc:
            name = (inc.get("attributes") or {}).get("name")
        if not name:
            offer = a.get("offer")
            name = (offer.get("name") if isinstance(offer, dict) else None) or a.get("name")
        result.append({"name": name or "Без названия", "qty": qty, "total": float(total)})
    return result


def calc_profit(entries):
    """Возвращает (строки, выручка, прибыль, есть_неизвестные_товары)."""
    lines, revenue, profit, unknown = [], 0.0, 0.0, False
    for e in entries:
        pretty, cost = match_product(e["name"])
        rev = e["total"]
        fee = rev * KASPI_COMMISSION
        tax = rev * TAX
        revenue += rev
        if cost is None:
            unknown = True
            lines.append(f"{e['name']} × {e['qty']}: {money(rev)} (нет себестоимости!)")
            continue
        p = rev - fee - tax - cost * e["qty"]
        profit += p
        margin = p / rev * 100 if rev else 0
        lines.append(f"{pretty} × {e['qty']}: {money(rev)}, прибыль {money(p)} ({margin:.0f}%)")
    return lines, revenue, profit, unknown


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, encoding="utf-8") as f:
        return set(json.load(f).get("codes", []))


def save_state(codes):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"codes": sorted(codes)[-500:]}, f, ensure_ascii=False)


def mode_check():
    now = datetime.now(TZ)
    orders = fetch_orders(now - timedelta(days=LOOKBACK_DAYS), now)
    sent = load_state()
    first_run = sent is None
    sent = sent or set()
    new_count = 0
    for o in sorted(orders, key=lambda x: x["attributes"].get("creationDate", 0)):
        code = str(o["attributes"].get("code") or o["id"])
        if code in sent or not is_active(o):
            continue
        sent.add(code)
        if first_run:
            continue
        lines, revenue, profit, unknown = calc_profit(get_entries(o["id"]))
        msg = f"🆕 Новый заказ №{code}\n" + "\n".join(lines)
        if not unknown:
            msg += f"\nИтого прибыль: {money(profit)}"
        telegram(msg)
        new_count += 1
    save_state(sent)
    if first_run:
        telegram(f"✅ Бот запущен. Заказов за последние {LOOKBACK_DAYS} дня: {len(sent)}. "
                 "Дальше буду присылать только новые.")
    print(f"Проверка завершена. Новых заказов: {new_count}")


def mode_report():
    now = datetime.now(TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    orders = [o for o in fetch_orders(start, now) if is_active(o)]
    total_rev = total_profit = 0.0
    per_product = {}
    unknown_any = False
    for o in orders:
        for e in get_entries(o["id"]):
            _, rev, profit, unknown = calc_profit([e])
            pretty, _ = match_product(e["name"])
            key = pretty or e["name"]
            per_product[key] = per_product.get(key, 0) + e["qty"]
            total_rev += rev
            total_profit += profit
            unknown_any = unknown_any or unknown
    text = (f"📊 Итог за {now.strftime('%d.%m.%Y')}\n"
            f"Заказов: {len(orders)}\n"
            f"Выручка: {money(total_rev)}\n"
            f"Чистая прибыль: {money(total_profit)}")
    if per_product:
        text += "\n\nПродано:\n" + "\n".join(f"• {k}: {v} шт" for k, v in per_product.items())
    if unknown_any:
        text += "\n\n⚠️ Есть товары без себестоимости, прибыль занижена."
    telegram(text)


def mode_test():
    now = datetime.now(TZ)
    orders = fetch_orders(now - timedelta(days=LOOKBACK_DAYS), now)
    print(f"Связь с Kaspi работает. Заказов за {LOOKBACK_DAYS} дня: {len(orders)}")
    if orders:
        get_entries(orders[0]["id"], debug=True)
    telegram(f"✅ Тест: Telegram и Kaspi подключены. Заказов за {LOOKBACK_DAYS} дня: {len(orders)}")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    if not KASPI_TOKEN:
        sys.exit("Не задан KASPI_TOKEN")
    {"check": mode_check, "report": mode_report, "test": mode_test}[mode]()
