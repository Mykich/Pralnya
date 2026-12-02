"""
Ранкове зведення для адміністратора і контроль терміну виконання.

Правила (docs/BUSINESS_MODEL.md, рішення 2026-11-26):
  * Працюємо Пн–Сб, неділя — вихідний.
  * Приймання: Пн–Пт до 19:00, Сб до 17:00. Речі, передані пізніше, — наступного робочого дня.
  * Термін — «до вечора наступного робочого дня» після дня приймання.

Тут лише чисті функції (без Telegram і Google), щоб їх можна було перевірити окремо.
Дата замовлення в Лист1 буває «2026-12-01», «2026-12-01 10:00» або старе «08.09.2026».
"""

from datetime import date, datetime, timedelta, time
from html import escape
from typing import Optional

SUNDAY = 6
CUTOFF = {5: time(17, 0)}  # субота; решта робочих днів — 19:00
DEFAULT_CUTOFF = time(19, 0)
FINISHED = ("✅ Виконано", "❌ Скасовано")
MAX_LINES = 12


def parse_dt(value) -> Optional[datetime]:
    raw = str(value or "").strip()
    for text, fmt in ((raw[:16], "%Y-%m-%d %H:%M"), (raw[:10], "%Y-%m-%d"),
                      (raw[:16], "%d.%m.%Y %H:%M"), (raw[:10], "%d.%m.%Y")):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def next_working_day(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() == SUNDAY:
        d += timedelta(days=1)
    return d


def intake_day(dt: datetime) -> date:
    """День, коли замовлення фактично прийняте в роботу (з урахуванням відсічки і неділі)."""
    d = dt.date()
    cutoff = CUTOFF.get(d.weekday(), DEFAULT_CUTOFF)
    has_time = dt.time() != time(0, 0)
    if d.weekday() == SUNDAY or (has_time and dt.time() >= cutoff):
        return next_working_day(d)
    return d


def due_day(dt: datetime) -> date:
    """«До вечора наступного робочого дня» після дня приймання."""
    return next_working_day(intake_day(dt))


def _col(headers, name):
    try:
        return headers.index(name)
    except ValueError:
        return None


def _get(row, idx):
    return row[idx].strip() if idx is not None and idx < len(row) and row[idx] else ""


def laundry_orders(values: list) -> list:
    """Рядки Лист1 -> список словників активних замовлень (без виконаних і скасованих)."""
    if not values:
        return []
    h = values[0]
    cols = {k: _col(h, v) for k, v in {
        "date": "Дата", "name": "Ім'я", "phone": "Телефон", "apartment": "Квартира", "items": "Речі",
        "time": "Час", "status": "Статус", "number": "Номер замовлення", "cancel": "Скасування",
    }.items()}
    out = []
    for row in values[1:]:
        status = _get(row, cols["status"]) or "Очікує"
        if status in FINISHED or _get(row, cols["cancel"]):
            continue
        dt = parse_dt(_get(row, cols["date"]))
        if not dt:
            continue
        out.append({k: _get(row, i) for k, i in cols.items()} | {"status": status, "dt": dt, "due": due_day(dt)})
    return out


def _line(o: dict) -> str:
    who = escape(o["name"] or "—")
    apt = f", кв. {escape(o['apartment'])}" if o["apartment"] else ""
    when = f" · {escape(o['time'])}" if o["time"] else ""
    return f"• {escape(o['number'] or '—')} — {who}{apt}{when}"


def _block(title: str, orders: list) -> list:
    if not orders:
        return []
    lines = [f"\n<b>{title}</b> ({len(orders)})"]
    lines += [_line(o) for o in orders[:MAX_LINES]]
    if len(orders) > MAX_LINES:
        lines.append(f"…і ще {len(orders) - MAX_LINES}")
    return lines


def morning_digest(orders_values: list, atelier_rows: list, b2b_rows: list, today: date) -> str:
    orders = laundry_orders(orders_values)
    waiting = [o for o in orders if o["status"] == "Очікує"]
    in_work = [o for o in orders if o["status"] != "Очікує"]
    overdue = [o for o in in_work if o["due"] < today]
    due_today = [o for o in in_work if o["due"] == today]
    atelier_new = [r for r in atelier_rows if (r[6].strip() if len(r) > 6 and r[6] else "Нова") == "Нова"]
    b2b_new = [r for r in b2b_rows if (r[9].strip() if len(r) > 9 and r[9] else "Нова заявка") == "Нова заявка"]

    lines = [f"☀️ <b>План на {today.strftime('%d.%m')}</b>"]
    lines += _block("⚠️ Прострочені — мали бути готові раніше", overdue)
    lines += _block("🌙 Повернути сьогодні ввечері (термін сьогодні)", due_today)
    lines += _block("🧺 Забрати / чекаємо речі («Очікує»)", waiting)
    other = len(in_work) - len(overdue) - len(due_today)
    if other:
        lines.append(f"\n🔄 Ще в роботі з терміном пізніше: {other}")
    if atelier_new:
        lines.append(f"\n✂️ Нові заявки ательє: {len(atelier_new)}")
    if b2b_new:
        lines.append(f"🏢 Нові B2B-заявки: {len(b2b_new)}")
    if len(lines) == 1:
        lines.append("\nАктивних замовлень і нових заявок немає.")
    return "\n".join(lines)


def evening_check(orders_values: list, today: date) -> str:
    """Що мало бути готове сьогодні (або раніше), але ще не «✅ Виконано». Порожній рядок — усе гаразд."""
    late = [o for o in laundry_orders(orders_values) if o["status"] != "Очікує" and o["due"] <= today]
    if not late:
        return ""
    lines = ["⏰ <b>Термін сьогодні, а замовлення ще не виконані</b>"]
    lines += _block("Перевірити й повернути клієнтам до вечора", late)[1:]
    return "\n".join(lines)
