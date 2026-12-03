"""
Абонемент «Private» (рішення власника 2026-12-03, Pralnya/docs/PRICING.md, розділ 7).

Той самий файл лежить у двох репозиторіях: mini/abonement.py (API) і Pralnya/abonement.py (бот).
Змінюєте логіку — змініть обидва.

Де зберігаються дані (Google Sheet «Pralnya»):
  • Clients, колонка «subscription» — рівень абонемента (2500 або 5000), порожньо = немає;
    колонка «subscription_expires» — до якої дати сплачено (ДД.ММ.РРРР).
  • Лист «💳 Баланс» — журнал руху грошей: оплата / поповнення (+), списання за замовлення
    та повернення (−). Баланс клієнта = сума колонки «Сума» по його telegram_id.
    Окремої колонки «Баланс» немає навмисно: журнал — єдине джерело, розходитись нічому.

Правила:
  • знижка рівня діє, поки абонемент активний: сплачено до дати >= сьогодні,
    або залишок на балансі більший за pause_multiplier місячних платежів (платіж «на паузі»);
  • клієнт отримує більшу зі знижок: рівень абонемента або Pralnya Club за накопиченням;
  • при «✅ Виконано» сума замовлення списується з балансу (скільки є), решту клієнт доплачує.
"""

from datetime import date, datetime
import calendar
import re

BALANCE_SHEET = "💳 Баланс"
BALANCE_HEADERS = [
    "Дата", "telegram_id", "Ім'я", "Телефон", "Операція", "Сума",
    "Замовлення", "Спосіб оплати", "Хто вніс", "Коментар",
]
COL_TG, COL_OP, COL_SUM, COL_ORDER = 1, 4, 5, 6  # індекси в рядку журналу

OP_PAYMENT = "Оплата абонемента"
OP_TOPUP = "Поповнення"
OP_DEBIT = "Списання"
OP_REFUND = "Повернення"

CLIENT_TIER_COL = "subscription"
CLIENT_EXPIRES_COL = "subscription_expires"

DEFAULT_PRIVATE = {
    "name": "Абонемент Private",
    "pause_multiplier": 2,
    "tiers": [
        {"amount": 2500, "discount": 5, "windows_per_week": 1,
         "free": ["виведення плям", "кондиціонування"]},
        {"amount": 5000, "discount": 10, "windows_per_week": 2,
         "free": ["виведення плям", "кондиціонування", "дрібний ремонт (ґудзик, шов)"]},
    ],
}


def private_config(price_data=None) -> dict:
    cfg = (price_data or {}).get("private") or {}
    return cfg if cfg.get("tiers") else DEFAULT_PRIVATE


def tier_by_amount(amount, price_data=None):
    for tier in private_config(price_data)["tiers"]:
        if int(tier["amount"]) == int(amount or 0):
            return tier
    return None


def money(value) -> str:
    """2500 -> «2 500»."""
    return f"{int(round(value)):,}".replace(",", " ")


def tier_label(amount) -> str:
    return f"Private {money(amount)}"


def parse_amount(value) -> float:
    """Сума з таблиці в будь-якому вигляді: 1200, "720,00", "1 910,00", "-450 ₴" -> float."""
    text = str(value or "").replace(" ", "").replace(" ", "")
    text = re.sub(r"[^0-9,.\-]", "", text).replace(",", ".")
    if text.count(".") > 1:
        head, _, tail = text.rpartition(".")
        text = head.replace(".", "") + "." + tail
    try:
        return float(text) if text not in ("", "-", ".") else 0.0
    except ValueError:
        return 0.0


def parse_date(value):
    text = str(value or "").strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def fmt_date(d) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def add_month(d: date) -> date:
    """31.01 -> 28/29.02; 15.12 -> 15.01."""
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return d.replace(year=year, month=month, day=min(d.day, calendar.monthrange(year, month)[1]))


def next_paid_until(current_expires, today: date) -> date:
    """Оплата продовжує абонемент на місяць: від дати оплаченого кінця, якщо вона ще не минула, інакше від сьогодні."""
    base = current_expires if current_expires and current_expires >= today else today
    return add_month(base)


def _rows(values):
    """Рядки журналу без заголовка."""
    if not values:
        return []
    return values[1:] if values and values[0] and values[0][0] == BALANCE_HEADERS[0] else values


def balance_of(values, telegram_id) -> float:
    tg = str(telegram_id or "").strip()
    if not tg:
        return 0.0
    total = 0.0
    for row in _rows(values):
        if len(row) > COL_SUM and str(row[COL_TG]).strip() == tg:
            total += parse_amount(row[COL_SUM])
    return round(total, 2)


def debit_for_order(values, order_number):
    """Сума, вже списана за це замовлення (додатне число), або None, якщо списання не було."""
    num = str(order_number or "").strip()
    if not num:
        return None
    found = None
    for row in _rows(values):
        if len(row) > COL_ORDER and row[COL_OP] == OP_DEBIT and str(row[COL_ORDER]).strip() == num:
            found = (found or 0) + abs(parse_amount(row[COL_SUM]))
    return found


def status(client: dict, balance: float, today: date, price_data=None) -> dict:
    """
    Стан абонемента клієнта. client — рядок листа Clients як dict (get_all_records).
    Повертає: tier (dict|None), amount, label, active, paused, expires (date|None), balance, discount.
    """
    client = client or {}
    amount = int(parse_amount(client.get(CLIENT_TIER_COL, "")))
    tier = tier_by_amount(amount, price_data) if amount else None
    expires = parse_date(client.get(CLIENT_EXPIRES_COL, ""))
    result = {
        "tier": tier, "amount": amount if tier else 0, "label": tier_label(amount) if tier else "",
        "active": False, "paused": False, "expires": expires, "balance": balance, "discount": 0,
    }
    if not tier:
        return result
    multiplier = private_config(price_data).get("pause_multiplier", 2)
    result["paused"] = balance > multiplier * amount
    result["active"] = result["paused"] or bool(expires and expires >= today)
    result["discount"] = int(tier["discount"]) if result["active"] else 0
    return result


def best_discount(club_percent: int, abon: dict):
    """(відсоток, назва) — більша зі знижок: Club або абонемент. Знижки не сумуються."""
    abon_percent = (abon or {}).get("discount", 0) or 0
    if abon_percent and abon_percent >= club_percent:
        return abon_percent, f"абонемент {abon['label']}"
    if club_percent:
        return club_percent, "Pralnya Club"
    return 0, ""


def balance_row(telegram_id, name, phone, operation, amount, order_number="", method="", who="", comment="", now=None):
    now = now or datetime.now()
    return [
        now.strftime("%Y-%m-%d %H:%M"), str(telegram_id), name or "", phone or "", operation,
        round(amount, 2), order_number or "", method or "", who or "", comment or "",
    ]


def describe_tiers(price_data=None) -> str:
    """Опис рівнів для клієнта (HTML Telegram)."""
    lines = []
    for t in private_config(price_data)["tiers"]:
        windows = t.get("windows_per_week", 1)
        windows_text = "закріплене вікно забору раз на тиждень" if windows == 1 else f"закріплені вікна забору {windows} рази на тиждень"
        lines.append(f"<b>{tier_label(t['amount'])} грн / місяць</b>")
        lines.append(f"• знижка {t['discount']}% одразу, без накопичення")
        lines.append(f"• {windows_text}")
        if t.get("free"):
            lines.append(f"• без доплати: {', '.join(t['free'])}")
        lines.append("")
    return "\n".join(lines).strip()
