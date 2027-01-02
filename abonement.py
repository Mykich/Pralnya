"""
«Private» — поповнення балансу зі знижкою одразу (рішення власника 2027-01-02, Pralnya/docs/PRICING.md, розділ 7).
До 2027-01-02 це був щомісячний абонемент, звідси назва файлу й частини функцій.

Той самий файл лежить у двох репозиторіях: mini/abonement.py (API) і Pralnya/abonement.py (бот).
Змінюєте логіку — змініть обидва.

Де зберігаються дані (Google Sheet «Pralnya»):
  • Clients, колонка «subscription» — рівень Private (2500 або 5000), порожньо = немає.
    Колонка «subscription_expires» більше не використовується: терміну в Private немає.
  • Лист «💳 Баланс» — журнал руху грошей: внесення / поповнення (+), списання за замовлення
    та повернення (−). Баланс клієнта = сума колонки «Сума» по його telegram_id.
    Окремої колонки «Баланс» немає навмисно: журнал — єдине джерело, розходитись нічому.

Правила:
  • внесок від 2 500 / 5 000 грн одним платежем одразу дає знижку рівня, без накопичення;
  • терміну дії й щомісячних платежів немає; рівень діє, поки клієнт не забере залишок.
    Коли баланс витрачено на прання, клієнт і так досяг того самого рівня Pralnya Club;
  • клієнт отримує більшу зі знижок: рівень Private або Pralnya Club за накопиченням;
  • при «✅ Виконано» сума замовлення списується з балансу (скільки є), решту клієнт доплачує;
  • повернення: віддаємо весь залишок, рівень закривається, далі знижка лише за Pralnya Club.
"""

from datetime import datetime
import re

BALANCE_SHEET = "💳 Баланс"
BALANCE_HEADERS = [
    "Дата", "telegram_id", "Ім'я", "Телефон", "Операція", "Сума",
    "Замовлення", "Спосіб оплати", "Хто вніс", "Коментар",
]
COL_TG, COL_OP, COL_SUM, COL_ORDER = 1, 4, 5, 6  # індекси в рядку журналу

OP_PAYMENT = "Внесення Private"
OP_TOPUP = "Поповнення"
OP_DEBIT = "Списання"
OP_REFUND = "Повернення"

CLIENT_TIER_COL = "subscription"

DEFAULT_PRIVATE = {
    "name": "Private",
    "tiers": [
        {"amount": 2500, "discount": 5},
        {"amount": 5000, "discount": 10},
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


def tier_for_deposit(amount, price_data=None):
    """Найвищий рівень, на який вистачає внеску: 2500–4999 -> 2500, від 5000 -> 5000, менше -> None."""
    fits = [t for t in private_config(price_data)["tiers"] if int(t["amount"]) <= (amount or 0)]
    return max(fits, key=lambda t: int(t["amount"])) if fits else None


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


def status(client: dict, balance: float, price_data=None) -> dict:
    """
    Стан Private клієнта. client — рядок листа Clients як dict (get_all_records).
    Повертає: tier (dict|None), amount, label, active, balance, discount.
    """
    amount = int(parse_amount((client or {}).get(CLIENT_TIER_COL, "")))
    tier = tier_by_amount(amount, price_data) if amount else None
    return {
        "tier": tier,
        "amount": amount if tier else 0,
        "label": tier_label(amount) if tier else "",
        "active": bool(tier),
        "balance": balance,
        "discount": int(tier["discount"]) if tier else 0,
    }


def best_discount(club_percent: int, abon: dict):
    """(відсоток, назва) — більша зі знижок: Club або Private. Знижки не сумуються."""
    abon_percent = (abon or {}).get("discount", 0) or 0
    if abon_percent and abon_percent >= club_percent:
        return abon_percent, abon["label"]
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
    return "\n".join(
        f"• <b>{money(t['amount'])} грн</b> на баланс — знижка <b>{t['discount']}%</b>"
        for t in private_config(price_data)["tiers"]
    )
