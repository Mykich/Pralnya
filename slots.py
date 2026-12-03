"""
Вікна забору речей у ЖК (рішення 2026-11-26): ранок 08:00–09:30, вечір 19:00–20:00, Пн–Сб.
Клієнт обирає вікно кнопкою; текст кнопки записується в «Час» у Лист1, а нагадування
за 30 хв до початку вікна знаходить дату й вікно в цьому тексті (parse_slot).
"""

import re
from datetime import datetime, timedelta, time
from typing import Optional

WEEKDAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
WINDOWS = {
    "ранок": ("", time(8, 0), "08:00–09:30"),
    "вечір": ("", time(19, 0), "19:00–20:00"),
}
LAST_BOOKING_BEFORE = timedelta(hours=1)  # вікно можна обрати не пізніше ніж за годину до початку
BRING_MYSELF = "Принесу сам"
OTHER_TIME = "Інший час"
SLOT_RE = re.compile(r"(\d{2})\.(\d{2}).*?(ранок|вечір)")


def slot_label(day, window: str, today) -> str:
    icon, _, hours = WINDOWS[window]
    name = "Сьогодні" if day == today else ("Завтра" if day == today + timedelta(days=1) else WEEKDAYS_SHORT[day.weekday()])
    return f"{icon} {name} {day.strftime('%d.%m')} · {window} {hours}".strip()


def pickup_slots(now: datetime, count: int = 4) -> list:
    """Найближчі вікна (без неділі і без тих, що починаються менш ніж за годину)."""
    out, day = [], now.date()
    while len(out) < count:
        if day.weekday() != 6:
            for window in ("ранок", "вечір"):
                start = datetime.combine(day, WINDOWS[window][1])
                if start - now >= LAST_BOOKING_BEFORE and len(out) < count:
                    out.append(slot_label(day, window, now.date()))
        day += timedelta(days=1)
    return out


def parse_slot(text: str, now: datetime) -> Optional[datetime]:
    """Початок вікна з тексту «Час» (None — вільний текст). Рік — найближчий до now (грудень → січень)."""
    m = SLOT_RE.search(str(text or ""))
    if not m:
        return None
    day, month, window = int(m.group(1)), int(m.group(2)), m.group(3)
    year = now.year + (1 if month < now.month - 6 else 0)
    try:
        return datetime.combine(datetime(year, month, day).date(), WINDOWS[window][1])
    except ValueError:
        return None


def window_hours(text: str) -> str:
    m = SLOT_RE.search(str(text or ""))
    return WINDOWS[m.group(3)][2] if m else ""
