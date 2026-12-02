"""
Розсилки по сегментах і сезонні нагадування (блок В роадмапу, 2026-12-02).

Тут лише чисті функції без Telegram і Google, щоб їх можна було перевірити окремо.
Відписка зберігається в Clients, колонка «Розсилки»: «ні» = клієнт відписався.
Сервісні повідомлення (статус замовлення, нагадування про забір) відписка не зачіпає.
"""

from datetime import date
from typing import Optional

from digest import parse_dt

OPT_OUT_COL = "Розсилки"
OPT_OUT_VALUE = "ні"
CANCELLED = "❌ Скасовано"
ACTIVE_DAYS = 90      # «Замовляли нещодавно»
SLEEPING_DAYS = 30    # «Давно не замовляли»

SEGMENTS = {
    "all": "Усім",
    "active": f"Замовляли за {ACTIVE_DAYS} днів",
    "sleeping": f"Не замовляли {SLEEPING_DAYS}+ днів",
    "new": "Ще не замовляли",
}

UNSUB_TEXT = "🔕 Не надсилати новини"

# Сезонні кампанії: (місяць, день, ключ, сегмент, текст). Бот у цей день о SEASONAL_TIME
# надсилає адміністратору чернетку; клієнтам вона йде лише після кнопки «Надіслати».
SEASONAL = [
    (4, 10, "down", "all",
     "🧥 <b>Сезон пуховиків завершується</b>\n\n"
     "Перш ніж прибрати пуховик до наступної зими, довірте його нам: делікатна аквачистка "
     "з підбором режиму під наповнювач, дбайливе сушіння при низькій температурі.\n\n"
     "Оформіть замовлення в боті — заберемо речі в зручне для Вас вікно."),
    (10, 1, "blankets", "all",
     "🛏 <b>Готуємо дім до холодів</b>\n\n"
     "Ковдри, подушки та пледи після літа варто освіжити до опалювального сезону. "
     "Перемо їх у професійних машинах і дбайливо сушимо.\n\n"
     "Оформіть замовлення в боті — заберемо речі в зручне для Вас вікно."),
    (12, 1, "curtains", "all",
     "✨ <b>Свята вже близько</b>\n\n"
     "Чисті штори, скатертини й постільна білизна — і дім готовий до гостей. "
     "Подбаємо про текстиль, поки Ви займаєтеся приємними справами.\n\n"
     "Оформіть замовлення в боті — заберемо речі в зручне для Вас вікно."),
]


def is_opted_out(client: dict) -> bool:
    return str(client.get(OPT_OUT_COL, "")).strip().lower() == OPT_OUT_VALUE


def last_order_dates(orders: list) -> dict:
    """telegram_id -> дата останнього нескасованого замовлення (з Лист1)."""
    last = {}
    for row in orders:
        tg = str(row.get("telegram_id", "")).strip()
        if not tg or str(row.get("Статус", "")).strip() == CANCELLED:
            continue
        dt = parse_dt(row.get("Дата"))
        if dt and (tg not in last or dt.date() > last[tg]):
            last[tg] = dt.date()
    return last


def segment_ids(clients: list, orders: list, today: date) -> dict:
    """Ключ сегмента -> список telegram_id (без відписаних і без дублів)."""
    last = last_order_dates(orders)
    out = {k: [] for k in SEGMENTS}
    seen = set()
    for c in clients:
        tg = str(c.get("telegram_id", "")).strip()
        if not tg.isdigit() or tg in seen or is_opted_out(c):
            continue
        seen.add(tg)
        out["all"].append(tg)
        d = last.get(tg)
        if d is None:
            out["new"].append(tg)
            continue
        days = (today - d).days
        if days <= ACTIVE_DAYS:
            out["active"].append(tg)
        if days >= SLEEPING_DAYS:
            out["sleeping"].append(tg)
    return out


def campaign_for(today: date) -> Optional[tuple]:
    for month, day, key, segment, text in SEASONAL:
        if (today.month, today.day) == (month, day):
            return key, segment, text
    return None


def campaign_by_key(key: str) -> Optional[tuple]:
    for _, _, k, segment, text in SEASONAL:
        if k == key:
            return k, segment, text
    return None
