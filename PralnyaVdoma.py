import asyncio
import os
import time

# Час у таблиці, нагадуваннях і графіку роботи — київський (Render працює в UTC).
# На Windows (локальний запуск) TZ не чіпаємо: там CRT не розуміє "Europe/Kyiv".
if os.name != "nt":
    if not os.environ.get("TZ"):
        os.environ["TZ"] = "Europe/Kyiv"
    time.tzset()
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import hashlib
import hmac
import aiohttp
import logging
import traceback
import html
from urllib.parse import quote
import re
import threading
import uvicorn
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import CommandStart, CommandObject
from aiogram.fsm.state import State, StatesGroup, any_state
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from dotenv import load_dotenv
import gspread
from gspread.exceptions import WorksheetNotFound
from oauth2client.service_account import ServiceAccountCredentials
from datetime import datetime, timedelta
from aiogram.filters import Command
from aiogram.types import ReplyKeyboardRemove
from datetime import datetime, timedelta
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, BufferedInputFile, FSInputFile
from aiogram.types import WebAppInfo, MenuButtonWebApp, InputMediaPhoto
from collections import Counter
import intake
app = FastAPI()


DATE_FORMATS = (
    "%Y-%m-%d",
    "%d.%m.%Y",
    "%Y-%m-%d %H:%M",
    "%d.%m.%Y %H:%M",
)


def parse_order_date(value):
    """Преобразует дату заказа в date независимо от исходного формата."""

    text = str(value or "").strip()

    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    return None


origins = [
    "https://mykich.github.io",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {"status": "ok", "message": "Pralnya Vdoma API is running"}
ADMIN_IDS = [987895270]

ORDER_STATUSES = [
    "Очікує",
    "🧺 В роботі",
    "🚚 Доставляється",
    "✅ Виконано",
    "❌ Скасовано",
]

ORDER_COLUMNS = {
    "date": "Дата",
    "name": "Ім'я",
    "phone": "Телефон",
    "apartment": "Квартира",
    "items": "Речі",
    "time": "Час",
    "cancel": "Скасування",
    "subscription": "Підписка",
    "status": "Статус",
    "notified": "Повідомлено",
    "amount": "Сума",
    "photo": "Фото",
    "order_number": "Номер замовлення",
    "last_notified_status": "Останній повідомлений статус",
    "recognized": "Розпізнано",
}

# Тексти для клієнта: без емодзі, лише ✓ у підсумкових статусах (рішення 2026-12-03).
# Ключі — значення статусу в таблиці, їх не змінюємо.
STATUS_MESSAGES = {
    "Очікує": "Ваше замовлення очікує обробки.",
    "🧺 В роботі": "Ваше замовлення вже в роботі.",
    "🚚 Доставляється": "Ваше замовлення вже в дорозі до Вас.",
    "✅ Виконано": "✓ Ваше замовлення виконано. Можете забрати його або очікуйте доставку.",
    "❌ Скасовано": "Ваше замовлення скасовано.",
}

_LEADING_EMOJI = re.compile(
    "^(?:[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF\u2300-\u23FF]\uFE0F?\\s*)+"
)


def client_status(status) -> str:
    """Статус для клієнта без емодзі: «🧺 В роботі» → «В роботі»."""
    return _LEADING_EMOJI.sub("", str(status or "")).strip()

# --- ошибки ---
logging.basicConfig(
    filename="bot_errors.log",
    level=logging.ERROR,
    format="%(asctime)s - %(levelname)s - %(message)s",
    encoding="utf-8",
)

# --- цены ---
# Єдине джерело цін — mini/catalog/prices.json через GET /api/prices (див. prices.py).
# PRICE_LIST / ITEM_ALIASES / PER_KG_ITEMS оновлюються у фоні раз на годину.
from prices import (  # noqa: E402
    PRICE_LIST,
    ATELIER_ITEMS,
    ITEM_ALIASES,
    PER_KG_ITEMS,
    periodic_prices,
    section_lines,
    section_title,
    price_note,
    b2b_text,
    delivery_text,
    inspection_list,
    PRICE_DATA,
)
import abonement  # noqa: E402  абонемент Private (той самий файл, що mini/abonement.py)


def esc(value):
    """Екранує текст клієнта для повідомлень з parse_mode=HTML (символи < > & ламали відправку)."""
    return html.escape(str(value if value is not None else ""), quote=False)


def normalize_phone(phone):
    """Оставляет только цифры номера телефона"""
    return "".join(filter(str.isdigit, str(phone or "")))

def parse_amount(value):
    """
    Сума з таблиці в будь-якому вигляді: 1200, "720,00", "1 910,00", "450 ₴" -> float.
    Некоректне або порожнє значення -> 0.
    """
    text = str(value or "").replace("\u00a0", "").replace(" ", "")
    text = re.sub(r"[^0-9,.\-]", "", text).replace(",", ".")
    if text.count(".") > 1:
        head, _, tail = text.rpartition(".")
        text = head.replace(".", "") + "." + tail
    try:
        return float(text) if text else 0.0
    except ValueError:
        return 0.0


# Pralnya Club — єдина знижка (рішення 2026-11-25).
# Пороги ті самі, що в API Mini App (mini/api.py, get_loyalty_discount).
CLUB_LEVELS = [(2000, 5), (5000, 10)]  # (сума попередніх замовлень, грн; знижка, %)


def get_club_discount_percent(total_spent):
    discount = 0
    for threshold, percent in CLUB_LEVELS:
        if total_spent >= threshold:
            discount = percent
    return discount


def get_client_total_spent(telegram_id, phone):
    """Сума всіх нескасованих замовлень клієнта в «Лист1» (як у кабінеті Mini App)."""
    total = 0.0
    for row in sheet.get_all_values()[1:]:
        if not order_belongs_to(row, telegram_id, phone):
            continue
        status = row[8] if len(row) > 8 else ""
        cancel = row[6] if len(row) > 6 else ""
        if "Скасовано" in status or str(cancel).strip():
            continue
        total += parse_amount(row[10] if len(row) > 10 else "")
    return total


def apply_club_discount(amount, telegram_id, phone):
    """Повертає (сума зі знижкою, відсоток). Помилка читання таблиці -> без знижки."""
    if not amount:
        return amount, 0
    try:
        percent = get_club_discount_percent(get_client_total_spent(telegram_id, phone))
    except Exception:
        logging.error("Не вдалося порахувати знижку Pralnya Club", exc_info=True)
        return amount, 0
    if not percent:
        return amount, 0
    return int(round(amount * (1 - percent / 100))), percent


# --- Абонемент Private (рішення 2026-12-03, docs/PRICING.md розділ 7) ---
# Дані: Clients «subscription» (рівень) і «subscription_expires» (сплачено до),
# журнал руху грошей — лист «💳 Баланс» (див. abonement.py).

def get_balance_ws(create=False):
    try:
        return spreadsheet.worksheet(abonement.BALANCE_SHEET)
    except WorksheetNotFound:
        if not create:
            return None
        ws = spreadsheet.add_worksheet(
            title=abonement.BALANCE_SHEET, rows=1000, cols=len(abonement.BALANCE_HEADERS)
        )
        ws.append_row(abonement.BALANCE_HEADERS)
        ws.freeze(rows=1)
        return ws


def get_balance_values():
    ws = get_balance_ws()
    return ws.get_all_values() if ws else []


def get_abonement(telegram_id, client=None, values=None):
    """Стан абонемента клієнта (abonement.status). Помилка читання -> «немає абонемента»."""
    today = datetime.now().date()
    try:
        if client is None:
            client = get_client_by_telegram_id(telegram_id) or {}
        if values is None:
            values = get_balance_values()
        return abonement.status(client, abonement.balance_of(values, telegram_id), today, PRICE_DATA)
    except Exception:
        logging.error("Не вдалося прочитати абонемент", exc_info=True)
        return abonement.status({}, 0.0, today, PRICE_DATA)


def apply_best_discount(amount, telegram_id, phone):
    """
    Знижка до нового замовлення: більша з Pralnya Club та абонемента Private (не сумуються).
    Повертає (сума зі знижкою, відсоток, назва знижки, стан абонемента).
    """
    abon = get_abonement(telegram_id)
    club = 0
    try:
        club = get_club_discount_percent(get_client_total_spent(telegram_id, phone))
    except Exception:
        logging.error("Не вдалося порахувати знижку Pralnya Club", exc_info=True)
    percent, source = abonement.best_discount(club, abon)
    if not amount or not percent:
        return amount, 0, "", abon
    return int(round(amount * (1 - percent / 100))), percent, source, abon


def set_client_abonement(telegram_id, tier_amount, paid_until):
    """Записує рівень і «сплачено до» в Clients (усі рядки цього telegram_id). Порожні значення = абонемент закрито."""
    headers = sheet_clients.row_values(1)
    tier_col = get_or_create_column(sheet_clients, headers, abonement.CLIENT_TIER_COL) + 1
    exp_col = get_or_create_column(sheet_clients, headers, abonement.CLIENT_EXPIRES_COL) + 1
    ids = sheet_clients.col_values(1)
    found = False
    for row_number, value in enumerate(ids, start=1):
        if row_number > 1 and str(value).strip() == str(telegram_id):
            found = True
            for col, val in ((tier_col, tier_amount), (exp_col, paid_until)):
                sheet_clients.update(
                    range_name=gspread.utils.rowcol_to_a1(row_number, col),
                    values=[[str(val) if val else ""]],
                    value_input_option="RAW",
                )
    return found


def settle_order_from_balance(telegram_id, order_number, amount, name="", phone=""):
    """
    При «✅ Виконано» списує суму замовлення з балансу абонемента (скільки є).
    Повторний виклик для того самого замовлення нічого не списує (перевірка за номером у журналі).
    Повертає (рядок для клієнта, повідомлення адміну або "").
    """
    ws = get_balance_ws()
    if not ws or not telegram_id:
        return "", ""
    values = ws.get_all_values()
    balance = abonement.balance_of(values, telegram_id)
    debit = abonement.debit_for_order(values, order_number)
    admin_text = ""
    if debit is None:
        if balance <= 0 or amount <= 0:
            return "", ""
        debit = min(balance, amount)
        ws.append_row(
            abonement.balance_row(
                telegram_id, name, phone, abonement.OP_DEBIT, -debit, order_number, "Баланс", "бот"
            ),
            value_input_option="USER_ENTERED",
        )
        balance = round(balance - debit, 2)
        admin_text = (
            f"💳 {order_number}: списано з балансу {abonement.money(debit)} грн, "
            f"залишок {abonement.money(balance)} грн"
            + (f", доплата клієнта {abonement.money(amount - debit)} грн" if amount > debit else "")
        )
    to_pay = max(amount - debit, 0)
    client_text = (
        f"\n\nСписано з балансу абонемента: <b>{abonement.money(debit)} грн</b>. "
        f"Залишок: <b>{abonement.money(balance)} грн</b>."
    )
    if to_pay:
        client_text += f"\nДо сплати: <b>{abonement.money(to_pay)} грн</b>."
    return client_text, admin_text


def order_belongs_to(row, telegram_id, phone):
    """Проверяет принадлежность заказа по Telegram ID или телефону."""

    tg = str(telegram_id or "").strip()

    # Основной способ: Telegram ID в колонке P
    if tg and len(row) > 15 and str(row[15]).strip() == tg:
        return True

    # Запасной способ: телефон
    p = normalize_phone(phone)

    if p and len(row) > 2:
        order_phone = normalize_phone(row[2])

        if order_phone and order_phone[-10:] == p[-10:]:
            return True

    return False

# --- конец ---
def is_menu_button(text):
    return text in MENU_BUTTONS


class OrderLaundry(StatesGroup):
    apartment = State()
    items = State()
    photo = State()
    time = State()
    phone = State()


class ConsultationState(StatesGroup):
    atelier = State()
    b2b = State()


class Broadcast(StatesGroup):
    waiting_text = State()
    choose_segment = State()


class Settings(StatesGroup):
    change_welcome = State()


class ChatWithAdmin(StatesGroup):
    waiting_for_message = State()
    waiting_for_admin_reply = State()


class StatusChange(StatesGroup):
    waiting_phone = State()
    waiting_new_status = State()


class News(StatesGroup):
    waiting_text = State()


class ViewOrderPhoto(StatesGroup):
    waiting_order_number = State()


class TeachAI(StatesGroup):
    question = State()
    answer = State()


load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")

# --- AI-консультант ---
# Сам асистент живе в API (репозиторій mini, assistant/brain.py): одна база знань і одна модель
# для бота і Mini App. Бот лише пересилає туди вільні запитання клієнтів.
# Запит підписується TELEGRAM_TOKEN-ом (API знає той самий токен), окремий секрет не потрібен.
AI_URL = os.getenv("AI_URL", "https://mini-mrip.onrender.com/api/ai/bot")
AI_FALLBACK = (
    "Перепрошую, зараз не вдається відповісти. Скористайтеся, будь ласка, меню "
    "або натисніть «Зв’язатися з нами» — адміністратор допоможе."
)


async def ask_assistant(text: str, telegram_id, name: str = "", username: str = "") -> tuple:
    """Питає асистента в API. Повертає (текст, кнопки) або (None, []), якщо API недоступний."""
    signature = hmac.new(
        (TELEGRAM_TOKEN or "").encode(), b"pralnya-ai-bot", hashlib.sha256
    ).hexdigest()
    try:
        timeout = aiohttp.ClientTimeout(total=60)  # з запасом на «пробудження» Render
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                AI_URL,
                json={"message": text, "telegram_id": telegram_id, "name": name, "username": username},
                headers={"X-Bot-Signature": signature},
            ) as resp:
                if resp.status != 200:
                    logging.warning("AI API відповів %s: %s", resp.status, (await resp.text())[:300])
                    return None, []
                data = await resp.json(content_type=None) or {}
                reply = data.get("reply")
                actions = [a for a in (data.get("actions") or []) if a in AI_BUTTONS][:2]
                if isinstance(reply, str) and reply.strip():
                    return reply.strip(), actions
                return None, []
    except Exception as e:
        logging.warning("AI API недоступний: %s: %s", type(e).__name__, e)
        return None, []


# Кнопки під відповіддю асистента: ключ з API -> (підпис, текст кнопки меню, яку вона «натискає»)
AI_BUTTONS = {
    "order": ("Здати речі", "Здати речі"),
    "price": ("Прайс", "Прайс"),
    "atelier": ("Заявка в ательє", "Заявка в ательє"),
    "contact": ("Написати адміністратору", "Зв’язатися з нами"),
}


def ai_buttons_kb(actions):
    if not actions:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=AI_BUTTONS[a][0], callback_data=f"ai:{a}") for a in actions
    ]])

scope = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive",
]
creds = ServiceAccountCredentials.from_json_keyfile_name(
    "pralnya-feee1a9984bf.json", scope
)
client_gsheets = gspread.authorize(creds)

spreadsheet = client_gsheets.open("Pralnya")

sheet = spreadsheet.sheet1
atelier_sheet = spreadsheet.worksheet("Atelier")
# Переключаем подключение на новый общий лист
b2b_sheet = spreadsheet.worksheet("B2B_General")

sheet_clients = spreadsheet.worksheet("Clients")
sheet_orders = spreadsheet.worksheet("Лист1")


session = AiohttpSession()
bot = Bot(
    token=TELEGRAM_TOKEN,
    session=session,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())

# Старі підписи клієнтських кнопок (з емодзі, до 2026-12-03). У клієнтів, які давно не
# відкривали бота, ще може висіти стара клавіатура — приводимо натискання до нових назв,
# щоб усі обробники працювали лише з новими підписами.
LEGACY_BUTTONS = {
    "🧵 Заявка в ательє": "Заявка в ательє",
    "🏢 B2B / прання по кг": "B2B / прання по кг",
    "👤 Особистий кабінет": "Особистий кабінет",
    "🧾 Мої замовлення": "Мої замовлення",
    "❌ Скасувати замовлення": "Скасувати замовлення",
    "📦 Активне замовлення": "Активне замовлення",
    "🏠 Головне меню": "Головне меню",
    "🕐 Графік роботи": "Графік роботи",
    "🚚 Умови доставки": "Умови доставки",
    "🔙 Назад до меню": "Назад до меню",
    "🔙 Повернутись до меню": "Повернутись до меню",
    "📸 Додати фото": "Додати фото",
    "⏭️ Пропустити": "Пропустити",
    "🧺 Прання": "Прання",
    "🧥 Верхній одяг": "Верхній одяг",
    "🛏️ Домашній текстиль": "Домашній текстиль",
    "🧵 Ательє": "Ательє",
    "🏢 B2B / по кг": "B2B / по кг",
    "⚠️ Після огляду": "Після огляду",
    "📞 Написати адміну": "Написати адміністратору",
    "✉️ Зв’язатися через бота": "Написати в чат бота",
    "🏃 Принесу сам": "Принесу сам",
    "✍️ Інший час": "Інший час",
}


# Фірмові банери (стиль сайту, джерела й інструкція — tools/banners/README.md).
# Перший раз файл вантажиться в Telegram, далі шлемо file_id з кешу. Якщо фото не
# вдалося надіслати — клієнт отримає той самий текст звичайним повідомленням.
BANNER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "banners")
_banner_file_ids = {}


async def send_banner(message: Message, key: str, caption: str, reply_markup=None):
    path = os.path.join(BANNER_DIR, f"{key}.jpg")
    if os.path.exists(path) and len(caption) <= 1024:
        try:
            sent = await message.answer_photo(
                _banner_file_ids.get(key) or FSInputFile(path), caption=caption, reply_markup=reply_markup
            )
            if sent.photo:
                _banner_file_ids[key] = sent.photo[-1].file_id
            return sent
        except Exception as e:
            _banner_file_ids.pop(key, None)
            logging.warning("Банер %s не надіслано: %s", key, e)
    return await message.answer(caption, reply_markup=reply_markup)


@dp.message.outer_middleware()
async def legacy_buttons_middleware(handler, event, data):
    new_text = LEGACY_BUTTONS.get(event.text or "")
    if new_text:
        event = event.model_copy(update={"text": new_text})
    return await handler(event, data)

main_menu = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="Здати речі"),
            KeyboardButton(text="Графік та доставка"),
        ],
        [KeyboardButton(text="Прайс"), KeyboardButton(text="Види чистки")],
        [KeyboardButton(text="Зв’язатися з нами")],
        [
            KeyboardButton(text="Заявка в ательє"),
            KeyboardButton(text="B2B / прання по кг"),
        ],
        [KeyboardButton(text="Особистий кабінет")],
        [
            KeyboardButton(text="Мої замовлення"),
            KeyboardButton(text="Скасувати замовлення"),
        ],
    ],
    resize_keyboard=True,
)


account_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Мої замовлення")],
        [
            KeyboardButton(text="Активне замовлення"),
            KeyboardButton(text="Мій абонемент"),
        ],
        [KeyboardButton(text="Головне меню")],
    ],
    resize_keyboard=True,
)

schedule_menu = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="Графік роботи"),
            KeyboardButton(text="Умови доставки"),
        ],
        [KeyboardButton(text="Назад до меню")],
    ],
    resize_keyboard=True,
)

admin_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📦 Заявки"), KeyboardButton(text="📊 Статистика")],
        [KeyboardButton(text="🧵 Заявки ательє"), KeyboardButton(text="🏢 B2B-заявки")],
        [
            KeyboardButton(text="📸 Фото замовлення"),
            KeyboardButton(text="✏️ Змінити статус замовлення"),
        ],
        [KeyboardButton(text="📥 Приймання"), KeyboardButton(text="🧾 Квитанція")],
        [KeyboardButton(text="📣 Розсилка"), KeyboardButton(text="📢 Новини")],
        [KeyboardButton(text="💳 Абонементи"), KeyboardButton(text="⚙️ Налаштування")],
        [KeyboardButton(text="🔙 Назад")],
    ],
    resize_keyboard=True,
)

statistics_menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📈 Аналітика")],
        [KeyboardButton(text="🔙 Назад до адмін-меню")],
    ],
    resize_keyboard=True,
)

broadcast_menu_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="🔙 Назад до адмін-меню")]], resize_keyboard=True
)

status_change_menu_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="🔙 Назад до адмін-меню")]], resize_keyboard=True
)

photo_menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Додати фото")],
        [KeyboardButton(text="Пропустити")],
    ],
    resize_keyboard=True,
)

price_menu = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="Прання"),
            KeyboardButton(text="Верхній одяг"),
        ],
        [
            KeyboardButton(text="Домашній текстиль"),
            KeyboardButton(text="Ательє"),
        ],
        [KeyboardButton(text="B2B / по кг"), KeyboardButton(text="Після огляду")],
        [KeyboardButton(text="Назад до меню")],
    ],
    resize_keyboard=True,
)
order_process_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Головне меню")],
    ],
    resize_keyboard=True,
)

from slots import pickup_slots, parse_slot, window_hours, BRING_MYSELF, OTHER_TIME  # noqa: E402
from marketing import (  # noqa: E402
    SEGMENTS, UNSUB_TEXT, OPT_OUT_COL, OPT_OUT_VALUE, segment_ids, is_opted_out, campaign_for, campaign_by_key,
)

PICKUP_PROMPT = (
    "Коли Вам зручно передати речі?\n"
    "У ЖК забираємо з квартири у два вікна: <b>ранок 08:00–09:30</b> або <b>вечір 19:00–20:00</b> (Пн–Сб).\n"
    "Оберіть кнопкою нижче."
)


def pickup_kb():
    slots = pickup_slots(datetime.now())
    rows = [[KeyboardButton(text=t) for t in slots[i:i + 2]] for i in range(0, len(slots), 2)]
    rows.append([KeyboardButton(text=BRING_MYSELF), KeyboardButton(text=OTHER_TIME)])
    rows.append([KeyboardButton(text="Головне меню")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


MENU_BUTTONS = {
    "Здати речі",
    "Графік та доставка",
    "Прайс",
    "Підписка",
    "Підписка",
    "Види чистки",
    "Зв’язатися з нами",
    "Особистий кабінет",
    "Мої замовлення",
    "Активне замовлення",
    "Мій абонемент",
    "💳 Абонементи",
    "Скасувати замовлення",
    "Заявка в ательє",
    "B2B / прання по кг",
    "Головне меню",
    "Оформити підписку",
    "Повернутись до меню",
    "Назад до меню",
    "📦 Заявки",
    "📊 Статистика",
    "🧵 Заявки ательє",
    "🏢 B2B-заявки",
    "📸 Фото замовлення",
    "✏️ Змінити статус замовлення",
    "📣 Розсилка",
    "📢 Новини",
    "⚙️ Налаштування",
    "🔙 Назад",
    "🔙 Назад до адмін-меню",
}

# --- новое старт ---
status_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Очікує"), KeyboardButton(text="🧺 В роботі")],
        [KeyboardButton(text="🚚 Доставляється"), KeyboardButton(text="✅ Виконано")],
        [KeyboardButton(text="❌ Скасовано")],
        [KeyboardButton(text="🔙 Назад до адмін-меню")],
    ],
    resize_keyboard=True,
)


# --- новое старт ---
@dp.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ У вас немає доступу.")
        return
    await state.update_data(prev_menu="user")
    await message.answer("👑 Адмін-панель. Оберіть дію:", reply_markup=admin_kb)


@dp.message(F.text == "📦 Заявки")
async def show_orders(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return

    try:
        records = sheet.get_all_values()

        if not records or len(records) < 2:
            await message.answer("📭 Замовлень поки немає.")
            return

        headers = records[0]
        rows = records[1:]

        date_index = headers.index("Дата")
        name_index = headers.index("Ім'я")
        phone_index = headers.index("Телефон")
        apartment_index = headers.index("Квартира")
        items_index = headers.index("Речі")
        time_index = headers.index("Час")
        cancel_index = headers.index("Скасування")
        status_index = headers.index("Статус")
        amount_index = headers.index("Сума")
        order_number_index = headers.index("Номер замовлення")
        recognized_index = headers.index("Розпізнано")

        def get_value(row, index, default="—"):
            if len(row) > index and str(row[index]).strip():
                return str(row[index]).strip()
            return default

        active_orders = []

        for row in reversed(rows):
            cancel = get_value(row, cancel_index, "")
            status = get_value(row, status_index, "Очікує")

            if cancel:
                continue

            if "виконано" in status.lower():
                continue

            active_orders.append(row)

        active_orders = active_orders[:7]

        if not active_orders:
            await message.answer("📭 Активних замовлень немає.")
            return

        text = "📦 <b>Активні замовлення:</b>\n\n"

        for i, row in enumerate(active_orders, start=1):
            order_number = get_value(row, order_number_index)
            date = get_value(row, date_index)
            name = get_value(row, name_index)
            phone = get_value(row, phone_index)
            apartment = get_value(row, apartment_index)
            items = get_value(row, items_index)
            time_text = get_value(row, time_index)
            status = get_value(row, status_index, "Очікує")
            amount = get_value(row, amount_index, "0")
            recognized = get_value(
                row, recognized_index, "Буде уточнено адміністратором"
            )

            text += (
                f"<b>{i}. 🧾 {order_number}</b>\n"
                f"📅 {date}\n"
                f"👤 {esc(name)}\n"
                f"📞 {phone}\n"
                f"🏢 Квартира: <b>{esc(apartment)}</b>\n"
                f"👚 Речі: {esc(items)}\n"
                f"🔎 Розпізнано: {recognized}\n"
                f"🕓 Час: {esc(time_text)}\n"
                f"📦 Статус: <b>{status}</b>\n"
                f"💰 Сума: <b>{amount} грн</b>\n\n"
            )

        await message.answer(text)

    except Exception as e:
        print(f"❌ Помилка при отриманні замовлень: {e}")
        logging.error("Помилка при отриманні замовлень", exc_info=True)
        await message.answer("❗ Сталася помилка при завантаженні заявок.")


@dp.message(F.text == "📸 Фото замовлення")
async def ask_order_photo_number(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return

    await message.answer(
        "🆔 Введіть номер замовлення, фото якого потрібно переглянути:",
        reply_markup=status_change_menu_kb,
    )

    await state.set_state(ViewOrderPhoto.waiting_order_number)


@dp.message(ViewOrderPhoto.waiting_order_number)
async def show_order_photo(message: Message, state: FSMContext):
    if message.text == "🔙 Назад до адмін-меню":
        await state.clear()
        await message.answer("🔧 Повернення до адмін-меню:", reply_markup=admin_kb)
        return

    order_number = message.text.strip()

    try:
        records = sheet.get_all_values()

        if not records or len(records) < 2:
            await message.answer("📭 Замовлень поки немає.", reply_markup=admin_kb)
            await state.clear()
            return

        headers = records[0]
        rows = records[1:]

        order_number_index = headers.index("Номер замовлення")
        photo_index = headers.index("Фото")
        name_index = headers.index("Ім'я")
        apartment_index = headers.index("Квартира")
        items_index = headers.index("Речі")
        status_index = headers.index("Статус")

        found_order = None

        for row in rows:
            if (
                len(row) > order_number_index
                and row[order_number_index].strip() == order_number
            ):
                found_order = row
                break

        if not found_order:
            await message.answer(
                "❗ Замовлення з таким номером не знайдено.", reply_markup=admin_kb
            )
            await state.clear()
            return

        photo_file_id = (
            found_order[photo_index].strip() if len(found_order) > photo_index else ""
        )

        name = found_order[name_index] if len(found_order) > name_index else "—"
        apartment = (
            found_order[apartment_index] if len(found_order) > apartment_index else "—"
        )
        items = found_order[items_index] if len(found_order) > items_index else "—"
        status = found_order[status_index] if len(found_order) > status_index else "—"

        caption = (
            f"📸 <b>Фото замовлення</b>\n\n"
            f"🆔 Номер: <b>{order_number}</b>\n"
            f"👤 Клієнт: {esc(name)}\n"
            f"🏢 Квартира: {esc(apartment)}\n"
            f"👚 Речі: {esc(items)}\n"
            f"📦 Статус: {status}\n"
            f'🔗 <a href="{photo_view_link(order_number)}">Усі фото в браузері</a>'
        )

        extra_photos = []
        for col_name, label in ((INTAKE_PHOTOS_COL, "Фото приймання"), (CLIENT_PHOTOS_COL, "Фото клієнта")):
            if col_name in headers:
                idx = headers.index(col_name)
                ids = (found_order[idx] if len(found_order) > idx else "").split()
                if ids:
                    extra_photos.append((label, ids))

        if photo_file_id:
            await bot.send_photo(
                chat_id=message.chat.id, photo=photo_file_id, caption=caption
            )
        elif not extra_photos:
            await message.answer(
                f"{caption}\n\n⚠️ Фото для цього замовлення не було додано.",
                reply_markup=admin_kb,
            )
        else:
            await message.answer(caption)
        for label, ids in extra_photos:
            await send_photo_album(message.chat.id, ids, f"📷 {label}: {len(ids)}")

    except Exception as e:
        print(f"❌ Помилка при перегляді фото замовлення: {e}")
        logging.error("Помилка при перегляді фото замовлення", exc_info=True)
        await message.answer(
            "❗ Помилка при завантаженні фото замовлення.", reply_markup=admin_kb
        )

    await state.clear()


@dp.message(F.text == "🧵 Заявки ательє")
async def admin_atelier_requests(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ У вас немає доступу до цього розділу.")
        return

    try:
        rows = atelier_sheet.get_all_values()[1:]

        if not rows:
            await message.answer("🧵 Заявок ательє поки немає.", reply_markup=admin_kb)
            return

        active_rows = []

        for row in rows:
            # Atelier: A Дата, B Ім'я, C Telegram ID, D Username, E Опис, F Фото,
            #          G Статус, H Коментар, I Ост. повідомлений статус, J Номер, K Сума
            status = row[6].strip() if len(row) > 6 and row[6] else "Нова"

            if status not in ["Скасовано", "Закрита", "Відмова"]:
                active_rows.append(row)

        if not active_rows:
            await message.answer(
                "🧵 Активних заявок ательє немає.",
                reply_markup=admin_kb,
            )
            return

        last_requests = list(reversed(active_rows))[:5]

        text = "🧵 <b>Останні активні заявки ательє</b>\n\n"

        for i, row in enumerate(last_requests, start=1):
            date = row[0] if len(row) > 0 and row[0] else "—"
            name = row[1] if len(row) > 1 and row[1] else "—"
            telegram_id = row[2] if len(row) > 2 and row[2] else "—"
            username = row[3] if len(row) > 3 and row[3] else "—"
            description = row[4] if len(row) > 4 and row[4] else "—"
            photo = "Є" if len(row) > 5 and row[5] else "Немає"
            status = row[6] if len(row) > 6 and row[6] else "Нова"
            admin_comment = row[7] if len(row) > 7 and row[7] else "—"
            request_number = row[9] if len(row) > 9 and row[9] else "—"
            amount = row[10] if len(row) > 10 and row[10] else "—"

            text += (
                f"{i}. <b>{date}</b>\n"
                f"🆔 Заявка: <b>{request_number}</b>\n"
                f"👤 {esc(name)}\n"
                f"💰 Сума: {amount}\n"
                f"🆔 <code>{telegram_id}</code>\n"
                f"🔗 {esc(username)}\n"
                f"💬 {esc(description)}\n"
                f"📷 Фото: {photo}\n"
                f"📌 Статус: <b>{status}</b>\n"
                f"📝 Коментар: {esc(admin_comment)}\n\n"
            )

        await message.answer(text, reply_markup=admin_kb)

    except Exception as e:
        print(f"❌ Помилка завантаження заявок ательє: {e}")
        logging.error("Помилка завантаження заявок ательє", exc_info=True)
        await message.answer(
            "❗ Помилка при завантаженні заявок ательє.",
            reply_markup=admin_kb,
        )


@dp.message(F.text == "🏢 B2B-заявки")
async def admin_b2b_requests(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ У вас немає доступу до цього розділу.")
        return

    try:
        rows = b2b_sheet.get_all_values()[1:]

        if not rows:
            await message.answer("🏢 B2B-заявок поки немає.", reply_markup=admin_kb)
            return

        active_rows = []

        for row in rows:
            status = row[9].strip() if len(row) > 9 and row[9] else "Нова заявка"

            if status not in ["Відхилено", "Закрита", "Відмова"]:
                active_rows.append(row)

        if not active_rows:
            await message.answer(
                "🏢 Активних B2B-заявок немає.",
                reply_markup=admin_kb,
            )
            return

        last_requests = list(reversed(active_rows))[:5]

        text = "🏢 <b>Останні активні B2B-заявки</b>\n\n"

        for i, row in enumerate(last_requests, start=1):
            date = row[0] if len(row) > 0 and row[0] else "—"
            request_number = row[2] if len(row) > 2 and row[2] else "—"
            name = row[3] if len(row) > 3 and row[3] else "—"
            phone = row[4] if len(row) > 4 and row[4] else "—"
            description = row[5] if len(row) > 5 and row[5] else "—"
            photo = "Є" if len(row) > 6 and row[6] else "Немає"
            telegram_id = row[7] if len(row) > 7 and row[7] else "—"
            username = row[8] if len(row) > 8 and row[8] else "—"
            status = row[9] if len(row) > 9 and row[9] else "Нова заявка"
            admin_comment = row[10] if len(row) > 10 and row[10] else "—"

            text += (
                f"{i}. <b>{date}</b>\n"
                f"🆔 Заявка: <b>{request_number}</b>\n"
                f"👤 {esc(name)}\n"
                f"📞 {phone}\n"
                f"🆔 <code>{telegram_id}</code>\n"
                f"🔗 {esc(username)}\n"
                f"💬 {esc(description)}\n"
                f"📷 Фото: {photo}\n"
                f"📌 Статус: <b>{status}</b>\n"
                f"📝 Коментар: {esc(admin_comment)}\n\n"
            )

        await message.answer(text, reply_markup=admin_kb)

    except Exception as e:
        print(f"❌ Помилка завантаження B2B-заявок: {e}")
        logging.error("Помилка завантаження B2B-заявок", exc_info=True)
        await message.answer(
            "❗ Помилка при завантаженні B2B-заявок.",
            reply_markup=admin_kb,
        )


@dp.message(F.text == "📊 Статистика")
async def show_statistics_menu(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("❌ У вас немає доступу.")
        return

    try:
        records = sheet.get_all_values()

        if not records or len(records) < 2:
            await message.answer("📭 Замовлень поки немає.")
            return

        headers = records[0]
        rows = records[1:]

        date_index = headers.index("Дата")
        status_index = headers.index("Статус")
        cancel_index = headers.index("Скасування")
        amount_index = headers.index("Сума")

        today = datetime.now().date()
        seven_days_ago = today - timedelta(days=7)

        today_total = 0
        today_sum = 0

        week_total = 0
        week_sum = 0

        today_statuses = {
            "Очікує": 0,
            "🧺 В роботі": 0,
            "🚚 Доставляється": 0,
            "✅ Виконано": 0,
            "❌ Скасовано": 0,
        }

        week_statuses = {
            "Очікує": 0,
            "🧺 В роботі": 0,
            "🚚 Доставляється": 0,
            "✅ Виконано": 0,
            "❌ Скасовано": 0,
        }

        def parse_amount(value):
            try:
                value = str(value).replace(" ", "").replace(",", ".")
                return float(value) if value else 0
            except:
                return 0

        for row in rows:
            if len(row) <= max(date_index, status_index, cancel_index, amount_index):
                continue

            date_str = row[date_index].strip()
            status = row[status_index].strip() or "Очікує"
            canceled = row[cancel_index].strip()
            amount = parse_amount(row[amount_index])

            if not date_str:
                continue

            order_date = parse_order_date(date_str)

            if not order_date:
                continue

            if canceled and "Скасовано" not in status:
                status = "❌ Скасовано"

            if order_date == today:
                today_total += 1
                today_sum += amount

                if status in today_statuses:
                    today_statuses[status] += 1

            if order_date >= seven_days_ago:
                week_total += 1
                week_sum += amount

                if status in week_statuses:
                    week_statuses[status] += 1

        today_avg = int(today_sum / today_total) if today_total else 0
        week_avg = int(week_sum / week_total) if week_total else 0

        text = (
            f"📊 <b>Статистика замовлень</b>\n\n"
            f"📅 <b>Сьогодні</b>\n"
            f"📦 Всього замовлень: <b>{today_total}</b>\n"
            f"💰 Сума: <b>{int(today_sum)} грн</b>\n"
            f"🧾 Середній чек: <b>{today_avg} грн</b>\n\n"
            f"⏳ Очікує: {today_statuses['Очікує']}\n"
            f"🧺 В роботі: {today_statuses['🧺 В роботі']}\n"
            f"🚚 Доставляється: {today_statuses['🚚 Доставляється']}\n"
            f"✅ Виконано: {today_statuses['✅ Виконано']}\n"
            f"❌ Скасовано: {today_statuses['❌ Скасовано']}\n\n"
            f"📆 <b>За останні 7 днів</b>\n"
            f"📦 Всього замовлень: <b>{week_total}</b>\n"
            f"💰 Сума: <b>{int(week_sum)} грн</b>\n"
            f"🧾 Середній чек: <b>{week_avg} грн</b>\n\n"
            f"⏳ Очікує: {week_statuses['Очікує']}\n"
            f"🧺 В роботі: {week_statuses['🧺 В роботі']}\n"
            f"🚚 Доставляється: {week_statuses['🚚 Доставляється']}\n"
            f"✅ Виконано: {week_statuses['✅ Виконано']}\n"
            f"❌ Скасовано: {week_statuses['❌ Скасовано']}"
        )

        await message.answer(text, reply_markup=statistics_menu)

    except Exception as e:
        print(f"❌ Помилка під час обрахунку статистики: {e}")
        logging.error("Помилка під час обрахунку статистики", exc_info=True)
        await message.answer("❗ Помилка при завантаженні статистики.")


@dp.message(F.text == "📈 Аналітика")
async def show_analytics(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("❌ У вас немає доступу.")
        return

    try:
        records = sheet.get_all_values()

        if not records or len(records) < 2:
            await message.answer("📭 Даних для аналітики поки немає.")
            return

        headers = records[0]
        rows = records[1:]

        name_index = headers.index("Ім'я")
        apartment_index = headers.index("Квартира")
        items_index = headers.index("Речі")
        status_index = headers.index("Статус")
        cancel_index = headers.index("Скасування")
        amount_index = headers.index("Сума")
        subscription_index = headers.index("Підписка")
        recognized_index = headers.index("Розпізнано")
        date_index = headers.index("Дата")
        order_number_index = headers.index("Номер замовлення")

        total_orders = 0
        total_sum = 0
        zero_amount_orders = 0
        paid_orders = 0
        unrecognized_orders = 0
        unrecognized_examples = []

        user_counter = Counter()
        item_counter = Counter()

        def parse_amount(value):
            try:
                value = str(value).replace(" ", "").replace(",", ".")
                return float(value) if value else 0
            except:
                return 0

        for row in rows:
            if len(row) <= max(
                name_index,
                apartment_index,
                items_index,
                status_index,
                cancel_index,
                amount_index,
                subscription_index,
                recognized_index,
                date_index,
                order_number_index,
            ):
                continue

            name = row[name_index].strip()
            apartment = row[apartment_index].strip()
            items = row[items_index].strip()
            status = row[status_index].strip()
            canceled = row[cancel_index].strip()
            amount = parse_amount(row[amount_index])
            recognized = row[recognized_index].strip()
            date = row[date_index].strip()
            order_number = row[order_number_index].strip()

            if canceled or "Скасовано" in status:
                continue

            total_orders += 1
            total_sum += amount

            if amount > 0:
                paid_orders += 1

            if amount == 0:
                zero_amount_orders += 1

            if amount == 0 and (not recognized or recognized == "Не розпізнано"):
                unrecognized_orders += 1

                if len(unrecognized_examples) < 5:
                    unrecognized_examples.append(
                        {
                            "order_number": order_number or "—",
                            "date": date or "—",
                            "items": items or "—",
                        }
                    )

            if name and apartment:
                user_counter[f"{name} (кв. {apartment})"] += 1

            if recognized and recognized != "Не розпізнано":
                recognized_parts = recognized.split(";")

                for part in recognized_parts:
                    part = part.strip()

                    if not part:
                        continue

                    # Беремо тільки правильно розпізнані рядки формату:
                    # сорочка × 2 — 500 грн
                    if "×" not in part:
                        continue

                    item_name = part.split("×")[0].strip()
                    quantity = 1

                    try:
                        quantity_part = part.split("×")[1].split("—")[0].strip()
                        quantity = int(quantity_part)
                    except Exception:
                        quantity = 1

                    if item_name:
                        item_counter[item_name] += quantity
        avg_check = int(total_sum / total_orders) if total_orders else 0
        avg_check_paid = int(total_sum / paid_orders) if paid_orders else 0

        top_users = user_counter.most_common(5)
        top_items = item_counter.most_common(5)

        text = (
            f"📈 <b>Аналітика бізнесу</b>\n\n"
            f"📦 Всього активних/виконаних замовлень: <b>{total_orders}</b>\n"
            f"💰 Загальна сума: <b>{int(total_sum)} грн</b>\n"
            f"🧾 Середній чек: <b>{avg_check} грн</b>\n"
            f"💳 Замовлень із сумою: <b>{paid_orders}</b>\n"
            f"🧾 Середній чек без нульових: <b>{avg_check_paid} грн</b>\n"
            f"⚠️ Замовлень з сумою 0: <b>{zero_amount_orders}</b>\n"
            f"🔎 Не розпізнано: <b>{unrecognized_orders}</b>\n\n"
            f"🏆 <b>Топ 5 клієнтів:</b>\n"
        )

        if top_users:
            for i, (user, count) in enumerate(top_users, start=1):
                text += f"{i}. {user} — {count} замовлень\n"
        else:
            text += "Поки немає даних.\n"

        text += "\n👚 <b>Топ 5 речей:</b>\n"

        if top_items:
            for i, (item, count) in enumerate(top_items, start=1):
                text += f"{i}. {item} — {count} разів\n"
        else:
            text += "Поки немає даних.\n"

        text += "\n⚠️ <b>Останні нерозпізнані замовлення:</b>\n"

        if unrecognized_examples:
            for i, order in enumerate(unrecognized_examples, start=1):
                text += (
                    f"{i}. {order['order_number']} | {order['date']}\n"
                    f"Речі: {order['items']}\n"
                )
        else:
            text += "Немає нерозпізнаних замовлень.\n"

        await message.answer(text)

    except Exception as e:
        print(f"❌ Помилка аналітики: {e}")
        logging.error("Помилка аналітики", exc_info=True)
        await message.answer("❗ Помилка при завантаженні аналітики.")


@dp.message(F.text == "🔙 Назад до адмін-меню")
async def back_to_admin_menu(message: Message, state: FSMContext):
    await state.clear()  # <<< ОБЯЗАТЕЛЬНО
    await message.answer("🔧 Повернення до адмін-меню:", reply_markup=admin_kb)


# Приймання речей на стійці і квитанція (intake.py). Реєструється тут, після «Назад до адмін-меню»
# (щоб ця кнопка виводила з приймання) і до загального обробника тексту @dp.message(F.text) в кінці файлу.
intake.register(
    dp,
    spreadsheet,
    bot,
    ADMIN_IDS,
    admin_kb,
    recognize_items=lambda text: analyze_order_items(text),
    club_percent_for=lambda tg, phone, exclude: get_club_discount_percent(
        max(0.0, get_client_total_spent(tg, phone) - exclude)
    ),
    esc=esc,
)


@dp.message(F.text.in_({"📣 Розсилка", "📢 Новини"}))
async def broadcast_menu(message: Message, state: FSMContext):
    """Обидві кнопки ведуть в одну розсилку: текст → вибір сегмента → надсилання.
    «📢 Новини» лише додає до тексту заголовок «📢 Новина:»."""
    if message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await state.update_data(bc_news=message.text == "📢 Новини")
    await message.answer(
        "📝 Введіть текст розсилки (можна <b>жирний</b>) або натисніть <b>«🔙 Назад до адмін-меню»</b>.\n"
        "Далі оберете, кому надіслати. Відписані клієнти розсилку не отримають.",
        reply_markup=broadcast_menu_kb,
    )
    await state.set_state(Broadcast.waiting_text)


def load_segments() -> dict:
    clients = sheet_clients.get_all_records()
    orders = sheet_orders.get_all_records()
    return segment_ids(clients, orders, datetime.now().date())


def segment_kb(prefix: str, counts: dict) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"{label} ({counts.get(key, 0)})", callback_data=f"{prefix}:{key}")]
            for key, label in SEGMENTS.items()]
    rows.append([InlineKeyboardButton(text="✖️ Скасувати", callback_data=f"{prefix}:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def unsub_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=UNSUB_TEXT, callback_data="unsub")]])


def log_broadcast(text: str, count: int, segment: str, campaign: str = ""):
    try:
        try:
            news_sheet = spreadsheet.worksheet("News")
        except WorksheetNotFound:
            news_sheet = spreadsheet.add_worksheet(title="News", rows="100", cols="5")
        if not news_sheet.row_values(1):
            news_sheet.append_row(["Дата", "Текст новини", "Кількість користувачів", "Сегмент", "Кампанія"])
        news_sheet.append_row([datetime.now().strftime("%d.%m.%Y %H:%M"), text, count,
                               SEGMENTS.get(segment, segment), campaign])
    except Exception:
        logging.error("Не вдалося записати розсилку в News", exc_info=True)


async def send_to_segment(text: str, segment: str) -> tuple:
    """Надсилає text клієнтам сегмента з кнопкою відписки. Повертає (надіслано, заблокували бота, помилки)."""
    segments = await asyncio.to_thread(load_segments)
    sent = blocked = failed = 0
    for tg in segments.get(segment, []):
        try:
            await bot.send_message(int(tg), text, reply_markup=unsub_kb())
            sent += 1
        except TelegramForbiddenError:
            blocked += 1
        except Exception:
            failed += 1
            logging.error(f"Розсилка: не вдалося надіслати {tg}", exc_info=True)
        await asyncio.sleep(0.05)  # Telegram: до ~30 повідомлень на секунду
    return sent, blocked, failed


def broadcast_report(sent: int, blocked: int, failed: int) -> str:
    text = f"✅ Надіслано: {sent}."
    if blocked:
        text += f" Заблокували бота: {blocked}."
    if failed:
        text += f" Помилки: {failed} (деталі в журналі)."
    return text


@dp.message(Broadcast.waiting_text)
async def process_broadcast(message: Message, state: FSMContext):
    text = (message.html_text or "").strip()
    if text in ("🔙 Назад до адмін-меню", "🔙", "/cancel") or not text:
        await state.clear()
        await message.answer("↩️ Ви повернулись до адмін-панелі.", reply_markup=admin_kb)
        return
    data = await state.get_data()
    if data.get("bc_news"):
        text = f"📢 <b>Новина:</b>\n\n{text}"
    try:
        segments = await asyncio.to_thread(load_segments)
    except Exception:
        logging.error("Розсилка: не вдалося прочитати клієнтів", exc_info=True)
        await state.clear()
        await message.answer("❗ Не вдалося прочитати таблицю клієнтів.", reply_markup=admin_kb)
        return
    await state.update_data(bc_text=text)
    await state.set_state(Broadcast.choose_segment)
    try:
        await message.answer(text, reply_markup=unsub_kb())  # так це побачить клієнт
    except TelegramBadRequest:
        await state.clear()
        await message.answer("❗ Telegram не прийняв форматування тексту. Спробуйте ще раз без спецсимволів.",
                             reply_markup=admin_kb)
        return
    await message.answer("👆 Так виглядатиме повідомлення. Кому надіслати?",
                         reply_markup=segment_kb("bc", {k: len(v) for k, v in segments.items()}))


@dp.callback_query(F.data.startswith("bc:"), Broadcast.choose_segment)
async def broadcast_segment_chosen(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    segment = callback.data.split(":", 1)[1]
    data = await state.get_data()
    await state.clear()
    await callback.message.edit_reply_markup(reply_markup=None)
    if segment == "cancel" or segment not in SEGMENTS or not data.get("bc_text"):
        await callback.answer("Скасовано")
        await callback.message.answer("↩️ Розсилку скасовано.", reply_markup=admin_kb)
        return
    await callback.answer("Надсилаю…")
    sent, blocked, failed = await send_to_segment(data["bc_text"], segment)
    await asyncio.to_thread(log_broadcast, data["bc_text"], sent, segment)
    await callback.message.answer(f"{SEGMENTS[segment]}. " + broadcast_report(sent, blocked, failed),
                                  reply_markup=admin_kb)


@dp.callback_query(F.data.startswith("bc:"))
async def broadcast_segment_stale(callback: CallbackQuery):
    """Кнопка від старої чернетки (бот перезапускався або розсилку вже надіслано)."""
    await callback.answer("Ця чернетка вже неактуальна. Почніть розсилку заново.", show_alert=True)


async def set_opt_out(tg_id: int, value: str) -> bool:
    """Записує в Clients «Розсилки» (колонка дописується праворуч, якщо її нема). False — клієнта нема в Clients."""
    def work():
        headers = sheet_clients.row_values(1)
        if OPT_OUT_COL in headers:
            col = headers.index(OPT_OUT_COL) + 1
        else:
            col = len(headers) + 1
            sheet_clients.update_cell(1, col, OPT_OUT_COL)
        ids = sheet_clients.col_values(1)
        for i, v in enumerate(ids[1:], start=2):
            if str(v).strip() == str(tg_id):
                sheet_clients.update_cell(i, col, value)
                return True
        return False
    return await asyncio.to_thread(work)


@dp.callback_query(F.data == "unsub")
async def unsubscribe_pressed(callback: CallbackQuery):
    try:
        await set_opt_out(callback.from_user.id, OPT_OUT_VALUE)
    except Exception:
        logging.error("Відписка не вдалася", exc_info=True)
        await callback.answer("Не вдалося, спробуйте пізніше", show_alert=True)
        return
    await callback.answer("Готово")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "🔕 Ви відписалися від новин і пропозицій. Повідомлення про Ваші замовлення надходитимуть як і раніше.\n"
        "Повернути новини: /news_on"
    )


@dp.message(Command("news_off"))
async def news_off(message: Message):
    await set_opt_out(message.from_user.id, OPT_OUT_VALUE)
    await message.answer("🔕 Ви відписалися від новин і пропозицій. Повернути: /news_on")


@dp.message(Command("news_on"))
async def news_on(message: Message):
    await set_opt_out(message.from_user.id, "")
    await message.answer("🔔 Дякуємо! Ви знову отримуватимете наші новини. Відписатися: /news_off")


async def propose_seasonal_campaign():
    """У день сезонної кампанії надсилає адміністратору чернетку з кнопками; клієнтам — лише після «Надіслати»."""
    found = campaign_for(datetime.now().date())
    if not found or not ADMIN_IDS:
        return
    key, segment, text = found
    segments = await asyncio.to_thread(load_segments)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📤 Надіслати: {SEGMENTS[segment]} ({len(segments.get(segment, []))})",
                              callback_data=f"sea:send:{key}")],
        [InlineKeyboardButton(text="✖️ Пропустити", callback_data=f"sea:skip:{key}")],
    ])
    await bot.send_message(ADMIN_IDS[0], "🗓 <b>Сезонна розсилка на сьогодні.</b> Ось чернетка:")
    await bot.send_message(ADMIN_IDS[0], text, reply_markup=kb)


@dp.callback_query(F.data.startswith("sea:"))
async def seasonal_pressed(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    _, action, key = callback.data.split(":", 2)
    await callback.message.edit_reply_markup(reply_markup=None)
    found = campaign_by_key(key)
    if action != "send" or not found:
        await callback.answer("Пропущено")
        return
    _, segment, text = found
    await callback.answer("Надсилаю…")
    sent, blocked, failed = await send_to_segment(text, segment)
    await asyncio.to_thread(log_broadcast, text, sent, segment, key)
    await callback.message.answer(f"Сезонна розсилка «{key}». " + broadcast_report(sent, blocked, failed))


async def periodic_seasonal():
    while True:
        await asyncio.sleep(seconds_until_hm(SEASONAL_TIME))
        try:
            await propose_seasonal_campaign()
        except Exception:
            logging.error("Сезонна розсилка не вдалася", exc_info=True)
        await asyncio.sleep(60)


# Клавиатура для возврата в админ-меню
status_change_menu_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="🔙 Назад до адмін-меню")]], resize_keyboard=True
)


@dp.message(F.text == "✏️ Змінити статус замовлення")
async def start_status_change(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer(
        "📞 Введіть номер телефону клієнта (тільки цифри):",
        reply_markup=status_change_menu_kb,
    )
    await state.set_state(StatusChange.waiting_phone)


@dp.message(StatusChange.waiting_phone)
async def ask_new_status(message: Message, state: FSMContext):
    if message.text == "🔙 Назад до адмін-меню":
        await state.clear()
        await message.answer("🔧 Повернення до адмін-меню:", reply_markup=admin_kb)
        return

    phone = normalize_phone(message.text)
    await state.update_data(phone=phone)

    try:
        records = sheet.get_all_values()
        headers = records[0]
        rows = list(reversed(records[1:]))

        phone_index = headers.index("Телефон")
        status_index = headers.index("Статус")

        for i, row in enumerate(rows):
            if len(row) > phone_index and normalize_phone(row[phone_index]) == phone:
                current_status = row[status_index] if len(row) > status_index else "—"
                await state.update_data(row_number=len(records) - i)
                await message.answer(
                    f"🔄 Поточний статус: <b>{current_status}</b>\n\n"
                    "👇 Оберіть новий статус:",
                    reply_markup=status_kb,
                )
                await state.set_state(StatusChange.waiting_new_status)
                return

        await message.answer("❗ Замовлення з таким номером телефону не знайдено.")
        await state.clear()

    except Exception as e:
        print(f"❌ Помилка при пошуку замовлення: {e}")
        await message.answer("❗ Помилка при пошуку замовлення.")
        logging.error("Помилка при пошуку замовлення", exc_info=True)
        await state.clear()


@dp.message(StatusChange.waiting_new_status)
async def save_new_status(message: Message, state: FSMContext):

    if message.text == "🔙 Назад до адмін-меню":
        await state.clear()
        await message.answer("🔧 Повернення до адмін-меню:", reply_markup=admin_kb)
        return

    new_status = (message.text or "").strip()

    # Лише статуси з єдиного словника, інакше notify_completed_orders надішле клієнту
    # «невідомий» текст, а фільтри кабінету/статистики його не впізнають
    if new_status not in ORDER_STATUSES:
        await message.answer(
            "❗ Оберіть статус кнопкою нижче:", reply_markup=status_kb
        )
        return

    data = await state.get_data()
    row_number = data.get("row_number")

    try:
        headers = sheet.row_values(1)

        status_col = headers.index("Статус") + 1
        notified_col = headers.index("Повідомлено") + 1

        sheet.update_cell(row_number, status_col, new_status)

        # якщо НЕ виконано — скидаємо позначку «Повідомлено» (її використовує нагадування)
        if new_status != "✅ Виконано":
            sheet.update_cell(row_number, notified_col, "")

        # Клієнту повідомлення надсилає лише notify_completed_orders (раз на 5 хв):
        # він же записує «Останній повідомлений статус», тож клієнт отримує рівно одне
        # повідомлення. Раніше тут була ще одна пряма відправка — і клієнт отримував дубль.
        await message.answer(
            f"✅ Статус оновлено: {new_status}\n"
            "Клієнт отримає повідомлення протягом 5 хвилин.",
            reply_markup=admin_kb,
        )

    except Exception as e:
        print(f"❌ Помилка оновлення статусу: {e}")
        await message.answer("❗ Не вдалося оновити статус.")
        logging.error("Помилка оновлення статусу", exc_info=True)

    await state.clear()


@dp.message(F.text == "⚙️ Налаштування")
async def settings_menu(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="✏️ Змінити вітальний текст")],
            [KeyboardButton(text="🔙 Назад")],
        ],
        resize_keyboard=True,
    )
    await state.update_data(prev_menu="admin_menu")
    await message.answer("⚙️ Оберіть налаштування:", reply_markup=kb)


@dp.message(F.text == "✏️ Змінити вітальний текст")
async def ask_new_welcome_text(message: Message, state: FSMContext):
    await message.answer(
        "✍️ Надішліть новий вітальний текст або натисніть 'Назад' для скасування:"
    )
    await state.set_state(Settings.change_welcome)


@dp.message(Settings.change_welcome)
async def save_new_welcome_text(message: Message, state: FSMContext):
    text = message.text

    # Обработка возврата
    if text == "🔙 Назад":
        await message.answer(
            "↩️ Ви повернулись до налаштувань.",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[
                    [KeyboardButton(text="✏️ Змінити вітальний текст")],
                    [KeyboardButton(text="🔙 Назад")],
                ],
                resize_keyboard=True,
            ),
        )
        await state.clear()
        return

    try:
        config_sheet = client_gsheets.open("Pralnya").worksheet("Config")
        config_sheet.update("B1", text)
        await message.answer("✅ Вітальний текст оновлено!", reply_markup=admin_kb)
    except Exception as e:
        await message.answer(f"❌ Помилка: {e}", reply_markup=admin_kb)
        logging.error("Помилка", exc_info=True)

    await state.clear()


@dp.message(F.text == "🔙 Назад")
async def go_back(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return

    user_data = await state.get_data()
    prev_menu = user_data.get("prev_menu")

    if prev_menu == "admin_menu":
        await state.update_data(
            prev_menu="user"
        )  # на случай если пойдём обратно в главное
        await message.answer(
            "↩️ Ви повернулись до адмін-панелі.", reply_markup=admin_kb
        )
    else:
        await state.clear()
        await message.answer(
            "↩️ Ви повернулись до головного меню.", reply_markup=main_menu
        )


# ✅ Команда /admin end


def get_client_by_telegram_id(telegram_id):
    try:
        client_sheet = client_gsheets.open("Pralnya").worksheet("Clients")
        clients = client_sheet.get_all_records()

        found_client = None

        for row in clients:
            saved_id = str(row.get("telegram_id", "")).strip()
            current_id = str(telegram_id).strip()

            if saved_id == current_id:
                # Если нашли клиента с телефоном — сразу возвращаем его
                if normalize_phone(row.get("phone", "")):
                    return row

                # Если телефон пустой — запоминаем, но продолжаем искать ниже
                found_client = row

        return found_client

    except WorksheetNotFound:
        return None
    except Exception as e:
        print(f"❌ Помилка пошуку клієнта: {e}")
        logging.error("Помилка пошуку клієнта", exc_info=True)
        return None


def save_new_client(telegram_id, name, phone, apartment):
    try:
        client_sheet = client_gsheets.open("Pralnya").worksheet("Clients")
    except WorksheetNotFound:
        client_sheet = client_gsheets.open("Pralnya").add_worksheet(
            title="Clients", rows="1000", cols="6"
        )
        client_sheet.append_row(
            [
                "telegram_id",
                "name",
                "phone",
                "apartment",
                "subscription",
                "subscription_expires",
            ]
        )

    try:
        rows = client_sheet.get_all_values()

        if not rows:
            client_sheet.append_row(
                [
                    "telegram_id",
                    "name",
                    "phone",
                    "apartment",
                    "subscription",
                    "subscription_expires",
                ]
            )
            rows = client_sheet.get_all_values()

        headers = rows[0]
        data_rows = rows[1:]

        telegram_id_col = headers.index("telegram_id") + 1
        name_col = headers.index("name") + 1
        phone_col = headers.index("phone") + 1
        apartment_col = headers.index("apartment") + 1

        current_id = str(telegram_id).strip()
        normalized_phone = normalize_phone(phone)

        for i, row in enumerate(data_rows, start=2):
            saved_id = ""

            if len(row) >= telegram_id_col:
                saved_id = str(row[telegram_id_col - 1]).strip()

            if saved_id == current_id:
                client_sheet.update_cell(i, name_col, name)
                client_sheet.update_cell(i, phone_col, normalized_phone)
                client_sheet.update_cell(i, apartment_col, apartment)
                return

        client_sheet.append_row(
            [telegram_id, name, normalized_phone, apartment, "Ні", ""]
        )

    except Exception as e:
        print(f"❌ Помилка збереження клієнта: {e}")
        logging.error("Помилка збереження клієнта", exc_info=True)


def get_config_value(key):
    try:
        config_sheet = client_gsheets.open("Pralnya").worksheet("Config")
        rows = config_sheet.get_all_values()
        for row in rows:
            if len(row) >= 2 and row[0] == key:
                return row[1]
        return None  # если ключ не найден
    except WorksheetNotFound:
        return None



async def send_catalog_hint(message: Message):
    """Перехід із сайту (?start=order): поруч із замовленням у чаті пропонуємо каталог Mini App (2026-12-07)."""
    await message.answer(
        "Або оберіть речі в каталозі застосунку: там одразу видно ціни, Вашу знижку й підсумок, "
        "і там же можна обрати час забору.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Обрати речі в каталозі", web_app=WebAppInfo(url=MINI_APP_URL))]
        ]),
    )


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
    start_arg = command.args
    print(f"✅ /start спрацював. start_arg = {start_arg}")

    # Посилання з сайту «Оформити в Telegram» у блоці абонемента: ?start=private (2026-12-07)
    if start_arg == "private":
        await client_abonement(message, state)
        return

    # Якщо користувач прийшов із сайту по посиланню ?start=order
    if start_arg == "order":
        await state.clear()

        client = get_client_by_telegram_id(message.from_user.id)

        if client:
            apartment = client.get("apartment", "")
            phone = normalize_phone(client.get("phone", ""))

            if apartment:
                await state.update_data(apartment=apartment)

            if phone:
                await state.update_data(phone=phone)

            # Якщо клієнт є в базі і квартира вже збережена —
            # одразу переходимо до речей
            if apartment:
                await message.answer(
                    "<b>Оформлення замовлення</b>\n\n"
                    "Я вже знайшов Ваші дані в базі, тому можемо одразу перейти до речей.\n\n"
                    "Напишіть, будь ласка, що потрібно передати в роботу.\n"
                    "Наприклад: <b>2 сорочки, джинси та куртка</b>.\n\n"
                    "Якщо Ви передумали оформлювати замовлення, натисніть «Головне меню».",
                    reply_markup=order_process_kb,
                )
                await state.set_state(OrderLaundry.items)
                await send_catalog_hint(message)
                return

            # Якщо клієнт є, але квартири в базі немає —
            # питаємо номер квартири
            await message.answer(
                "<b>Оформлення замовлення</b>\n\n"
                "Я поставлю кілька коротких питань, щоб ми могли швидко забрати речі та передати їх у роботу:\n\n"
                "1. Номер квартири\n"
                "2. Що потрібно забрати\n"
                "3. Фото, якщо потрібно\n"
                "4. Зручний час забору\n"
                "5. Телефон для зв’язку\n\n"
                "Якщо Ви передумали оформлювати замовлення, натисніть «Головне меню».\n\n"
                "Вкажіть, будь ласка, номер квартири, з якої потрібно забрати речі:",
                reply_markup=order_process_kb,
            )
            await state.set_state(OrderLaundry.apartment)
            await send_catalog_hint(message)
            return

        # Якщо клієнта ще немає в базі —
        # починаємо з номера квартири
        await message.answer(
            "<b>Оформлення замовлення</b>\n\n"
            "Я поставлю кілька коротких питань, щоб ми могли швидко забрати речі та передати їх у роботу:\n\n"
            "1. Номер квартири\n"
            "2. Що потрібно забрати\n"
            "3. Фото, якщо потрібно\n"
            "4. Зручний час забору\n"
            "5. Телефон для зв’язку\n\n"
            "Якщо Ви передумали оформлювати замовлення, натисніть «Головне меню».\n\n"
            "Вкажіть, будь ласка, номер квартири, з якої потрібно забрати речі:",
            reply_markup=order_process_kb,
        )
        await state.set_state(OrderLaundry.apartment)
        await send_catalog_hint(message)
        return

    # Якщо користувач прийшов із сайту на консультацію ательє
    if start_arg == "atelier":
        await state.clear()

        await send_banner(
            message,
            "atelier",
            "<b>Консультація ательє</b>\n\n"
            "Опишіть, будь ласка, що потрібно зробити з річчю. "
            "Можна також надіслати фото, щоб майстер краще оцінив задачу.\n\n"
            "Наприклад:\n"
            "• замінити блискавку на куртці\n"
            "• підшити штани\n"
            "• підігнати сукню по фігурі\n\n"
            "Після цього адміністратор зв’яжеться з Вами для уточнення деталей.\n\n"
            "Якщо Ви передумали, натисніть «Головне меню».",
            reply_markup=order_process_kb,
        )
        await state.set_state(ConsultationState.atelier)
        return

    # Якщо користувач прийшов із сайту на B2B-заявку
    if start_arg == "b2b":
        await state.clear()

        await message.answer(
            "<b>B2B / прання по кг</b>\n\n"
            "Напишіть, будь ласка, який текстиль потрібно прати, приблизний обсяг у кг "
            "та як часто потрібна послуга.\n\n"
            "Наприклад:\n"
            "• рушники для салону, 15 кг, 2 рази на тиждень\n"
            "• постільна білизна для апартаментів, 20 кг, щотижня\n\n"
            "Після цього адміністратор зв’яжеться з Вами та запропонує умови.\n\n"
            "Якщо Ви передумали, натисніть «Головне меню».",
            reply_markup=order_process_kb,
        )
        await state.set_state(ConsultationState.b2b)
        return

    # Звичайний вхід адміна або клієнта
    if message.from_user.id in ADMIN_IDS:
        await message.answer(
            "👑 <b>Адмін-панель Pralnya Vdoma</b>\n\n"
            "Ви увійшли до панелі керування. Оберіть потрібний розділ нижче.",
            reply_markup=admin_kb,
        )
    else:
        welcome_text = (
            "<b>Pralnya Vdoma</b>\n"
            "Пральня та ательє у Вашому ЖК.\n\n"
            "Заберемо речі з квартири, дбайливо виперемо, відпрасуємо або відремонтуємо "
            "та повернемо готовими до використання.\n\n"
            "Оберіть послугу в меню нижче."
        )
        await send_banner(message, "welcome", welcome_text, reply_markup=main_menu)


# Кнопка меню замість опису заявки — це не опис: заявку не створюємо, кнопка спрацьовує
# як зазвичай (повторне «Заявка в ательє» просто ще раз показує підказку).
CONSULTATION_SKIP = frozenset(MENU_BUTTONS - {"Головне меню"})


@dp.message(ConsultationState.atelier, ~F.text.in_(CONSULTATION_SKIP))
async def handle_atelier_consultation(message: Message, state: FSMContext):
    if message.text == "Головне меню":
        await state.clear()
        await message.answer(
            "<b>Головне меню</b>\n\n"
            "Ви повернулись до основного меню. Заявку в ательє не було створено.",
            reply_markup=main_menu,
        )
        return

    user = message.from_user
    name = user.full_name
    telegram_id = user.id
    username = f"@{user.username}" if user.username else "—"
    request_number = generate_consultation_number("ATL")

    text = message.text or message.caption or "Фото без опису"

    admin_text = (
        "🧵 <b>Нова заявка в ательє</b>\n\n"
        f"🆔 Заявка: <b>{request_number}</b>\n"
        f"👤 Клієнт: <b>{esc(name)}</b>\n"
        f"🆔 Telegram ID: <code>{telegram_id}</code>\n"
        f"🔗 Username: {esc(username)}\n\n"
        f"💬 Опис:\n{esc(text)}"
    )

    photo_file_id = message.photo[-1].file_id if message.photo else ""

    try:
        atelier_sheet.append_row(
            [
                datetime.now().strftime("%Y-%m-%d %H:%M"),
                name,
                telegram_id,
                username,
                text,
                photo_file_id,
                "Нова",
                "",
                "Нова",
                request_number,
            ],
            value_input_option="RAW",
        )
        print("✅ Заявка ательє записана в лист Atelier")
    except Exception as e:
        print(f"❌ Помилка запису заявки ательє в лист Atelier: {e}")
        logging.error("Помилка запису заявки ательє в лист Atelier", exc_info=True)

    for admin_id in ADMIN_IDS:
        try:
            if message.photo:
                await message.bot.send_photo(
                    admin_id,
                    photo=message.photo[-1].file_id,
                    caption=admin_text,
                    parse_mode="HTML",
                )
            else:
                await message.bot.send_message(
                    admin_id,
                    admin_text,
                    parse_mode="HTML",
                )
        except Exception as e:
            print(f"❌ Помилка відправки заявки ательє адміну {admin_id}: {e}")
            logging.error("Помилка відправки заявки ательє", exc_info=True)

    await message.answer(
        "✓ <b>Заявку в ательє прийнято</b>\n\n"
        f"Номер заявки: <b>{request_number}</b>\n\n"
        "Майстер перегляне опис або фото речі, після чого адміністратор зв’яжеться з Вами "
        "для уточнення деталей, орієнтовної вартості та подальших кроків.",
        reply_markup=main_menu,
    )

    await state.clear()


@dp.message(F.text == "Заявка в ательє", any_state)
async def start_atelier_from_menu(message: Message, state: FSMContext):
    await state.clear()

    await send_banner(
        message,
        "atelier",
        "<b>Консультація ательє</b>\n\n"
        "Опишіть, будь ласка, що потрібно зробити з річчю. "
        "Можна також надіслати фото, щоб майстер краще оцінив задачу.\n\n"
        "Наприклад:\n"
        "• замінити блискавку на куртці\n"
        "• підшити штани\n"
        "• підігнати сукню по фігурі\n\n"
        "Після цього адміністратор зв’яжеться з Вами для уточнення деталей.\n\n"
        "Якщо Ви передумали, натисніть «Головне меню».",
        reply_markup=order_process_kb,
    )

    await state.set_state(ConsultationState.atelier)


@dp.message(F.text == "B2B / прання по кг", any_state)
async def start_b2b_from_menu(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "<b>Заявка для бізнесу</b>\n\n"
        "Напишіть, будь ласка, який текстиль потрібно прати, приблизний обсяг у кг "
        "та як часто потрібна послуга.\n\n"
        "Наприклад:\n"
        "• рушники для салону, 15 кг, 2 рази на тиждень\n"
        "• постільна білизна для апартаментів, 20 кг, щотижня\n\n"
        "Після цього адміністратор зв’яжеться з Вами та запропонує умови.\n\n"
        "Якщо Ви передумали, натисніть «Головне меню».",
        reply_markup=order_process_kb,
    )

    await state.set_state(ConsultationState.b2b)


@dp.message(ConsultationState.b2b, ~F.text.in_(CONSULTATION_SKIP))
async def handle_b2b_consultation(message: Message, state: FSMContext):
    if message.text == "Головне меню":
        await state.clear()
        await message.answer(
            "<b>Головне меню</b>\n\n"
            "Ви повернулись до основного меню. B2B-заявку не було створено.",
            reply_markup=main_menu,
        )
        return

    user = message.from_user
    name = user.full_name
    telegram_id = user.id
    username = f"@{user.username}" if user.username else "—"
    request_number = generate_consultation_number("B2B")

    text = message.text or message.caption or "Фото без опису"
    photo_file_id = message.photo[-1].file_id if message.photo else ""

    admin_text = (
        "🏢 <b>Нова B2B-заявка (Бот)</b>\n\n"
        f"🆔 Заявка: <b>{request_number}</b>\n"
        f"👤 Клієнт: <b>{esc(name)}</b>\n"
        f"🆔 Telegram ID: <code>{telegram_id}</code>\n"
        f"🔗 Username: {esc(username)}\n\n"
        f"💬 Опис:\n{esc(text)}"
    )

    # Формируем ровно 12 элементов под структуру B2B_General
    row_data = [
        datetime.now().strftime("%Y-%m-%d %H:%M"),  # 1. Дата
        "Бот",                                      # 2. Джерело
        request_number,                             # 3. Номер заявки
        name,                                       # 4. Клієнт (Ім'я)
        "",                                         # 5. Телефон (если не собираем на этом шаге)
        text,                                       # 6. Опис / Деталі
        photo_file_id,                              # 7. Фото
        str(telegram_id),                           # 8. Telegram ID
        username,                                   # 9. Username
        "Нова заявка",                              # 10. Статус
        "",                                         # 11. Коментар адміна
        "Нова заявка",                              # 12. Останній повідомлений статус (щоб не слати клієнту «нову заявку» ще раз)
    ]

    try:
        b2b_sheet.append_row(row_data, value_input_option="RAW")
        print("✅ B2B-заявка записана в лист B2B_General")
    except Exception as e:
        print(f"❌ Помилка запису B2B-заявки в лист B2B_General: {e}")
        logging.error("Помилка запису B2B-заявки в лист B2B_General", exc_info=True)

    for admin_id in ADMIN_IDS:
        try:
            if message.photo:
                await message.bot.send_photo(
                    admin_id,
                    photo=message.photo[-1].file_id,
                    caption=admin_text,
                    parse_mode="HTML",
                )
            else:
                await message.bot.send_message(
                    admin_id,
                    admin_text,
                    parse_mode="HTML",
                )
        except Exception as e:
            print(f"❌ Помилка відправки B2B-заявки адміну {admin_id}: {e}")
            logging.error("Помилка відправки B2B-заявки", exc_info=True)

    await message.answer(
        "✓ <b>B2B-заявку прийнято</b>\n\n"
        f"Номер заявки: <b>{request_number}</b>\n\n"
        "Адміністратор перегляне Ваш запит, оцінить обсяг і регулярність послуги, "
        "після чого зв’яжеться з Вами для погодження умов.",
        reply_markup=main_menu,
    )

    await state.clear()


async def check_consultation_statuses(bot: Bot):
    # Пауза перед першим проходом: даємо uvicorn встигнути прив'язатися до порту
    # і відповісти на перевірку Render, перш ніж лізти в синхронний (блокуючий) Google Sheets.
    await asyncio.sleep(25)
    while True:
        try:
            # 🧵 Перевірка заявок Ательє
            atelier_rows = atelier_sheet.get_all_values()[1:]

            for index, row in enumerate(atelier_rows, start=2):
                telegram_id = row[2] if len(row) > 2 else ""
                description = row[4] if len(row) > 4 else "—"
                status = row[6] if len(row) > 6 and row[6] else "Нова"
                admin_comment = row[7] if len(row) > 7 and row[7] else ""
                last_notified_status = row[8] if len(row) > 8 else ""
                request_number = row[9] if len(row) > 9 and row[9] else "—"

                if not telegram_id or status == last_notified_status:
                    continue

                try:
                    await bot.send_message(
                        int(telegram_id),
                        "<b>Оновлення по заявці ательє</b>\n\n"
                        f"Заявка: <b>{request_number}</b>\n"
                        f"Опис: {esc(description)}\n"
                        f"Статус: <b>{client_status(status)}</b>\n"
                        f"Коментар: {admin_comment or '—'}",
                    )

                    atelier_sheet.update_cell(index, 9, status)
                    print(f"✅ Клієнта повідомлено по заявці Ательє, рядок {index}")
                except (TelegramBadRequest, TelegramForbiddenError, ValueError) as e:
                    # Чат не існує / бота заблоковано / некоректний ID —
                    # повторювати марно, фіксуємо статус, щоб цикл не крутився
                    logging.warning(f"Atelier: не доставлено, рядок {index}: {e}")
                    try:
                        atelier_sheet.update_cell(index, 9, status)
                    except Exception:
                        logging.error("Не вдалося зафіксувати статус Atelier", exc_info=True)

                except Exception as e:
                    print(
                        f"Не вдалося повідомити клієнта Atelier, рядок {index}: {e}"
                    )
                    logging.error("Помилка повідомлення клієнта Atelier", exc_info=True)

            # 🏢 Перевірка B2B-заявок
            b2b_rows = b2b_sheet.get_all_values()[1:]

            for index, row in enumerate(b2b_rows, start=2):
                # Реальна структура B2B_General: Дата,Джерело,Номер заявки,Клієнт,Телефон,
                # Опис,Фото,Telegram ID,Username,Статус,Коментар адміна,Останній повідомлений статус
                request_number = row[2] if len(row) > 2 and row[2] else "—"
                description = row[5] if len(row) > 5 else "—"
                telegram_id = row[7] if len(row) > 7 else ""
                status = row[9] if len(row) > 9 and row[9] else "Нова заявка"
                admin_comment = row[10] if len(row) > 10 and row[10] else ""
                last_notified_status = row[11] if len(row) > 11 else ""

                if not telegram_id or status == last_notified_status:
                    continue

                try:
                    await bot.send_message(
                        int(telegram_id),
                        "<b>Оновлення по B2B-заявці</b>\n\n"
                        f"Заявка: <b>{request_number}</b>\n"
                        f"Опис: {esc(description)}\n"
                        f"Статус: <b>{client_status(status)}</b>\n"
                        f"Коментар: {admin_comment or '—'}",
                    )

                    b2b_sheet.update_cell(index, 12, status)
                    print(f"✅ Клієнта повідомлено по B2B-заявці, рядок {index}")

                except (TelegramBadRequest, TelegramForbiddenError, ValueError) as e:
                    logging.warning(f"B2B: не доставлено, рядок {index}: {e}")
                    try:
                        b2b_sheet.update_cell(index, 12, status)
                    except Exception:
                        logging.error("Не вдалося зафіксувати статус B2B", exc_info=True)


                except Exception as e:
                    print(f"❌ Не вдалося повідомити клієнта B2B, рядок {index}: {e}")
                    logging.error("Помилка повідомлення клієнта B2B", exc_info=True)

        except Exception as e:
            print(f"❌ Помилка перевірки статусів консультацій: {e}")
            logging.error("Помилка перевірки статусів консультацій", exc_info=True)

        await asyncio.sleep(60)


@dp.message(F.text == "Скасувати замовлення", any_state)
async def global_cancel(message: Message, state: FSMContext):
    current_state = await state.get_state()
    user_data = await state.get_data()

    # Если клиент не находится в процессе оформления заказа
    if current_state is None or not user_data:
        await message.answer(
            "У Вас немає активного оформлення замовлення.", reply_markup=main_menu
        )
        return

    apartment = user_data.get("apartment", "—")
    items = user_data.get("items", "—")
    time_text = user_data.get("time", "—")
    phone = normalize_phone(user_data.get("phone", ""))
    name = message.from_user.full_name
    date = datetime.now().strftime("%Y-%m-%d")
    order_number = generate_order_number()
    recognized_table_text = "Скасовано"

    row_data = [
        date,  # A — Дата
        name,  # B — Ім'я
        phone,  # C — Телефон
        apartment,  # D — Квартира
        items,  # E — Речі
        time_text,  # F — Час
        "❌ Скасовано користувачем",  # G — Скасування
        "—",  # H — Підписка
        "❌ Скасовано",  # I — Статус
        "",  # J — Повідомлено
        0,  # K — Сума
        "",  # L — Фото
        order_number,  # M — Номер замовлення
        "❌ Скасовано",  # N — Останній повідомлений статус (клієнт сам скасував, сповіщати не треба)
        recognized_table_text,  # O — Розпізнано
        str(message.from_user.id),  # P — telegram_id
    ]

    try:
        sheet.append_row(row_data, value_input_option="RAW")
        print("🚫 Скасування записано в таблицю.")
    except Exception as e:
        print(f"❌ Помилка запису скасування: {e}")
        logging.error("Помилка запису скасування", exc_info=True)

    await state.clear()

    await message.answer(
        "Оформлення замовлення скасовано. Ви повернулись до головного меню.",
        reply_markup=main_menu,
    )


@dp.message(F.text == "Головне меню", any_state)
async def back_to_main_menu(message: Message, state: FSMContext):
    await state.clear()

    if message.from_user.id in ADMIN_IDS:
        await message.answer(
            "🏠 <b>Адмін-меню</b>\n\n" "Ви повернулись до панелі керування.",
            reply_markup=admin_kb,
        )
    else:
        await message.answer(
            "<b>Головне меню</b>\n\n"
            "Ви повернулись до основного меню. Оберіть потрібну дію нижче.",
            reply_markup=main_menu,
        )


# Mini App — основний спосіб замовлення (план модернізації, крок 2.1, 2026-12-07):
# каталог із цінами, знижка до оформлення, без помилок розпізнавання тексту.
MINI_APP_URL = os.getenv("MINI_APP_URL", "https://mykich.github.io/mini/frontend/")
MENU_BUTTON_TEXT = "Замовити"


def order_choice_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Обрати речі в каталозі", web_app=WebAppInfo(url=MINI_APP_URL))],
        [InlineKeyboardButton(text="Написати списком у чаті", callback_data="order:text")],
    ])


async def setup_menu_button():
    """Кнопка «Замовити» біля поля вводу відкриває Mini App (для всіх чатів із ботом)."""
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text=MENU_BUTTON_TEXT, web_app=WebAppInfo(url=MINI_APP_URL))
        )
    except Exception as e:
        logging.warning(f"Кнопку меню Mini App не встановлено: {e}")


@dp.message(F.text == "Здати речі")
async def start_order(message: Message, state: FSMContext):
    current_state = await state.get_state()
    # Із незаповненої заявки в ательє / B2B переходимо до замовлення
    if current_state in (ConsultationState.atelier.state, ConsultationState.b2b.state):
        await state.clear()
        current_state = None
    if current_state is not None:
        await message.answer(
            "Ви вже оформлюєте замовлення.\n\n"
            "Продовжіть поточне оформлення або натисніть «Скасувати замовлення».",
            reply_markup=main_menu,
        )
        return
    await message.answer(
        "<b>Здати речі</b>\n\n"
        "Найзручніше обрати речі в каталозі: ціни, Ваша знижка й підсумок видно одразу, "
        "там же оберете час забору.\n\n"
        "Або напишіть список у чаті, і адміністратор погодить вартість.",
        reply_markup=order_choice_kb(),
    )


@dp.callback_query(F.data == "order:text")
async def order_text_chosen(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not callback.message:
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    fake = callback.message.model_copy(update={"from_user": callback.from_user, "text": "Здати речі"})
    await start_text_order(fake, state)


async def start_text_order(message: Message, state: FSMContext):
    """Замовлення списком у чаті (як було до Mini App)."""
    current_state = await state.get_state()

    # Із незаповненої заявки в ательє / B2B переходимо до замовлення
    if current_state in (ConsultationState.atelier.state, ConsultationState.b2b.state):
        await state.clear()
        current_state = None

    if current_state is not None:
        await message.answer(
            "Ви вже оформлюєте замовлення.\n\n"
            "Продовжіть поточне оформлення або натисніть «Скасувати замовлення».",
            reply_markup=main_menu,
        )
        return

    telegram_id = message.from_user.id
    client = get_client_by_telegram_id(telegram_id)

    if client:
        name = client["name"]
        apartment = client["apartment"]
        phone = client["phone"]

        await state.update_data(apartment=apartment, phone=phone)

        await message.answer(
            f"<b>{esc(name)}</b>, раді бачити Вас знову.\n\n"
            f"Квартира: <b>{esc(apartment)}</b>\n\n"
            "Напишіть, будь ласка, які речі потрібно передати в роботу.\n"
            "Наприклад: <b>2 сорочки, джинси та куртка</b>.\n\n"
            "Якщо передумали, натисніть «Головне меню».",
            reply_markup=order_process_kb,
        )

        await state.set_state(OrderLaundry.items)

    else:
        await message.answer(
            "<b>Оформлення замовлення</b>\n\n"
            "Почнемо з кількох коротких питань, щоб ми могли забрати речі та передати їх у роботу.\n\n"
            "Вкажіть, будь ласка, номер квартири, з якої потрібно забрати речі.\n\n"
            "Якщо передумали, натисніть «Головне меню».",
            reply_markup=order_process_kb,
        )

        await state.set_state(OrderLaundry.apartment)


@dp.message(OrderLaundry.apartment)
async def ask_items(message: Message, state: FSMContext):
    if message.text == "Скасувати замовлення":
        await global_cancel(message, state)
        return
    if is_menu_button(message.text):
        await message.answer(
            "Ви зараз оформлюєте замовлення.\n\n"
            "Напишіть номер квартири або натисніть «Скасувати замовлення».",
            reply_markup=main_menu,
        )
        return
    await state.update_data(apartment=message.text)
    await message.answer(
        "Напишіть, будь ласка, які речі потрібно передати в роботу.\n"
        "Наприклад: <b>2 сорочки, джинси та куртка</b>.",
        reply_markup=order_process_kb,
    )
    await state.set_state(OrderLaundry.items)


@dp.message(OrderLaundry.items)
async def ask_photo(message: Message, state: FSMContext):
    if message.text == "Скасувати замовлення":
        await global_cancel(message, state)
        return
    if is_menu_button(message.text):
        await message.answer(
            "Ви зараз оформлюєте замовлення.\n\n"
            "Напишіть, будь ласка, що потрібно забрати, або натисніть «Скасувати замовлення».",
            reply_markup=main_menu,
        )
        return
    await state.update_data(items=message.text)

    await message.answer(
        "Бажаєте додати фото речей?\n\n"
        "Фото допоможе нам точніше оцінити стан виробу, плями або складність роботи.\n\n"
        "Можете надіслати фото одним повідомленням або натиснути «Пропустити».",
        reply_markup=photo_menu,
    )

    await state.set_state(OrderLaundry.photo)


@dp.message(OrderLaundry.photo)
async def process_photo(message: Message, state: FSMContext):
    if message.text == "Скасувати замовлення":
        await global_cancel(message, state)
        return

    # Клиент нажал кнопку "Добавить фото"
    if message.text == "Додати фото":
        await message.answer(
            "Надішліть, будь ласка, фото речей одним повідомленням."
        )
        return

    # Клиент решил пропустить фото
    # Клієнт вирішив пропустити фото
    if message.text == "Пропустити":
        await state.update_data(photo="")

        await message.answer(PICKUP_PROMPT, reply_markup=pickup_kb())

        await state.set_state(OrderLaundry.time)
        return

    # Клиент отправил фото
    if message.photo:
        photo_id = message.photo[-1].file_id
        await state.update_data(photo=photo_id)

        await message.answer("Фото додано до замовлення.\n\n" + PICKUP_PROMPT, reply_markup=pickup_kb())

        await state.set_state(OrderLaundry.time)
        return

    await message.answer(
        "Надішліть фото речей одним повідомленням або натисніть «Пропустити».",
        reply_markup=photo_menu,
    )


@dp.message(OrderLaundry.time)
async def ask_phone(message: Message, state: FSMContext):
    if message.text == "Скасувати замовлення":
        await global_cancel(message, state)
        return

    if is_menu_button(message.text):
        await message.answer(
            "Ви зараз оформлюєте замовлення.\n\n"
            "Напишіть зручний день/час або натисніть «Скасувати замовлення».",
            reply_markup=main_menu,
        )
        return

    if message.text == OTHER_TIME:
        await message.answer(
            "Напишіть, будь ласка, зручний день і час.\n"
            "Наприклад: <b>завтра після 19:00</b>. Адміністратор підтвердить.",
            reply_markup=order_process_kb,
        )
        return
    time_text = message.text
    if time_text == BRING_MYSELF:
        time_text = "Принесе сам (Пн–Пт до 19:00, Сб до 17:00)"
    await state.update_data(time=time_text)

    user_data = await state.get_data()
    saved_phone = normalize_phone(user_data.get("phone", ""))

    if saved_phone:
        await confirm_order_auto_phone(message, state)
    else:
        contact_keyboard = ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="Надати номер телефону", request_contact=True)]
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )

        await message.answer(
            "Вкажіть, будь ласка, номер телефону для зв’язку.\n\n"
            "Можете натиснути кнопку нижче, щоб надіслати номер автоматично, "
            "або написати його вручну у форматі <b>+380XXXXXXXXX</b>.\n\n"
            "Менеджер зможе уточнити деталі замовлення або погодити вартість перед початком роботи.",
            reply_markup=contact_keyboard,
        )

        await state.set_state(OrderLaundry.phone)


# PER_KG_ITEMS (позиції з ціною за кілограм) приходить з prices.py


def analyze_order_items(items_text):
    total = 0
    recognized_items = []

    if not items_text:
        return total, recognized_items

    text = str(items_text).lower()
    # Кома лишається окремим знаком: вона відділяє позиції (див. «річ після послуги ательє» нижче)
    text = text.replace(",", " , ")
    text = text.replace("м²", "м2").replace("кв.м", "м2").replace("кв м", "м2")
    text = text.replace(".", " ")

    word_numbers = {
        "один": 1,
        "одна": 1,
        "одне": 1,
        "два": 2,
        "дві": 2,
        "две": 2,
        "три": 3,
        "чотири": 4,
        "четыре": 4,
        "п'ять": 5,
        "пʼять": 5,
        "пять": 5,
    }

    # Усі слова-синоніми від найдовшого до найкоротшого: «куртка джинсова» має
    # розпізнатися раніше, ніж просто «куртка», навіть якщо вони в різних позиціях.
    sorted_aliases = sorted(
        ((alias.lower(), item_name) for item_name, aliases in ITEM_ALIASES.items() for alias in aliases),
        key=lambda x: len(x[0]),
        reverse=True,
    )
    seen_items = set()

    for alias_lower, item_name in sorted_aliases:
        if item_name in seen_items:
            continue
        price = PRICE_LIST.get(item_name, 0)

        if alias_lower not in text:
            continue
        quantity = 1

        pattern_digit = r"(\d+)\s+" + re.escape(alias_lower)
        match_digit = re.search(pattern_digit, text)

        # «штори 6 м2», «кросівки 2 пари», «сорочка 3 шт» — кількість після назви з одиницею
        match_after = re.search(re.escape(alias_lower) + r"\s+(\d+)\s*(?:м2|пар[аи]?|шт)\b", text)

        if match_digit:
            quantity = int(match_digit.group(1))
        elif match_after:
            quantity = int(match_after.group(1))
        else:
            for word, number in word_numbers.items():
                pattern_word = (
                    r"\b" + re.escape(word) + r"\s+" + re.escape(alias_lower)
                )

                if re.search(pattern_word, text):
                    quantity = number
                    break

        is_atelier = item_name in ATELIER_ITEMS
        if item_name in PER_KG_ITEMS:
            item_total = 0  # ціна за кг — сума після зважування
        else:
            item_total = price * quantity
        # Ательє не входить у суму прання: без знижки й поза накопиченням Club
        # (як у Mini App і PRICING.md); вартість погоджує майстер після огляду
        if not is_atelier:
            total += item_total

        recognized_items.append(
            {
                "name": item_name,
                "quantity": quantity,
                "price": price,
                "total": item_total,
                "atelier": is_atelier,
            }
        )

        # Прибираємо розпізнану фразу разом з її кількістю і ставимо роздільник «;»,
        # щоб число від сусідньої позиції не «перескочило» на наступну
        # (раніше «2 сорочки, джинси» рахувалось як джинси × 2).
        # Після послуги ательє прибираємо й назву речі, до якої вона стосується:
        # «вкоротити рукави сорочки» — це не ще й прання сорочки.
        tail = r"(?:\s+(?!(?:та|і|й|и|а)\b)[a-zа-яіїєґ'ʼ]+)?" if is_atelier else ""
        unit = r"(?:\s+\d+\s*(?:м2|пар[аи]?|шт)\b)?"
        text = re.sub(r"(?:\d+\s+)?" + re.escape(alias_lower) + unit + tail, " ; ", text)
        seen_items.add(item_name)

    return total, recognized_items


def format_recognized_text(recognized_items):
    """Блок «Розпізнано» для клієнта й адміністратора (HTML)."""
    if not recognized_items:
        return (
            "\n\nНе вдалося автоматично розпізнати позиції з прайсу.\n"
            "Адміністратор уточнить суму після огляду."
        )
    text = "\n\n<b>Розпізнано:</b>\n"
    atelier = []
    for item in recognized_items:
        if item.get("atelier"):
            atelier.append(item)
        elif item["name"] in PER_KG_ITEMS:
            text += f"• {item['name']} — {item['price']} грн/кг, сума після зважування\n"
        else:
            text += f"• {item['name']} × {item['quantity']} — {item['total']} грн\n"
    if atelier:
        text += "\n<b>Ательє</b> (окремо від прання, без знижки; майстер погодить вартість після огляду):\n"
        for item in atelier:
            text += f"• {item['name']} × {item['quantity']} — {item['total']} грн\n"
    return text


def build_recognized_table_text(recognized_items):
    if not recognized_items:
        return "Не розпізнано"

    parts = []

    for item in recognized_items:
        if item["name"] in PER_KG_ITEMS:
            parts.append(f"{item['name']} — {item['price']} грн/кг, після зважування")
        elif item.get("atelier"):
            parts.append(f"{item['name']} × {item['quantity']} — {item['total']} грн (ательє, окремо)")
        else:
            parts.append(f"{item['name']} × {item['quantity']} — {item['total']} грн")

    return "; ".join(parts)


# =========================
# UTILS / ДОПОМІЖНІ ФУНКЦІЇ
# =========================
def is_duplicate_order(phone, items, minutes=10):
    try:
        records = sheet.get_all_values()

        if not records:
            return False

        headers = records[0]
        rows = records[1:]

        phone_index = headers.index("Телефон")
        items_index = headers.index("Речі")
        cancel_index = headers.index("Скасування")
        order_number_index = headers.index("Номер замовлення")

        current_phone = normalize_phone(phone)
        current_items = str(items).strip().lower()

        now = datetime.now()

        for row in reversed(rows):
            if len(row) <= max(
                phone_index, items_index, cancel_index, order_number_index
            ):
                continue

            row_phone = normalize_phone(row[phone_index])
            row_items = str(row[items_index]).strip().lower()
            row_cancel = str(row[cancel_index]).strip()
            row_order_number = str(row[order_number_index]).strip()

            if row_phone[-10:] != current_phone[-10:]:
                continue

            if row_items != current_items:
                continue

            if "Скасовано" in row_cancel:
                continue

            # Пример номера: PV-1779186114
            if row_order_number.startswith("PV-"):
                try:
                    timestamp = int(row_order_number.replace("PV-", ""))
                    order_time = datetime.fromtimestamp(timestamp)

                    if now - order_time <= timedelta(minutes=minutes):
                        return True

                except ValueError:
                    continue

        return False

    except Exception as e:
        print(f"❌ Помилка перевірки дубля замовлення: {e}")
        logging.error("Помилка перевірки дубля замовлення", exc_info=True)
        return False


def generate_order_number():
    return f"PV-{int(datetime.now().timestamp())}"


def generate_consultation_number(prefix: str) -> str:
    return f"{prefix}-{int(datetime.now().timestamp())}"


@dp.message(OrderLaundry.phone)
async def confirm_order(message: Message, state: FSMContext):
    phone = ""

    if message.contact:
        phone = normalize_phone(message.contact.phone_number)
    elif message.text:
        phone = normalize_phone(message.text)

    if not phone or len(phone) < 10:
        await message.answer(
            "Будь ласка, натисніть кнопку «Надати номер телефону» "
            "або напишіть номер вручну у форматі +380XXXXXXXXX."
        )
        return

    user_data = await state.get_data()

    apartment = user_data.get("apartment", "Невідомо")
    items = user_data.get("items", "Невідомо")
    time_text = user_data.get("time", "Невідомо")
    photo_file_id = user_data.get("photo", "")

    date = datetime.now().strftime("%Y-%m-%d")
    order_number = generate_order_number()

    name = message.from_user.full_name

    order_amount, recognized_items = analyze_order_items(items)
    recognized_table_text = build_recognized_table_text(recognized_items)
    amount_before_discount = order_amount
    order_amount, club_discount, discount_source, abon = apply_best_discount(
        order_amount, message.from_user.id, phone
    )
    # Колонка «Підписка» — рівень активного абонемента Private (інакше порожньо)
    subscription_status = abon["label"] if abon["active"] else ""
    discount_line = (
        f"\nЗнижка ({discount_source}) −{club_discount}% (без знижки {amount_before_discount} грн)"
        if club_discount
        else ""
    )

    if is_duplicate_order(phone, items):
        await message.answer(
            "Схоже, таке замовлення вже було створено нещодавно.\n"
            "Ми вже отримали Вашу заявку.",
            reply_markup=main_menu,
        )
        await state.clear()
        return

    try:
        save_new_client(message.from_user.id, name, phone, apartment)
    except Exception as e:
        print(f"❌ Помилка збереження клієнта: {e}")
        logging.error("Помилка збереження клієнта", exc_info=True)

    try:
        sheet.append_row(
            [
                date,
                name,
                phone,
                apartment,
                items,
                time_text,
                "",
                subscription_status,
                "Очікує",
                "",
                order_amount,
                photo_file_id,
                order_number,
                "Очікує",  # N — Останній повідомлений статус: клієнт уже бачив підтвердження
                recognized_table_text,
                str(message.from_user.id),
            ],
            value_input_option="RAW",
        )

    except Exception as e:
        print(f"❌ Помилка запису в таблицю: {e}")
        logging.error("Помилка запису в таблицю", exc_info=True)
    recognized_text = ""

    recognized_text = format_recognized_text(recognized_items)

    if order_amount > 0:
        amount_text = f"Орієнтовна сума: <b>{order_amount} грн</b>{discount_line}"
    else:
        amount_text = "Орієнтовна сума буде уточнена адміністратором після огляду."

    # 📩 Отправка админу
    for admin_id in ADMIN_IDS:
        try:
            admin_text = (
                f"🆕 <b>Нове замовлення!</b>\n\n"
                f"🆔 {order_number}\n"
                f"👤 {esc(name)}\n"
                f"📞 {phone}\n"
                f"🏢 Квартира: {esc(apartment)}\n"
                f"👚 Речі: {esc(items)}\n"
                f"🕓 Час: {esc(time_text)}\n"
                f"💰 Орієнтовна сума: {order_amount} грн"
                f"{discount_line}"
                f"{recognized_text}"
            )

            if photo_file_id:
                await bot.send_photo(
                    chat_id=admin_id, photo=photo_file_id, caption=admin_text,
                    reply_markup=quick_status_kb(order_number),
                )
            else:
                await bot.send_message(chat_id=admin_id, text=admin_text,
                                       reply_markup=quick_status_kb(order_number))

        except Exception as e:
            print(f"❌ Помилка надсилання адміну: {e}")
            logging.error("Помилка надсилання адміну", exc_info=True)

    await message.answer(
        "✓ <b>Замовлення прийнято</b>\n\n"
        f"Номер замовлення: <b>{order_number}</b>\n"
        f"Квартира: <b>{esc(apartment)}</b>\n"
        f"Речі: <b>{esc(items)}</b>\n"
        f"Час забору: <b>{esc(time_text)}</b>\n"
        f"{amount_text}"
        f"{recognized_text}\n\n"
        "Адміністратор перегляне замовлення, за потреби уточнить деталі "
        "та погодить фінальну вартість перед початком роботи.",
        reply_markup=main_menu,
    )

    await state.clear()


# ------------------------------------------------------


async def confirm_order_auto_phone(message: Message, state: FSMContext):
    user_data = await state.get_data()

    apartment = user_data.get("apartment", "Невідомо")
    items = user_data.get("items", "Невідомо")
    time_text = user_data.get("time", "Невідомо")
    phone = user_data.get("phone", "")
    photo_file_id = user_data.get("photo", "")  # Вытягиваем по правильному ключу

    name = message.from_user.full_name
    date = datetime.now().strftime("%Y-%m-%d")

    order_number = generate_order_number()
    order_amount, recognized_items = analyze_order_items(items)
    recognized_table_text = build_recognized_table_text(recognized_items)
    amount_before_discount = order_amount
    order_amount, club_discount, discount_source, abon = apply_best_discount(
        order_amount, message.from_user.id, phone
    )
    # Колонка «Підписка» — рівень активного абонемента Private (інакше порожньо)
    subscription_status = abon["label"] if abon["active"] else ""
    discount_line = (
        f"\nЗнижка ({discount_source}) −{club_discount}% (без знижки {amount_before_discount} грн)"
        if club_discount
        else ""
    )

    if is_duplicate_order(phone, items):
        await message.answer(
            "Схоже, таке замовлення вже було створено нещодавно.\n"
            "Ми вже отримали Вашу заявку.",
            reply_markup=main_menu,
        )
        await state.clear()
        return

    row_data = [
        date,  # 0: Дата
        name,  # 1: Ім'я
        phone,  # 2: Телефон
        apartment,  # 3: Квартира
        items,  # 4: Речі
        time_text,  # 5: Час
        "",  # 6: Скасування
        subscription_status,  # 7: Підписка
        "Очікує",  # I: Статус
        "",  # J: Повідомлено
        order_amount,  # K: Сума
        photo_file_id,  # L: Фото
        order_number,  # M: Номер замовлення
        "Очікує",  # N: Останній повідомлений статус — клієнт уже бачив підтвердження
        recognized_table_text,  # O: Розпізнано
        str(message.from_user.id),  # P: telegram_id
    ]

    try:
        sheet.append_row(row_data, value_input_option="RAW")
    except Exception as e:
        print(f"❌ Помилка запису в таблицю: {e}")
        logging.error("Помилка запису в таблицю", exc_info=True)

    recognized_text = ""

    recognized_text = format_recognized_text(recognized_items)

    if order_amount > 0:
        amount_text = f"Орієнтовна сума: <b>{order_amount} грн</b>{discount_line}"
    else:
        amount_text = "Орієнтовна сума буде уточнена адміністратором після огляду."

    await message.answer(
        "✓ <b>Замовлення прийнято</b>\n\n"
        f"Номер замовлення: <b>{order_number}</b>\n"
        f"Квартира: <b>{esc(apartment)}</b>\n"
        f"Речі: <b>{esc(items)}</b>\n"
        f"Час забору: <b>{esc(time_text)}</b>\n"
        f"{amount_text}"
        f"{recognized_text}\n\n"
        "Адміністратор перегляне замовлення, за потреби уточнить деталі "
        "та погодить фінальну вартість перед початком роботи.",
        reply_markup=main_menu,
    )
    # фото админу ------------------------------------------
    for admin_id in ADMIN_IDS:
        try:
            admin_text = (
                f"🆕 <b>Нове замовлення!</b>\n\n"
                f"🆔 {order_number}\n"
                f"👤 {esc(name)}\n"
                f"📞 {phone}\n"
                f"🏢 Квартира: {esc(apartment)}\n"
                f"👚 Речі: {esc(items)}\n"
                f"🕓 Час: {esc(time_text)}\n"
                f"💰 Орієнтовна сума: {order_amount} грн"
                f"{discount_line}"
                f"{recognized_text}"
            )

            if photo_file_id:
                await bot.send_photo(
                    chat_id=admin_id, photo=photo_file_id, caption=admin_text,
                    reply_markup=quick_status_kb(order_number),
                )
            else:
                await bot.send_message(chat_id=admin_id, text=admin_text,
                                       reply_markup=quick_status_kb(order_number))

        except Exception as e:
            print(f"❌ Помилка надсилання адміну: {e}")
            logging.error("Помилка надсилання адміну", exc_info=True)

    # -------------------------------------------

    await state.clear()


# ---------------- ПРАЙС --------------------
# 2026-12-07 (модернізація 2.3): розділи прайсу відкриваються інлайн-кнопками під банером.
# Перший розділ приходить одним повідомленням, далі кнопки лише змінюють це повідомлення,
# тож у чаті не накопичується стрічка прайсів. Старі кнопки клавіатури (Прання, Ательє…)
# працюють як раніше — вони беруть той самий текст із price_section_text().
PRICE_SECTIONS = [
    ("wash", "Прання"),
    ("outer", "Верхній одяг"),
    ("textile", "Домашній текстиль"),
    ("atelier", "Ательє"),
    ("b2b", "B2B / по кг"),
    ("inspect", "Після огляду"),
]

PRICE_INTRO = (
    "<b>Оберіть розділ прайсу:</b>\n\n"
    "Прання — повсякденні речі, прасування, додаткові послуги\n"
    "Верхній одяг — пуховики, куртки, пальта, взуття, аксесуари\n"
    "Домашній текстиль — постіль, рушники, пледи, штори\n"
    "Ательє — ремонт та підгонка одягу\n"
    "B2B / по кг — для партій текстилю\n"
    "Після огляду — складні речі"
)


def price_sections_kb(current=None):
    buttons = [
        InlineKeyboardButton(text=f"· {title} ·" if key == current else title, callback_data=f"price:{key}")
        for key, title in PRICE_SECTIONS
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text="Обрати речі в каталозі", web_app=WebAppInfo(url=MINI_APP_URL))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(F.text == "Прайс", any_state)
async def open_price_menu(message: Message, state: FSMContext):
    await state.clear()
    await send_banner(message, "price", PRICE_INTRO, reply_markup=price_sections_kb())


def _price_block(key):
    return f"<b>{section_title(key)}</b>\n{section_lines(key)}"


ORDER_HINT = "Щоб оформити замовлення, натисніть <b>«Здати речі»</b> або оберіть речі в каталозі."


def price_section_text(key):
    if key == "wash":
        return (
            "<b>Прання</b>\n\n"
            "Для речей щоденного використання, які можна прати у воді.\n\n"
            f"{section_lines('clothing')}\n\n"
            f"{_price_block('ironing')}\n\n"
            f"{_price_block('extra')}\n\n"
            f"{price_note()}"
            f"{ORDER_HINT}"
        )
    if key == "outer":
        return (
            "<b>Верхній одяг</b>\n\n"
            "Догляд за куртками, пуховиками, пальтами та сезонним одягом.\n\n"
            f"{section_lines('outerwear')}\n\n"
            f"{_price_block('aquaclean')}\n\n"
            f"{_price_block('shoes')}\n\n"
            f"{_price_block('accessories')}\n\n"
            "Шкіра, замша, хутро та речі зі складним декором приймаються тільки після огляду.\n\n"
            f"{price_note()}"
            f"{ORDER_HINT}"
        )
    if key == "textile":
        return (
            "<b>Домашній текстиль</b>\n\n"
            "Прання та догляд за текстилем для дому: постіль, рушники, пледи, ковдри, штори.\n\n"
            f"{section_lines('textile')}\n\n"
            f"{price_note()}"
            f"{ORDER_HINT}"
        )
    if key == "atelier":
        return (
            "<b>Ательє</b>\n\n"
            "Ремонт, підгонка та відновлення одягу. Ціни без вартості фурнітури.\n\n"
            f"{section_lines('atelier')}\n"
            "Підгонка по фігурі, заміна підкладки, реставрація — після огляду\n\n"
            f"{price_note()}"
            "Щоб оформити замовлення або консультацію, натисніть <b>«Здати речі»</b>."
        )
    if key == "b2b":
        lines, minimum = b2b_text()
        return (
            "<b>B2B / прання по кг</b>\n\n"
            "Для бізнесу, ОСББ, салонів, студій, апартаментів та регулярних партій текстилю.\n\n"
            f"{lines}\n\n"
            "B2B-тариф діє для партій одного типу тканини, кольору або призначення.\n\n"
            "Змішані речі рахуються за роздрібним прайсом (поштучно).\n"
            f"{minimum}"
            "Для прорахунку напишіть нам кількість, тип текстилю та регулярність замовлень."
        )
    if key == "inspect":
        return (
            "<b>Речі, які приймаємо тільки після огляду</b>\n\n"
            "Деякі вироби потребують попередньої оцінки, щоб ми могли безпечно підібрати спосіб чистки.\n\n"
            "Приймаємо після огляду:\n"
            f"{inspection_list()}\n"
            "• штори / тюль\n\n"
            "<b>Можемо відмовити у чистці</b>, якщо є високий ризик пошкодження виробу.\n\n"
            "Остаточна вартість та можливість чистки визначаються після огляду технологом.\n"
            "Перед початком роботи ми погоджуємо вартість із клієнтом.\n\n"
            "Щоб передати річ на огляд, натисніть <b>«Здати речі»</b>."
        )
    return PRICE_INTRO


@dp.callback_query(F.data.startswith("price:"))
async def price_section_pressed(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":", 1)[1]
    await callback.answer()
    if not callback.message or key not in dict(PRICE_SECTIONS):
        return
    text, kb = price_section_text(key), price_sections_kb(current=key)
    if callback.message.photo:
        # Під банером — перший розділ надсилаємо окремим повідомленням (підпис фото обмежений 1024 символами)
        await callback.message.answer(text, reply_markup=kb)
        return
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception as e:
        # «message is not modified» — клієнт натиснув той самий розділ
        if "not modified" not in str(e):
            logging.warning("Прайс: не вдалося змінити повідомлення: %s", e)
            await callback.message.answer(text, reply_markup=kb)


# Старі кнопки клавіатури прайсу (у клієнтів могла лишитись клавіатура до 2026-12-07)
PRICE_BUTTON_KEYS = {title: key for key, title in PRICE_SECTIONS}


@dp.message(F.text.in_(set(PRICE_BUTTON_KEYS)), any_state)
async def price_section_from_keyboard(message: Message, state: FSMContext):
    await state.clear()
    key = PRICE_BUTTON_KEYS[message.text]
    await message.answer(price_section_text(key), reply_markup=price_sections_kb(current=key))


# ---------------- ГРАФІК --------------------
@dp.message(F.text == "Графік та доставка", any_state)
async def open_schedule_menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Оберіть розділ:", reply_markup=schedule_menu)


@dp.message(F.text == "Графік роботи", any_state)
async def send_schedule(message: Message, state: FSMContext):
    await message.answer(
        "<b>Графік роботи:</b>\n"
        "Пн – Сб: 08:00 – 21:00\n"
        "Приймання речей: Пн – Пт до 19:00, Сб до 17:00\n"
        "Нд — вихідний\n\n"
        "Речі, передані пізніше, ми беремо в роботу наступного робочого дня.\n\n"
        "<b>Контакти:</b>\n"
        "Телефон: +380 93 925 82 16\n"
        "E-mail: info@pralnyavdoma.com.ua\n"
        "Сайт: pralnyavdoma.com.ua"
    )


@dp.message(F.text == "Умови доставки", any_state)
async def send_delivery_info(message: Message, state: FSMContext):
    await message.answer(
        "<b>Умови доставки:</b>\n"
        "Забираємо речі з Вашої квартири і повертаємо до дверей.\n\n"
        f"{delivery_text()}"
    )


@dp.message(F.text == "Назад до меню", any_state)
async def back_to_main_from_schedule(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Ви повернулись до головного меню.", reply_markup=main_menu)


# Підписку прибрано 2026-11-25: діє лише програма лояльності Pralnya Club.
# Обробник лишається для старих кнопок, які ще можуть бути на клавіатурі клієнта.
# Старі кнопки «Підписка» (до 2026-11-25) ведуть на абонемент Private (рішення 2026-12-03).
@dp.message(F.text.in_({"Підписка", "💳 Підписка", "Оформити підписку", "🔔 Оформити підписку"}), any_state)
async def handle_subscription(message: Message, state: FSMContext):
    await client_abonement(message, state)


@dp.message(F.text == "Повернутись до меню", any_state)
async def return_to_main_menu(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "<b>Головне меню</b>\n\n"
        "Ви повернулись до основного меню. Оберіть потрібну дію нижче.",
        reply_markup=main_menu,
    )


@dp.message(F.text == "Види чистки", any_state)
async def send_cleaning_types(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "• <b>Машинне прання</b> — стандартне очищення з використанням пральних машин.\n"
        "• <b>Ручна чистка</b> — делікатна обробка вручну з використанням плямовивідного столу.\n"
        "• <b>Озонування</b> — усунення запахів та бактерій за допомогою озону.",
        reply_markup=main_menu,
    )


@dp.message(F.text == "Зв’язатися з нами", any_state)
async def contact_info(message: Message, state: FSMContext):
    await state.clear()

    kb = ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="Написати адміністратору"),
                KeyboardButton(text="Написати в чат бота"),
            ],
            [KeyboardButton(text="Назад до меню")],
        ],
        resize_keyboard=True,
    )

    await message.answer(
        "Оберіть зручний спосіб зв’язку з адміністратором:", reply_markup=kb
    )


@dp.message(F.text == "Написати в чат бота")
async def start_contact_via_bot(message: Message, state: FSMContext):
    await state.set_state(ChatWithAdmin.waiting_for_message)
    await message.answer(
        "Напишіть Ваше повідомлення адміністратору. Він відповість Вам через цей бот."
    )


@dp.message(ChatWithAdmin.waiting_for_message)
async def forward_user_message(message: Message, state: FSMContext):
    user_id = message.from_user.id
    user_name = message.from_user.full_name

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"📨 Повідомлення від <b>{user_name}</b>:\n\n{message.text}\n\n"
                f"Натисніть /reply_{user_id} щоб відповісти.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            print(f"❌ Помилка надсилання адміну: {e}")
            logging.error("Помилка надсилання адміну", exc_info=True)

    await message.answer("Повідомлення надіслано. Очікуйте відповідь.")
    await state.clear()


@dp.message(F.text.startswith("/reply_"))
async def reply_to_user_command(message: Message, state: FSMContext):
    # Лише адміністратор може писати клієнтам від імені бота
    if message.from_user.id not in ADMIN_IDS:
        return
    parts = message.text.split("_")
    if len(parts) != 2:
        await message.answer("❌ Невірна команда.")
        return

    try:
        target_user_id = int(parts[1])
        await state.update_data(reply_to_user=target_user_id)
        await state.set_state(ChatWithAdmin.waiting_for_admin_reply)
        await message.answer("✍️ Введіть вашу відповідь клієнту:")
    except ValueError:
        await message.answer("❌ Некоректний ID користувача.")


@dp.message(ChatWithAdmin.waiting_for_admin_reply)
async def send_admin_reply(message: Message, state: FSMContext):
    data = await state.get_data()
    target_user_id = data.get("reply_to_user")

    if not target_user_id:
        await message.answer("❌ Не знайдено ID користувача для відповіді.")
        await state.clear()
        return

    sent = False
    try:
        await bot.send_message(
            target_user_id, f"📬 Відповідь від адміністратора:\n\n{esc(message.text)}"
        )
        sent = True
    except Exception as e:
        await message.answer(f"❌ Не вдалося надіслати: {esc(e)}")
    finally:
        await state.clear()
    if sent:
        # Запропонувати додати цю відповідь у базу знань AI-консультанта
        _pending_faq_answers[message.from_user.id] = (message.text or "")[:1500]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📚 Додати в базу знань асистента", callback_data="faq:add")
        ]])
        await message.answer("✅ Повідомлення надіслано клієнту.", reply_markup=kb)


# ---------- Статус замовлення в одне натискання (кнопки під «Нове замовлення») ----------
QUICK_STATUSES = ["🧺 В роботі", "🚚 Доставляється", "✅ Виконано", "❌ Скасовано"]


def quick_status_kb(order_number, current=None):
    """Кнопки статусів під повідомленням адміну. Такі самі кнопки ставить API (mini) під замовлення з Mini App."""
    order_number = str(order_number or "")
    if not order_number:
        return None

    def btn(i):
        mark = "• " if QUICK_STATUSES[i] == current else ""
        return InlineKeyboardButton(text=mark + QUICK_STATUSES[i], callback_data=f"qs:{i}:{order_number}")

    return InlineKeyboardMarkup(inline_keyboard=[
        [btn(0), btn(1)], [btn(2), btn(3)],
        [InlineKeyboardButton(text="📷 Фото приймання", callback_data=f"ph:{order_number}")],
    ])


def set_order_status(order_number: str, new_status: str) -> bool:
    """Ставить статус замовленню в Лист1 (так само, як «Змінити статус» в адмінці). False — номер не знайдено."""
    values = sheet.get_all_values()
    if not values:
        return False
    headers = values[0]
    number_col = headers.index("Номер замовлення")
    status_col = headers.index("Статус") + 1
    notified_col = headers.index("Повідомлено") + 1
    for row_number, row in enumerate(values[1:], start=2):
        if len(row) > number_col and row[number_col].strip() == order_number:
            sheet.update_cell(row_number, status_col, new_status)
            # як і в save_new_status: якщо НЕ виконано — скидаємо «Повідомлено» (її використовує нагадування)
            if new_status != "✅ Виконано":
                sheet.update_cell(row_number, notified_col, "")
            return True
    return False


_notify_lock = asyncio.Lock()


async def notify_now():
    """Розсилка змін статусу клієнтам; замок не дає двом розсилкам іти одночасно (інакше — дублі)."""
    if _notify_lock.locked():
        return
    async with _notify_lock:
        await notify_completed_orders()


@dp.callback_query(F.data.startswith("qs"))
async def quick_status_pressed(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    try:
        kind, rest = callback.data.split(":", 1)
        if kind == "qsb":  # «Назад» після питання про скасування
            await callback.message.edit_reply_markup(reply_markup=quick_status_kb(rest))
            await callback.answer()
            return
        idx, order_number = rest.split(":", 1)
        new_status = QUICK_STATUSES[int(idx)]
    except (ValueError, IndexError):
        await callback.answer("Невірна кнопка", show_alert=True)
        return

    if new_status == "❌ Скасовано" and kind == "qs":
        await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Так, скасувати", callback_data=f"qsc:{idx}:{order_number}"),
            InlineKeyboardButton(text="↩️ Назад", callback_data=f"qsb:{order_number}"),
        ]]))
        await callback.answer("Точно скасувати замовлення? Клієнт отримає повідомлення.")
        return

    try:
        found = await asyncio.to_thread(set_order_status, order_number, new_status)
    except Exception:
        logging.error("Швидка зміна статусу не вдалася", exc_info=True)
        await callback.answer("❗ Не вдалося оновити таблицю", show_alert=True)
        return
    if not found:
        await callback.answer(f"Замовлення {order_number} не знайдено в Лист1", show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=quick_status_kb(order_number, new_status))
    except TelegramBadRequest:
        pass  # та сама розмітка — Telegram відповідає «message is not modified»
    await callback.answer(f"✅ {new_status}. Клієнт отримає повідомлення за хвилину.")
    asyncio.create_task(notify_now())


# ---------- Фото речей при прийманні (модернізація 2.4, 2026-12-07) ----------
# Адміністратор: кнопка «📷 Фото приймання» під замовленням або /photo <номер> → надсилає фото
# (по одному чи альбомом) → «Надіслати клієнту» або «Лише зберегти». Фото (file_id через пробіл)
# лягають у колонку «Фото приймання» Лист1, клієнт отримує їх альбомом.
# Клієнт: у кабінеті «Активні замовлення» → «Додати фото до замовлення» → фото йдуть адміну
# і в колонку «Фото клієнта». Фото, додане під час оформлення, як і раніше в колонці «Фото».
INTAKE_PHOTOS_COL = "Фото приймання"
CLIENT_PHOTOS_COL = "Фото клієнта"
PHOTO_SESSION_TTL = 30 * 60  # сек: стара незавершена сесія не чіпляє випадкові фото
PHOTO_LIMIT = 30


class PhotoUpload(StatesGroup):
    collecting = State()


_photo_sessions = {}  # user_id -> {"order", "photos": [file_id], "who": "admin"|"client", "started", "ack"}


def find_order_row(order_number):
    """(headers, номер рядка, рядок) замовлення в Лист1; рядок None — не знайдено."""
    values = sheet.get_all_values()
    if not values:
        return [], None, None
    headers = values[0]
    col = headers.index("Номер замовлення")
    for row_number, row in enumerate(values[1:], start=2):
        if len(row) > col and row[col].strip() == order_number:
            return headers, row_number, row
    return headers, None, None


def append_order_photos(order_number, column, file_ids):
    """Дописує file_id у колонку замовлення. Повертає (headers, рядок) або (headers, None)."""
    headers, row_number, row = find_order_row(order_number)
    if not row_number:
        return headers, None
    col = get_or_create_column(sheet, headers, column)
    existing = (row[col] if len(row) > col else "").split()
    sheet.update_cell(row_number, col + 1, " ".join(existing + list(file_ids)))
    link_col = get_or_create_column(sheet, headers, PHOTO_LINK_COL)
    if not (len(row) > link_col and row[link_col].strip()):
        sheet.update_cell(row_number, link_col + 1, photo_view_link(order_number))
    return headers, row


def order_telegram_id(row, headers):
    """Telegram ID клієнта замовлення: колонка P, інакше пошук у Clients за телефоном."""
    tg = row[15].strip() if len(row) > 15 else ""
    if tg:
        return tg
    phone_col = headers.index("Телефон") if "Телефон" in headers else 2
    phone = normalize_phone(row[phone_col]) if len(row) > phone_col else ""
    if not phone:
        return None
    for client in sheet_clients.get_all_records():
        if same_last10(client.get("phone", ""), phone):
            return str(client.get("telegram_id") or "").strip() or None
    return None


def same_last10(a, b):
    da, db = normalize_phone(a), normalize_phone(b)
    return bool(da) and bool(db) and da[-10:] == db[-10:]


# Посилання на перегляд фото в браузері (2026-12-07). Сторінку віддає API (mini): /photos/<номер>?s=<підпис>.
# Підпис — HMAC від TELEGRAM_TOKEN, так само рахує api.py (photo_signature), окремий секрет не потрібен.
PHOTO_VIEW_BASE = os.getenv("PHOTO_VIEW_BASE", "https://mini-mrip.onrender.com").rstrip("/")
PHOTO_LINK_COL = "Фото (перегляд)"
PHOTO_SOURCE_COLS = ("Фото", INTAKE_PHOTOS_COL, CLIENT_PHOTOS_COL)


def photo_view_link(order_number: str) -> str:
    sig = hmac.new(TELEGRAM_TOKEN.encode(), ("pralnya-photo:" + order_number).encode(), hashlib.sha256).hexdigest()[:24]
    return f"{PHOTO_VIEW_BASE}/photos/{quote(order_number, safe='')}?s={sig}"


def fill_photo_links() -> int:
    """Ставить посилання «Фото (перегляд)» усім замовленням, де є фото, а посилання ще немає."""
    values = sheet.get_all_values()
    if len(values) < 2:
        return 0
    headers = values[0]
    if not any(col in headers for col in PHOTO_SOURCE_COLS):
        return 0
    number_col = headers.index("Номер замовлення")
    source_idx = [headers.index(col) for col in PHOTO_SOURCE_COLS if col in headers]
    link_col = get_or_create_column(sheet, headers, PHOTO_LINK_COL)
    updates = []
    for row_number, row in enumerate(values[1:], start=2):
        number = row[number_col].strip() if len(row) > number_col else ""
        has_photo = any(len(row) > i and row[i].strip() for i in source_idx)
        has_link = len(row) > link_col and row[link_col].strip()
        if number and has_photo and not has_link:
            updates.append({
                "range": gspread.utils.rowcol_to_a1(row_number, link_col + 1),
                "values": [[photo_view_link(number)]],
            })
    if updates:
        sheet.batch_update(updates, value_input_option="RAW")
    return len(updates)


async def periodic_photo_links():
    """Раз на 10 хв дописує посилання (нові замовлення з фото з бота й старі рядки)."""
    await asyncio.sleep(60)
    while True:
        try:
            await asyncio.to_thread(fill_photo_links)
        except Exception:
            logging.error("Посилання на фото не оновлено", exc_info=True)
        await asyncio.sleep(600)


async def send_photo_album(chat_id, file_ids, caption):
    """Альбом по 10 фото; підпис — під першим фото."""
    for start in range(0, len(file_ids), 10):
        chunk = file_ids[start:start + 10]
        if len(chunk) == 1:
            await bot.send_photo(chat_id, chunk[0], caption=caption if start == 0 else None)
        else:
            media = [
                InputMediaPhoto(media=fid, caption=caption if (start == 0 and i == 0) else None)
                for i, fid in enumerate(chunk)
            ]
            await bot.send_media_group(chat_id, media)


def photo_session_kb(who):
    if who == "admin":
        rows = [
            [InlineKeyboardButton(text="✅ Надіслати клієнту", callback_data="phs:send")],
            [InlineKeyboardButton(text="💾 Лише зберегти", callback_data="phs:save"),
             InlineKeyboardButton(text="✖️ Скасувати", callback_data="phs:cancel")],
        ]
    else:
        rows = [[
            InlineKeyboardButton(text="Готово", callback_data="phs:send"),
            InlineKeyboardButton(text="Скасувати", callback_data="phs:cancel"),
        ]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def start_photo_session(user_id, chat_message: Message, state: FSMContext, order_number, who):
    _photo_sessions[user_id] = {"order": order_number, "photos": [], "who": who, "started": time.time(), "ack": None}
    await state.set_state(PhotoUpload.collecting)
    if who == "admin":
        text = (
            f"📷 Фото приймання для <b>{esc(order_number)}</b>\n\n"
            "Надішліть фото речей (можна кілька одразу, альбомом). Потім оберіть дію нижче."
        )
    else:
        text = (
            f"Надішліть, будь ласка, фото речей до замовлення <b>{esc(order_number)}</b>. "
            "Можна кілька одразу. Коли закінчите, натисніть «Готово»."
        )
    await chat_message.answer(text, reply_markup=photo_session_kb(who))


@dp.callback_query(F.data.startswith("ph:"))
async def intake_photo_button(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    await callback.answer()
    order_number = callback.data.split(":", 1)[1]
    if callback.message:
        await start_photo_session(callback.from_user.id, callback.message, state, order_number, "admin")


@dp.message(Command("photo"))
async def intake_photo_command(message: Message, state: FSMContext, command: CommandObject):
    if message.from_user.id not in ADMIN_IDS:
        return
    order_number = (command.args or "").strip()
    if not order_number:
        await message.answer("Вкажіть номер: <code>/photo PV-1733550000</code>")
        return
    try:
        _, row_number, _ = await asyncio.to_thread(find_order_row, order_number)
    except Exception:
        logging.error("Фото приймання: помилка пошуку замовлення", exc_info=True)
        await message.answer("❗ Не вдалося прочитати таблицю.")
        return
    if not row_number:
        await message.answer(f"❗ Замовлення {esc(order_number)} не знайдено в Лист1.")
        return
    await start_photo_session(message.from_user.id, message, state, order_number, "admin")


@dp.message(PhotoUpload.collecting, F.photo)
async def photo_session_add(message: Message, state: FSMContext):
    uid = message.from_user.id
    session = _photo_sessions.get(uid)
    if not session or time.time() - session["started"] > PHOTO_SESSION_TTL:
        _photo_sessions.pop(uid, None)
        await state.clear()
        return
    if len(session["photos"]) >= PHOTO_LIMIT:
        return
    session["photos"].append(message.photo[-1].file_id)
    # Альбом приходить кількома повідомленнями — відповідаємо один раз, коли всі фото дійшли
    if session["ack"]:
        session["ack"].cancel()
    session["ack"] = asyncio.create_task(_photo_session_ack(message, session))


async def _photo_session_ack(message: Message, session):
    try:
        await asyncio.sleep(1.5)
    except asyncio.CancelledError:
        return
    count = len(session["photos"])
    if session["who"] == "admin":
        text = f"Додано фото: <b>{count}</b>. Надішліть ще або оберіть дію."
    else:
        text = f"Додано фото: <b>{count}</b>. Можете надіслати ще або натиснути «Готово»."
    await message.answer(text, reply_markup=photo_session_kb(session["who"]))


@dp.callback_query(F.data.startswith("phs:"))
async def photo_session_finish(callback: CallbackQuery, state: FSMContext):
    action = callback.data.split(":", 1)[1]
    uid = callback.from_user.id
    session = _photo_sessions.get(uid)
    await callback.answer()
    if not session:
        await state.clear()
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if action == "cancel":
        _photo_sessions.pop(uid, None)
        await state.clear()
        await callback.message.answer("Додавання фото скасовано.")
        return
    if not session["photos"]:
        await callback.message.answer(
            "Ще немає жодного фото. Надішліть фото або натисніть «Скасувати».",
            reply_markup=photo_session_kb(session["who"]),
        )
        return
    _photo_sessions.pop(uid, None)
    await state.clear()
    order_number, photos = session["order"], session["photos"]

    if session["who"] == "admin":
        await _finish_admin_photos(callback, order_number, photos, send=(action == "send"))
    else:
        await _finish_client_photos(callback, order_number, photos)


async def _finish_admin_photos(callback: CallbackQuery, order_number, photos, send):
    try:
        headers, row = await asyncio.to_thread(append_order_photos, order_number, INTAKE_PHOTOS_COL, photos)
    except Exception:
        logging.error("Фото приймання: не вдалося зберегти", exc_info=True)
        await callback.message.answer("❗ Не вдалося зберегти фото в таблицю. Спробуйте ще раз.")
        return
    if row is None:
        await callback.message.answer(f"❗ Замовлення {esc(order_number)} не знайдено в Лист1.")
        return
    if not send:
        await callback.message.answer(f"💾 Збережено {len(photos)} фото до {esc(order_number)}. Клієнту не надсилали.")
        return
    try:
        telegram_id = await asyncio.to_thread(order_telegram_id, row, headers)
    except Exception:
        logging.error("Фото приймання: пошук клієнта", exc_info=True)
        telegram_id = None
    if not telegram_id:
        await callback.message.answer(
            f"💾 Фото збережено, але Telegram клієнта для {esc(order_number)} не знайдено, тож не надіслано."
        )
        return
    caption = (
        "<b>Фото Ваших речей при прийманні</b>\n\n"
        f"Замовлення <b>{esc(order_number)}</b>. Ми фіксуємо стан речей перед роботою. "
        "Якщо помітите щось важливе, напишіть нам у цей чат."
    )
    try:
        await send_photo_album(int(telegram_id), photos, caption)
    except Exception as e:
        logging.warning("Фото приймання не надіслано клієнту %s: %s", telegram_id, e)
        await callback.message.answer(f"💾 Фото збережено, але надіслати клієнту не вдалося: {esc(e)}")
        return
    await callback.message.answer(
        f"✅ {len(photos)} фото збережено й надіслано клієнту ({esc(order_number)}).\n"
        f'<a href="{photo_view_link(order_number)}">Переглянути всі фото замовлення</a>'
    )


async def _finish_client_photos(callback: CallbackQuery, order_number, photos):
    try:
        _, row = await asyncio.to_thread(append_order_photos, order_number, CLIENT_PHOTOS_COL, photos)
    except Exception:
        logging.error("Фото клієнта: не вдалося зберегти", exc_info=True)
        row = None
    user = callback.from_user
    admin_caption = (
        f"📎 <b>Клієнт додав фото до замовлення {esc(order_number)}</b>\n"
        f"{esc(user.full_name)}" + (f" (@{esc(user.username)})" if user.username else "")
        + f"\nTelegram ID: <code>{user.id}</code>"
        + ("" if row is not None else "\n⚠️ У таблицю не записано — збережіть фото вручну.")
    )
    for admin_id in ADMIN_IDS:
        try:
            await send_photo_album(admin_id, photos, admin_caption)
        except Exception:
            logging.error("Фото клієнта не надіслано адміну", exc_info=True)
    await callback.message.answer(
        f"Дякуємо! Фото ({len(photos)}) додано до замовлення <b>{esc(order_number)}</b>, адміністратор їх побачить.",
        reply_markup=main_menu,
    )


# Клієнт: «Додати фото до замовлення» з кабінету
@dp.callback_query(F.data == "cabphoto")
async def client_photo_pick(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not callback.message:
        return
    client = get_client_by_telegram_id(callback.from_user.id)
    if not client:
        await callback.message.answer(NO_PROFILE_TEXT, reply_markup=main_menu)
        return
    active = [
        _cell(row, 12, "") for row in reversed(_client_orders(callback.from_user.id, client))
        if _order_is_active(row) and _cell(row, 12, "")
    ][:5]
    if not active:
        await callback.message.answer("У Вас немає активних замовлень, до яких можна додати фото.")
        return
    if len(active) == 1:
        await start_photo_session(callback.from_user.id, callback.message, state, active[0], "client")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=number, callback_data=f"cph:{number}")] for number in active
    ])
    await callback.message.answer("До якого замовлення додати фото?", reply_markup=kb)


@dp.callback_query(F.data.startswith("cph:"))
async def client_photo_order_chosen(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    order_number = callback.data.split(":", 1)[1]
    client = get_client_by_telegram_id(callback.from_user.id)
    owned = client and any(
        _cell(row, 12, "") == order_number for row in _client_orders(callback.from_user.id, client)
    )
    if not owned or not callback.message:
        return
    await start_photo_session(callback.from_user.id, callback.message, state, order_number, "client")


# ---------- Навчання AI-консультанта: лист «AI_FAQ» ----------
# Адміністратор додає перевірені відповіді (кнопкою після /reply_ або командою /faq).
# API читає лист раз на 10 хв і дає ці відповіді асистенту. Вимкнути рядок — «ні» в колонці «Активно».
AI_FAQ_SHEET = "AI_FAQ"
AI_FAQ_HEADERS = ["Дата", "Питання", "Відповідь", "Додав", "Активно"]
_pending_faq_answers = {}  # admin_id -> текст останньої відповіді клієнту


def get_ai_faq_sheet():
    try:
        return spreadsheet.worksheet(AI_FAQ_SHEET)
    except WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=AI_FAQ_SHEET, rows=200, cols=len(AI_FAQ_HEADERS))
        ws.append_row(AI_FAQ_HEADERS, value_input_option="RAW")
        return ws


def save_ai_faq(question: str, answer: str, author: str):
    get_ai_faq_sheet().append_row(
        [datetime.now().strftime("%Y-%m-%d %H:%M"), question.strip()[:500], answer.strip()[:1500], author, "так"],
        value_input_option="RAW",
    )


@dp.callback_query(F.data == "faq:add")
async def faq_from_reply(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    answer = _pending_faq_answers.get(callback.from_user.id)
    if not answer:
        await callback.answer("Відповідь не знайдено, скористайтеся /faq", show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await state.set_state(TeachAI.question)
    await state.update_data(faq_answer=answer)
    await callback.message.answer(
        "📚 Напишіть питання так, як його спитав би будь-який клієнт (одним рядком).\n"
        "Наприклад: «Чи можна попрати речі з шерстю тварин?»\n\nСкасувати: /cancel"
    )


@dp.message(Command("faq"))
async def faq_command(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(TeachAI.question)
    await state.update_data(faq_answer=None)
    await message.answer(
        "📚 Нова відповідь для AI-консультанта.\n"
        "1/2. Напишіть питання клієнта одним рядком.\n\nСкасувати: /cancel"
    )


@dp.message(Command("cancel"), TeachAI.question)
@dp.message(Command("cancel"), TeachAI.answer)
async def faq_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Скасовано.")


@dp.message(TeachAI.question)
async def faq_got_question(message: Message, state: FSMContext):
    question = (message.text or "").strip()
    if len(question) < 5:
        await message.answer("Напишіть питання текстом, будь ласка.")
        return
    data = await state.get_data()
    await state.update_data(faq_question=question)
    await state.set_state(TeachAI.answer)
    if data.get("faq_answer"):
        await message.answer(
            "2/2. Відповідь для бази (асистент казатиме це всім клієнтам):\n\n"
            f"<i>{esc(data['faq_answer'])}</i>\n\n"
            "Надішліть «+», щоб залишити так, або напишіть загальну відповідь без особистих деталей "
            "(імен, номерів замовлень, дат)."
        )
    else:
        await message.answer("2/2. Напишіть відповідь, яку асистент даватиме всім клієнтам.")


@dp.message(TeachAI.answer)
async def faq_got_answer(message: Message, state: FSMContext):
    data = await state.get_data()
    text = (message.text or "").strip()
    answer = data.get("faq_answer") if text == "+" and data.get("faq_answer") else text
    if not answer or len(answer) < 3:
        await message.answer("Напишіть відповідь текстом, будь ласка.")
        return
    try:
        await asyncio.to_thread(save_ai_faq, data.get("faq_question", ""), answer, message.from_user.full_name)
    except Exception as e:
        logging.error("AI_FAQ не збережено", exc_info=True)
        await message.answer(f"❌ Не вдалося зберегти в таблицю: {esc(e)}")
        await state.clear()
        return
    _pending_faq_answers.pop(message.from_user.id, None)
    await state.clear()
    await message.answer(
        "✅ Додано в лист «AI_FAQ». Асистент почне так відповідати протягом 10 хвилин.\n"
        "Виправити чи вимкнути — прямо в таблиці (колонка «Активно»: так / ні)."
    )


# ---------- Резервна копія таблиці і сповіщення про збої ----------
BACKUP_HOUR = int(os.getenv("BACKUP_HOUR", "3"))  # о 03:00 за Києвом (TZ сервісу — Europe/Kyiv)


def export_spreadsheet_xlsx() -> bytes:
    """Уся таблиця «Pralnya» (всі листи) одним файлом Excel через Google Drive."""
    from gspread.utils import ExportFormat
    return spreadsheet.export(ExportFormat.EXCEL)


async def send_backup(chat_id: int, silent: bool = True) -> bool:
    try:
        data = await asyncio.to_thread(export_spreadsheet_xlsx)
        name = f"Pralnya_{datetime.now().strftime('%Y-%m-%d_%H%M')}.xlsx"
        await bot.send_document(
            chat_id,
            BufferedInputFile(data, filename=name),
            caption="🗄 Резервна копія таблиці «Pralnya». Відновити: Google Таблиці → Файл → Імпорт.",
            disable_notification=silent,
        )
        return True
    except Exception as e:
        logging.error(f"Резервна копія не вдалася: {e}", exc_info=True)
        try:
            await bot.send_message(chat_id, f"⚠️ Нічна копія таблиці не вдалася: {esc(e)}")
        except Exception:
            pass
        return False


@dp.message(Command("backup"))
async def backup_command(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer("⏳ Готую копію таблиці…")
    await send_backup(message.chat.id, silent=False)


# ---------- Ранкове зведення і контроль терміну (digest.py) ----------
DIGEST_TIME = os.getenv("DIGEST_TIME", "07:45")
EVENING_CHECK_TIME = os.getenv("EVENING_CHECK_TIME", "17:00")
SEASONAL_TIME = os.getenv("SEASONAL_TIME", "10:00")


def build_morning_digest() -> str:
    from digest import morning_digest
    return morning_digest(sheet.get_all_values(), atelier_sheet.get_all_values()[1:],
                          b2b_sheet.get_all_values()[1:], datetime.now().date())


def build_evening_check() -> str:
    from digest import evening_check
    return evening_check(sheet.get_all_values(), datetime.now().date())


@dp.message(Command("plan"))
async def plan_command(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    try:
        await message.answer(await asyncio.to_thread(build_morning_digest))
    except Exception as e:
        logging.error("Зведення /plan не вдалося", exc_info=True)
        await message.answer(f"❗ Не вдалося зібрати зведення: {esc(e)}")


@dp.message(F.text == "Написати адміністратору")
async def send_admin_link(message: Message):
    await message.answer(
        "Напишіть адміністратору напряму: [Перейти в Telegram](https://t.me/Mykich)",
        parse_mode="Markdown",
        disable_web_page_preview=True,
    )


@dp.message(F.text == "Назад до меню")
async def back_to_main_menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Ви повернулись до головного меню.", reply_markup=main_menu)


# ---------------- ОСОБИСТИЙ КАБІНЕТ: розділи --------------------
# 2026-12-07 (модернізація 2.3): кабінет — одне повідомлення з інлайн-кнопками
# «Активні замовлення», «Історія», «Мій абонемент». Кнопки змінюють це саме повідомлення.
# Старі кнопки клавіатури (Мої замовлення, Активне замовлення, Мій абонемент) працюють, як і раніше.
NO_PROFILE_TEXT = "Спочатку скористайтесь функцією «Здати речі», щоб зареєструватись."

CABINET_SECTIONS = [
    ("active", "Активні замовлення"),
    ("history", "Історія замовлень"),
    ("abon", "Мій абонемент"),
]


def _cell(row, i, default="—"):
    return row[i] if len(row) > i and str(row[i]).strip() != "" else default


def _client_orders(telegram_id, client):
    phone = normalize_phone(client.get("phone", ""))
    return [
        row for row in sheet.get_all_values()[1:]
        if len(row) > 2 and order_belongs_to(row, telegram_id, phone)
    ]


def _order_is_active(row):
    status = _cell(row, 8, "")
    return "Скасовано" not in status and "Виконано" not in status


def _recognized(row):
    return _cell(row, 14, "Буде уточнено адміністратором")


def cabinet_kb(current="home", extra_rows=None):
    rows = list(extra_rows or [])
    nav = [InlineKeyboardButton(text=title, callback_data=f"cab:{key}") for key, title in CABINET_SECTIONS if key != current]
    rows += [nav[i:i + 2] for i in range(0, len(nav), 2)]
    if current != "home":
        rows.append([InlineKeyboardButton(text="До кабінету", callback_data="cab:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cabinet_text(telegram_id, client):
    name = client.get("name") or "Клієнт"
    apartment = client.get("apartment", "—")
    phone = normalize_phone(client.get("phone", ""))

    user_orders = _client_orders(telegram_id, client)
    active_orders = [row for row in user_orders if _order_is_active(row)]
    total_sum = sum(parse_amount(_cell(row, 10, "0")) for row in user_orders if "Скасовано" not in _cell(row, 8, ""))

    club_discount = get_club_discount_percent(total_sum)
    abon_line = abon_status_line(get_abonement(telegram_id, client))
    club_text = (
        f"{club_discount}%"
        if club_discount
        else f"ще немає (від {CLUB_LEVELS[0][0]} грн замовлень)"
    )
    return (
        "<b>Особистий кабінет</b>\n\n"
        f"Ім’я: <b>{esc(name)}</b>\n"
        f"Квартира: <b>{esc(apartment)}</b>\n"
        f"Телефон: <b>{phone or '—'}</b>\n"
        f"Знижка Pralnya Club: <b>{club_text}</b>\n"
        + (f"{abon_line}\n" if abon_line else "")
        + "\n"
        f"Активних замовлень: <b>{len(active_orders)}</b>\n"
        f"Усього замовлень: <b>{len(user_orders)}</b>\n"
        f"Загальна сума: <b>{int(total_sum)} грн</b>\n\n"
        "Оберіть розділ нижче."
    )


def active_orders_text(telegram_id, client):
    active_orders = [row for row in _client_orders(telegram_id, client) if len(row) > 10 and _order_is_active(row)]
    if not active_orders:
        return "<b>Активні замовлення</b>\n\nУ Вас немає активних замовлень."
    response = "<b>Ваші активні замовлення</b>\n\n"
    for active in list(reversed(active_orders))[:5]:
        response += (
            f"Номер: <b>{_cell(active, 12)}</b> · {_cell(active, 0)}\n"
            f"Квартира: <b>{esc(_cell(active, 3))}</b>\n\n"
            f"Речі:\n{esc(_cell(active, 4))}\n\n"
            f"Розпізнано:\n{_recognized(active)}\n\n"
            f"Час: <b>{esc(_cell(active, 5))}</b>\n"
            f"Статус: <b>{client_status(_cell(active, 8, 'Очікує'))}</b>\n"
            f"Сума: <b>{_cell(active, 10, '0')} грн</b>\n\n"
            "──────────────\n\n"
        )
    return response


def orders_history_text(telegram_id, client):
    user_orders = _client_orders(telegram_id, client)
    if not user_orders:
        return "<b>Історія замовлень</b>\n\nУ Вас ще немає замовлень."
    name = client.get("name") or "Клієнт"
    response = f"<b>Історія замовлень для {esc(name)}</b>\n\n"
    for i, order in enumerate(list(reversed(user_orders))[:5], start=1):
        response += (
            f"{i}. <b>{_cell(order, 12)}</b> · {_cell(order, 0)}\n"
            f"Речі: {esc(_cell(order, 4))}\n"
            f"Розпізнано: {_recognized(order)}\n"
            f"Статус: {client_status(_cell(order, 8, ''))}\n\n"
        )
    return response


def abonement_view(telegram_id, client):
    """Текст абонемента й кнопки «Оформити …» (без тієї, що вже діє)."""
    abon = get_abonement(telegram_id, client)
    cfg = abonement.private_config(PRICE_DATA)
    status_block = abon_status_line(abon)
    text = (
        "<b>Абонемент Private</b>\n\n"
        + (status_block + "\n\n" if status_block else "")
        + "Щомісячний платіж зараховується на Ваш баланс, і з нього оплачуються замовлення. "
        "Додатково Ви отримуєте:\n\n"
        + abonement.describe_tiers(PRICE_DATA)
        + "\n\nНевикористаний залишок переходить на наступний місяць. Якщо Ви вирішите відмовитися, "
        "ми повернемо залишок повністю. Знижки не сумуються: діє більша з двох — абонемента або Pralnya Club."
    )
    buttons = [
        [InlineKeyboardButton(text=f"Оформити {abonement.tier_label(t['amount'])}", callback_data=f"abonreq:{t['amount']}")]
        for t in cfg["tiers"]
        if not (abon["active"] and int(t["amount"]) == abon["amount"])
    ]
    return text, buttons


def cabinet_view(key, telegram_id):
    """(текст, клавіатура) розділу кабінету; None — клієнта ще немає в базі."""
    client = get_client_by_telegram_id(telegram_id)
    if key == "abon":
        text, buttons = abonement_view(telegram_id, client or {})
        return text, cabinet_kb("abon", buttons) if client else InlineKeyboardMarkup(inline_keyboard=buttons)
    if not client:
        return None
    if key == "active":
        text = active_orders_text(telegram_id, client)
        extra = [] if "немає активних" in text else [
            [InlineKeyboardButton(text="Додати фото до замовлення", callback_data="cabphoto")]
        ]
        return text, cabinet_kb("active", extra)
    if key == "history":
        return orders_history_text(telegram_id, client), cabinet_kb("history")
    return cabinet_text(telegram_id, client), cabinet_kb("home")


async def send_cabinet_view(message: Message, key: str):
    try:
        view = cabinet_view(key, message.from_user.id)
    except Exception:
        logging.error("Кабінет: помилка розділу %s", key, exc_info=True)
        await message.answer("Не вдалося завантажити дані. Спробуйте, будь ласка, ще раз за хвилину.")
        return
    if view is None:
        await message.answer(NO_PROFILE_TEXT, reply_markup=main_menu)
        return
    await message.answer(view[0], reply_markup=view[1])


@dp.callback_query(F.data.startswith("cab:"))
async def cabinet_section_pressed(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":", 1)[1]
    await callback.answer()
    if not callback.message or key not in {"home", "active", "history", "abon"}:
        return
    await state.clear()
    try:
        view = cabinet_view(key, callback.from_user.id)
    except Exception:
        logging.error("Кабінет: помилка розділу %s", key, exc_info=True)
        await callback.message.answer("Не вдалося завантажити дані. Спробуйте, будь ласка, ще раз за хвилину.")
        return
    if view is None:
        await callback.message.answer(NO_PROFILE_TEXT, reply_markup=main_menu)
        return
    try:
        await callback.message.edit_text(view[0], reply_markup=view[1])
    except Exception as e:
        if "not modified" not in str(e):
            logging.warning("Кабінет: не вдалося змінити повідомлення: %s", e)
            await callback.message.answer(view[0], reply_markup=view[1])


@dp.message(F.text == "Активне замовлення", any_state)
async def active_order_from_account(message: Message, state: FSMContext):
    await state.clear()
    await send_cabinet_view(message, "active")


@dp.message(F.text == "Мої замовлення", any_state)
async def user_orders(message: Message, state: FSMContext):
    await state.clear()
    await send_cabinet_view(message, "history")


def get_or_create_column(worksheet, headers, column_name):
    """
    Повертає 0-based індекс колонки за назвою. Якщо такої колонки в таблиці
    ще нема — сама дописує заголовок і повертає індекс нового стовпця,
    замість того щоб впасти з ValueError і мовчки нічого не робити.
    """
    if column_name in headers:
        return headers.index(column_name)
    new_index = len(headers)
    worksheet.update_cell(1, new_index + 1, column_name)
    headers.append(column_name)
    return new_index


async def notify_completed_orders():
    try:
        orders = sheet.get_all_values()

        if not orders or len(orders) < 2:
            return

        headers = orders[0]
        rows = orders[1:]

        headers_before_creation = list(headers)

        phone_index = get_or_create_column(sheet, headers, "Телефон")
        status_index = get_or_create_column(sheet, headers, "Статус")
        last_notified_status_index = get_or_create_column(sheet, headers, "Останній повідомлений статус")
        order_number_index = get_or_create_column(sheet, headers, "Номер замовлення")
        date_index = get_or_create_column(sheet, headers, "Дата")
        amount_index = get_or_create_column(sheet, headers, "Сума")
        name_index = get_or_create_column(sheet, headers, "Ім'я")

        if "Останній повідомлений статус" not in headers_before_creation:
            # Колонку щойно створили — заповнюємо її поточними статусами заднім числом,
            # щоб не розіслати клієнтам "нове" повідомлення по всіх старих замовленнях одразу.
            # Стежити за реальними змінами статусу почнемо з наступного циклу (через 5 хв).
            for idx, row in enumerate(rows, start=2):
                if len(row) > status_index and row[status_index].strip():
                    sheet.update_cell(idx, last_notified_status_index + 1, row[status_index].strip())
            return

        client_sheet = client_gsheets.open("Pralnya").worksheet("Clients")
        clients = client_sheet.get_all_records()

        for i, row in enumerate(rows, start=2):
            if len(row) <= status_index:
                continue

            status = row[status_index].strip()

            if not status:
                continue

            last_notified_status = ""
            if len(row) > last_notified_status_index:
                last_notified_status = row[last_notified_status_index].strip()

            # Якщо цей статус вже відправляли — пропускаємо
            if status == last_notified_status:
                continue

            phone = normalize_phone(row[phone_index]) if len(row) > phone_index else ""
            # Номер і дата потрібні в тексті повідомлення клієнту
            # (у коміті «новий 2,1» ці два рядки випали — повідомлення падало з NameError)
            order_number = (
                row[order_number_index] if len(row) > order_number_index else "—"
            )
            date = row[date_index] if len(row) > date_index else "—"

            # Telegram ID непосредственно из колонки P
            tg_cell = row[15].strip() if len(row) > 15 else ""
            telegram_id = tg_cell or None

            # Если ID отсутствует — ищем клиента по телефону
            if not telegram_id and phone:
                for client in clients:
                    client_phone = normalize_phone(client.get("phone", ""))

                    if client_phone and client_phone[-10:] == phone[-10:]:
                        telegram_id = client.get("telegram_id")
                        break

            if not telegram_id:
                print(
                    f"Не знайдено Telegram ID для рядка {i} "
                    f"({phone or 'без телефону'})"
                )
                continue

            message_text = STATUS_MESSAGES.get(
                status, f"Статус Вашого замовлення оновлено: {client_status(status)}"
            )

            # Абонемент Private: при «Виконано» сума списується з балансу (один раз на замовлення)
            if status == "✅ Виконано":
                try:
                    abon_line, abon_admin = settle_order_from_balance(
                        telegram_id,
                        order_number,
                        parse_amount(row[amount_index] if len(row) > amount_index else ""),
                        row[name_index] if len(row) > name_index else "",
                        phone,
                    )
                    message_text += abon_line
                    for admin_id in ADMIN_IDS if abon_admin else []:
                        await bot.send_message(admin_id, abon_admin)
                except Exception:
                    logging.error(f"Не вдалося списати з балансу за {order_number}", exc_info=True)

            try:
                await bot.send_message(
                    chat_id=int(telegram_id),
                    text=(
                        f"<b>Оновлення замовлення</b>\n\n"
                        f"Номер: <b>{order_number}</b>\n"
                        f"Дата: {date}\n\n"
                        f"{message_text}"
                    ),
                )

                # Записуємо, що цей статус уже відправлено
                sheet.update_cell(i, last_notified_status_index + 1, status)

                print(f"🔔 Клієнту {phone} надіслано статус: {status}")

                # Після "Виконано" — окремим повідомленням просимо оцінити замовлення
                if status == "✅ Виконано":
                    rating_keyboard = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="⭐" * n, callback_data=f"rate_{order_number}_{n}"
                                )
                                for n in range(1, 6)
                            ]
                        ]
                    )
                    try:
                        await bot.send_message(
                            chat_id=int(telegram_id),
                            text=(
                                "Дякуємо, що обрали Pralnya Vdoma!\n\n"
                                "Як Вам якість обслуговування? Оберіть оцінку нижче:"
                            ),
                            reply_markup=rating_keyboard,
                        )
                    except Exception as e:
                        print(f"❌ Не вдалося надіслати запит на оцінку для {phone}: {e}")
                        logging.error("Помилка запиту оцінки", exc_info=True)
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                # Клієнт видалив акаунт / заблокував бота / чат не існує —
                # повторювати марно, фіксуємо статус, щоб не слати щоцикл
                logging.warning(f"Статус не доставлено {phone}: {e}")
                try:
                    sheet.update_cell(i, last_notified_status_index + 1, status)
                except Exception:
                    logging.error("Не вдалося зафіксувати статус", exc_info=True)

            except Exception as e:
                print(f"❌ Помилка відправки статусу для {phone}: {e}")
                logging.error("Помилка відправки статусу клієнту", exc_info=True)

    except Exception as e:
        print(f"❌ Помилка при перевірці статусів: {e}")
        logging.error("Помилка при перевірці статусів", exc_info=True)


@dp.callback_query(F.data.startswith("rate_"))
async def handle_order_rating(callback: CallbackQuery):
    try:
        _, order_number, rating_str = callback.data.split("_", 2)
        rating = int(rating_str)

        records = sheet.get_all_values()
        headers = records[0]
        rating_index = get_or_create_column(sheet, headers, "Рейтинг")
        order_number_index = headers.index("Номер замовлення")

        found_row = None
        for idx, row in enumerate(records[1:], start=2):
            if len(row) > order_number_index and row[order_number_index] == order_number:
                found_row = idx
                break

        if found_row:
            sheet.update_cell(found_row, rating_index + 1, rating)
            await callback.message.edit_text(
                f"{'⭐' * rating}\n\nДякуємо за Вашу оцінку."
            )
        else:
            await callback.message.edit_text(
                "Не вдалося знайти це замовлення — можливо, воно вже застаріло."
            )

        await callback.answer()

    except Exception as e:
        print(f"❌ Помилка збереження рейтингу: {e}")
        logging.error("Помилка збереження рейтингу", exc_info=True)
        await callback.answer("Сталася помилка, спробуйте пізніше.", show_alert=True)


# ======================================================================
# Абонемент Private: клієнт («Мій абонемент») і адміністратор («💳 Абонементи»)
# Рішення 2026-12-03, docs/PRICING.md розділ 7. Оплата поки вручну (термінал, готівка,
# переказ, посилання LiqPay) — адміністратор фіксує її в боті, бот веде журнал «💳 Баланс».
# ======================================================================

ABON_CLIENT_BUTTON = "Мій абонемент"
ABON_ADMIN_BUTTON = "💳 Абонементи"
ABON_TOPUP = "➕ Поповнити (інша сума)"
ABON_REFUND = "↩️ Повернути залишок"
ABON_CLOSE = "⛔ Закрити абонемент"
ABON_METHODS = ["Термінал", "Готівка", "Переказ на рахунок", "LiqPay (посилання)"]
ABON_CONFIRM = "✅ Підтвердити"
ABON_CANCEL = "✖️ Скасувати"
ADMIN_BACK = "🔙 Назад до адмін-меню"


class AbonAdmin(StatesGroup):
    client = State()
    action = State()
    amount = State()
    method = State()
    confirm = State()


def abon_pay_button(amount):
    return f"💳 Оплата {abonement.tier_label(amount)}"


def abon_status_line(abon):
    """Рядок стану абонемента для клієнта (HTML)."""
    if not abon["tier"]:
        return ""
    if abon["paused"]:
        state_text = "активний, наступний платіж на паузі (на балансі достатньо коштів)"
    elif abon["active"]:
        state_text = f"активний, сплачено до {abonement.fmt_date(abon['expires'])}"
    else:
        state_text = "термін оплати минув, знижка абонемента не діє"
    return (
        f"Абонемент: <b>{abon['label']}</b>, {state_text}\n"
        f"Баланс: <b>{abonement.money(abon['balance'])} грн</b>"
    )


def kb(rows):
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in rows], resize_keyboard=True
    )


def find_client_for_admin(query):
    """Клієнт за Telegram ID або телефоном (останні 10 цифр). Повертає dict рядка Clients або None."""
    query = (query or "").strip()
    digits = normalize_phone(query)
    best = None
    for row in sheet_clients.get_all_records():
        tg = str(row.get("telegram_id", "")).strip()
        phone = normalize_phone(row.get("phone", ""))
        if (query and tg == query) or (len(digits) >= 10 and phone and phone[-10:] == digits[-10:]):
            if phone:
                return row
            best = best or row
    return best


def admin_client_card(client, abon):
    return (
        f"👤 <b>{esc(client.get('name', ''))}</b>, тел. {esc(client.get('phone', '—'))}, "
        f"кв. {esc(client.get('apartment', '—'))}\n"
        f"Telegram ID: <code>{client.get('telegram_id')}</code>\n\n"
        + (abon_status_line(abon) if abon["tier"] else f"Абонемента немає. Баланс: {abonement.money(abon['balance'])} грн")
    )


def active_abonements_text():
    values = get_balance_values()
    lines = []
    for row in sheet_clients.get_all_records():
        abon = get_abonement(row.get("telegram_id"), row, values)
        if abon["tier"]:
            mark = "⏸" if abon["paused"] else ("✅" if abon["active"] else "⚠️")
            lines.append(
                f"{mark} {esc(row.get('name', ''))} — {abon['label']}, до {abonement.fmt_date(abon['expires'])}, "
                f"баланс {abonement.money(abon['balance'])} грн"
            )
    if not lines:
        return "Абонементів поки немає."
    return "<b>Абонементи</b> (✅ активний, ⏸ платіж на паузі, ⚠️ минув термін):\n" + "\n".join(lines[:40])


@dp.message(F.text == ABON_CLIENT_BUTTON, any_state)
async def client_abonement(message: Message, state: FSMContext):
    await state.clear()
    await send_cabinet_view(message, "abon")


@dp.callback_query(F.data.startswith("abonreq:"))
async def client_abonement_request(callback: CallbackQuery):
    amount = int(callback.data.split(":", 1)[1] or 0)
    if not abonement.tier_by_amount(amount, PRICE_DATA):
        await callback.answer()
        return
    user = callback.from_user
    client = get_client_by_telegram_id(user.id) or {}
    admin_text = (
        f"💳 <b>Запит на абонемент {abonement.tier_label(amount)}</b>\n\n"
        f"Клієнт: {esc(client.get('name') or user.full_name)}"
        + (f" (@{esc(user.username)})" if user.username else "")
        + f"\nТелефон: {esc(client.get('phone', '—'))}\nКвартира: {esc(client.get('apartment', '—'))}\n"
        f"Telegram ID: <code>{user.id}</code>\n\n"
        "Погодьте спосіб оплати й закріплене вікно, після оплати внесіть її: «💳 Абонементи»."
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, admin_text)
        except Exception:
            logging.error("Запит на абонемент не надіслано адміну", exc_info=True)
    await callback.answer()
    await callback.message.answer(
        f"Дякуємо! Ми отримали Ваш запит на абонемент {abonement.tier_label(amount)}. "
        "Адміністратор зв’яжеться з Вами, щоб погодити зручний спосіб оплати та закріплене вікно забору.",
        reply_markup=account_kb,
    )


@dp.message(F.text == ABON_ADMIN_BUTTON)
async def admin_abonements(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    try:
        overview = await asyncio.to_thread(active_abonements_text)
    except Exception:
        logging.error("Список абонементів не прочитано", exc_info=True)
        overview = "Не вдалося прочитати список абонементів."
    await message.answer(overview)
    await message.answer(
        "Введіть телефон або Telegram ID клієнта, щоб внести оплату, поповнення чи повернення:",
        reply_markup=kb([[ADMIN_BACK]]),
    )
    await state.set_state(AbonAdmin.client)


async def abon_back(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🔧 Повернення до адмін-меню:", reply_markup=admin_kb)


@dp.message(AbonAdmin.client)
async def admin_abon_client(message: Message, state: FSMContext):
    if message.text == ADMIN_BACK:
        return await abon_back(message, state)
    client = await asyncio.to_thread(find_client_for_admin, message.text)
    if not client or not str(client.get("telegram_id", "")).strip():
        await message.answer(
            "❗ Клієнта не знайдено в Clients. Клієнт має хоча б раз оформити замовлення або заповнити профіль у боті. "
            "Спробуйте інший номер:"
        )
        return
    abon = await asyncio.to_thread(get_abonement, client.get("telegram_id"), client)
    await state.update_data(client=client)
    cfg = abonement.private_config(PRICE_DATA)
    rows = [[abon_pay_button(t["amount"]) for t in cfg["tiers"]], [ABON_TOPUP]]
    if abon["balance"] > 0:
        rows.append([ABON_REFUND])
    if abon["tier"]:
        rows.append([ABON_CLOSE])
    rows.append([ADMIN_BACK])
    await message.answer(admin_client_card(client, abon) + "\n\nОберіть дію:", reply_markup=kb(rows))
    await state.set_state(AbonAdmin.action)


@dp.message(AbonAdmin.action)
async def admin_abon_action(message: Message, state: FSMContext):
    if message.text == ADMIN_BACK:
        return await abon_back(message, state)
    data = await state.get_data()
    client = data["client"]
    for t in abonement.private_config(PRICE_DATA)["tiers"]:
        if message.text == abon_pay_button(t["amount"]):
            await state.update_data(op=abonement.OP_PAYMENT, amount=int(t["amount"]), tier=int(t["amount"]))
            await message.answer("Як клієнт оплатив?", reply_markup=kb([ABON_METHODS[:2], ABON_METHODS[2:], [ADMIN_BACK]]))
            return await state.set_state(AbonAdmin.method)
    if message.text == ABON_TOPUP:
        await state.update_data(op=abonement.OP_TOPUP)
        await message.answer("Введіть суму поповнення, грн:", reply_markup=kb([[ADMIN_BACK]]))
        return await state.set_state(AbonAdmin.amount)
    if message.text == ABON_REFUND:
        abon = await asyncio.to_thread(get_abonement, client["telegram_id"], client)
        await state.update_data(op=abonement.OP_REFUND, amount=abon["balance"])
        await message.answer(
            f"Повертаємо клієнту залишок {abonement.money(abon['balance'])} грн, абонемент буде закрито. Як повертаєте?",
            reply_markup=kb([ABON_METHODS[:2], ABON_METHODS[2:], [ADMIN_BACK]]),
        )
        return await state.set_state(AbonAdmin.method)
    if message.text == ABON_CLOSE:
        await state.update_data(op="close", amount=0, method="")
        await message.answer(
            "Закрити абонемент без повернення? Знижка абонемента перестане діяти, "
            "залишок балансу (якщо є) і далі списуватиметься за замовлення.",
            reply_markup=kb([[ABON_CONFIRM, ABON_CANCEL]]),
        )
        return await state.set_state(AbonAdmin.confirm)
    await message.answer("Оберіть дію кнопкою нижче.")


@dp.message(AbonAdmin.amount)
async def admin_abon_amount(message: Message, state: FSMContext):
    if message.text == ADMIN_BACK:
        return await abon_back(message, state)
    amount = abonement.parse_amount(message.text)
    if amount <= 0 or amount > 100000:
        await message.answer("❗ Введіть суму числом, наприклад 1500:")
        return
    await state.update_data(amount=amount)
    await message.answer("Як клієнт оплатив?", reply_markup=kb([ABON_METHODS[:2], ABON_METHODS[2:], [ADMIN_BACK]]))
    await state.set_state(AbonAdmin.method)


@dp.message(AbonAdmin.method)
async def admin_abon_method(message: Message, state: FSMContext):
    if message.text == ADMIN_BACK:
        return await abon_back(message, state)
    if message.text not in ABON_METHODS:
        await message.answer("Оберіть спосіб кнопкою нижче.")
        return
    await state.update_data(method=message.text)
    data = await state.get_data()
    client = data["client"]
    sign = "−" if data["op"] == abonement.OP_REFUND else "+"
    await message.answer(
        f"Перевірте:\n\n{esc(client.get('name', ''))}, тел. {esc(client.get('phone', ''))}\n"
        f"{data['op']}: <b>{sign}{abonement.money(data['amount'])} грн</b> ({message.text})",
        reply_markup=kb([[ABON_CONFIRM, ABON_CANCEL]]),
    )
    await state.set_state(AbonAdmin.confirm)


def save_abonement_operation(data, admin_name):
    """Пише операцію в журнал і Clients. Повертає (текст клієнту, текст адміну)."""
    client = data["client"]
    tg = str(client["telegram_id"]).strip()
    op, amount, method = data["op"], data.get("amount", 0), data.get("method", "")
    today = datetime.now().date()
    abon = get_abonement(tg, client)
    ws = get_balance_ws(create=True)

    if op != "close":
        signed = -amount if op == abonement.OP_REFUND else amount
        ws.append_row(
            abonement.balance_row(tg, client.get("name"), client.get("phone"), op, signed, "", method, admin_name),
            value_input_option="USER_ENTERED",
        )
    new_balance = abon["balance"] + (-amount if op == abonement.OP_REFUND else (amount if op != "close" else 0))

    if op == abonement.OP_PAYMENT:
        tier = data["tier"]
        paid_until = abonement.next_paid_until(abon["expires"] if abon["amount"] else None, today)
        set_client_abonement(tg, tier, abonement.fmt_date(paid_until))
        t = abonement.tier_by_amount(tier, PRICE_DATA)
        client_text = (
            f"Дякуємо! Оплату абонемента <b>{abonement.tier_label(tier)}</b> отримано.\n\n"
            f"На балансі: <b>{abonement.money(new_balance)} грн</b>\n"
            f"Знижка {t['discount']}% діє до <b>{abonement.fmt_date(paid_until)}</b>.\n\n"
            "Закріплене вікно забору погодимо з Вами окремо."
        )
        admin_text = f"✅ Оплату внесено. Сплачено до {abonement.fmt_date(paid_until)}, баланс {abonement.money(new_balance)} грн."
    elif op == abonement.OP_TOPUP:
        client_text = f"Ваш баланс поповнено на <b>{abonement.money(amount)} грн</b>. На балансі: <b>{abonement.money(new_balance)} грн</b>."
        admin_text = f"✅ Поповнення внесено. Баланс {abonement.money(new_balance)} грн."
    elif op == abonement.OP_REFUND:
        set_client_abonement(tg, "", "")
        client_text = (
            f"Повернення залишку <b>{abonement.money(amount)} грн</b> оформлено. Абонемент закрито.\n"
            "Дякуємо, що були з нами. Pralnya Club і надалі діє для Ваших замовлень."
        )
        admin_text = f"✅ Повернення {abonement.money(amount)} грн записано, абонемент закрито."
    else:  # close
        set_client_abonement(tg, "", "")
        client_text = "Ваш абонемент Private закрито." + (
            f" Залишок {abonement.money(new_balance)} грн буде зараховано в оплату наступних замовлень."
            if new_balance > 0 else ""
        )
        admin_text = "✅ Абонемент закрито."
    return tg, client_text, admin_text


@dp.message(AbonAdmin.confirm)
async def admin_abon_confirm(message: Message, state: FSMContext):
    if message.text in (ADMIN_BACK, ABON_CANCEL):
        return await abon_back(message, state)
    if message.text != ABON_CONFIRM:
        await message.answer("Натисніть «✅ Підтвердити» або «✖️ Скасувати».")
        return
    data = await state.get_data()
    await state.clear()
    try:
        tg, client_text, admin_text = await asyncio.to_thread(
            save_abonement_operation, data, message.from_user.full_name
        )
    except Exception:
        logging.error("Операцію з абонементом не збережено", exc_info=True)
        await message.answer("❗ Не вдалося зберегти операцію. Перевірте лист «💳 Баланс».", reply_markup=admin_kb)
        return
    try:
        await bot.send_message(int(tg), client_text)
    except Exception as e:
        admin_text += f"\n⚠️ Клієнту повідомлення не доставлено: {e}"
    await message.answer(admin_text, reply_markup=admin_kb)


async def periodic_abonement_reminders():
    """
    Щодня о 10:00: клієнтам з абонементом нагадуємо про платіж за 3 дні та в день оплати,
    наступного дня після терміну повідомляємо, що знижка абонемента призупинена.
    Платіж «на паузі» (на балансі більше двох платежів) — без нагадувань. Адміну — зведення.
    """
    while True:
        await asyncio.sleep(seconds_until_hm(ABON_REMINDER_TIME))
        try:
            clients = await asyncio.to_thread(sheet_clients.get_all_records)
            values = await asyncio.to_thread(get_balance_values)
            today = datetime.now().date()
            summary = []
            for row in clients:
                tg = str(row.get("telegram_id", "")).strip()
                abon = abonement.status(row, abonement.balance_of(values, tg), today, PRICE_DATA)
                if not tg or not abon["tier"] or abon["paused"] or not abon["expires"]:
                    continue
                days_left = (abon["expires"] - today).days
                if days_left in (3, 0):
                    when = "сьогодні" if days_left == 0 else f"до {abonement.fmt_date(abon['expires'])}"
                    text = (
                        f"Нагадуємо: наступний платіж за абонемент <b>{abon['label']}</b> — {when}.\n"
                        f"Зараз на балансі: <b>{abonement.money(abon['balance'])} грн</b>.\n\n"
                        "Оплатити можна терміналом або готівкою під час забору, переказом на рахунок "
                        "чи за посиланням. Напишіть нам, як Вам зручніше."
                    )
                elif days_left == -1:
                    text = (
                        f"Термін оплати абонемента <b>{abon['label']}</b> минув, тому знижка абонемента "
                        "тимчасово не діє. Залишок балансу збережено. Після оплати знижка відновиться."
                    )
                else:
                    continue
                summary.append(f"{esc(row.get('name', ''))} — {abon['label']}, {'термін минув' if days_left < 0 else f'платіж через {days_left} дн.'}")
                try:
                    await bot.send_message(int(tg), text)
                except Exception as e:
                    logging.warning(f"Нагадування про абонемент не доставлено {tg}: {e}")
            if summary and ADMIN_IDS:
                await bot.send_message(ADMIN_IDS[0], "💳 <b>Абонементи сьогодні</b>\n" + "\n".join(summary))
        except Exception:
            logging.error("Нагадування про абонементи не вдалися", exc_info=True)
        await asyncio.sleep(60)


@dp.message(F.text == "Особистий кабінет", any_state)
async def personal_account(message: Message, state: FSMContext):
    await state.clear()

    if not get_client_by_telegram_id(message.from_user.id):
        await message.answer(
            "<b>Особистий кабінет</b>\n\n"
            "Поки що я не знайшов Ваш профіль у базі.\n\n"
            "Щоб створити профіль, скористайтесь кнопкою «Здати речі» "
            "або оформіть перше замовлення.",
            reply_markup=main_menu,
        )
        return

    await send_cabinet_view(message, "home")


# Вільний текст -> AI-асистент. Має бути ОСТАННІМ обробником повідомлень (ловить будь-який
# текст), тому стоїть після всіх кнопок. Випадково видалений у 8a52fe9 (PR #22), відновлено 2026-12-03.
@dp.message(F.text)
async def chat_with_assistant(message: Message, state: FSMContext):
    # Клієнт посеред оформлення (замовлення, заявка тощо) — не заважаємо
    if await state.get_state() is not None:
        return

    # Команди не чіпаємо (наприклад /start)
    if message.text.startswith("/"):
        return

    # Кнопки меню асистенту не відправляємо
    if message.text in MENU_BUTTONS:
        await message.answer("Будь ласка, скористайтеся кнопками меню.", reply_markup=main_menu)
        return

    try:
        # Статус «друкує…», поки асистент думає
        await bot.send_chat_action(chat_id=message.chat.id, action="typing")
        user = message.from_user
        answer, actions = await ask_assistant(message.text, user.id, user.full_name or "", user.username or "")
        # Відповідь — звичайний текст; екрануємо, бо бот надсилає з parse_mode=HTML
        if answer:
            await message.answer(esc(answer), reply_markup=ai_buttons_kb(actions))
        else:
            await message.answer(AI_FALLBACK)
    except Exception:
        logging.error("Помилка AI-консультанта", exc_info=True)
        await message.answer(AI_FALLBACK)


@dp.callback_query(F.data.startswith("ai:"))
async def ai_button_pressed(callback: CallbackQuery, state: FSMContext):
    """Кнопка під відповіддю асистента працює так само, як відповідна кнопка меню."""
    key = callback.data.split(":", 1)[1]
    handlers = {
        "order": start_order,
        "price": open_price_menu,
        "atelier": start_atelier_from_menu,
        "contact": contact_info,
    }
    handler = handlers.get(key)
    await callback.answer()
    if not handler or not callback.message or key not in AI_BUTTONS:
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)  # кнопки одноразові
    except Exception:
        pass
    # Обробники меню чекають повідомлення від клієнта — підставляємо клієнта й текст кнопки меню
    fake = callback.message.model_copy(update={"from_user": callback.from_user, "text": AI_BUTTONS[key][1]})
    await handler(fake, state)


async def send_winback_messages():
    """
    Раз на добу перевіряє клієнтів, які давно не робили замовлень (30+ днів),
    і надсилає їм тепле нагадування. НЕ обіцяє конкретний відсоток знижки в тексті —
    щоб не розійтися з реальною програмою Pralnya Club (яка рахується в api.py
    від суми витрат) — натомість спрямовує клієнта в кабінет, де цифра завжди актуальна.
    Не спамить повторно — дата останнього win-back повідомлення зберігається в Clients.
    """
    try:
        orders = sheet_orders.get_all_records()
        clients = sheet_clients.get_all_records()
        headers = sheet_clients.row_values(1)

       # Остання дата замовлення для кожного telegram_id
        last_order_date = {}

        for row in orders:
            tg_id = str(row.get("telegram_id", "")).strip()
            date_str = str(row.get("Дата", "")).strip()

            if not tg_id or not date_str:
                continue

            try:
                order_date = parse_order_date(date_str)

                if order_date is None:
                    continue

                order_date = datetime.combine(
                    order_date,
                    datetime.min.time()
                )

            except (ValueError, TypeError):
                continue

            if (
                tg_id not in last_order_date
                or order_date > last_order_date[tg_id]
            ):
                last_order_date[tg_id] = order_date

        # Додаємо колонку для дати win-back, якщо її ще нема
        if "Останній winback" not in headers:
            sheet_clients.update_cell(1, len(headers) + 1, "Останній winback")
            winback_col_index = len(headers) + 1
        else:
            winback_col_index = headers.index("Останній winback") + 1

        now = datetime.now()
        INACTIVE_DAYS = 30
        WINBACK_COOLDOWN_DAYS = 30

        for i, client_row in enumerate(clients, start=2):  # рядок 1 — заголовки
            tg_id = str(client_row.get("telegram_id", "")).strip()
            if is_opted_out(client_row):
                continue  # клієнт відписався від новин і пропозицій
            if not tg_id or tg_id not in last_order_date:
                continue  # ще жодного замовлення — не наш кейс для winback

            days_since_order = (now - last_order_date[tg_id]).days
            if days_since_order < INACTIVE_DAYS:
                continue

            last_winback_str = str(client_row.get("Останній winback", "")).strip()
            if last_winback_str:
                try:
                    last_winback_date = datetime.strptime(last_winback_str, "%Y-%m-%d")
                    if (now - last_winback_date).days < WINBACK_COOLDOWN_DAYS:
                        continue  # вже надсилали нещодавно
                except ValueError:
                    pass

            try:
                await bot.send_message(
                    tg_id,
                    "<b>Давно Вас не було!</b>\n\n"
                    "Скучили за Вами. Оформіть нове замовлення прямо в застосунку — "
                    "і загляньте в «Кабінет», там завжди видно Вашу актуальну знижку Pralnya Club.",
                )
                sheet_clients.update_cell(i, winback_col_index, now.strftime("%Y-%m-%d"))
                await asyncio.sleep(0.2)
            except Exception as e:
                logging.error(f"Не вдалося надіслати winback {tg_id}: {e}")

    except Exception as e:
        logging.error("Помилка send_winback_messages", exc_info=True)
        print(f"❌ Помилка winback: {e}")


async def periodic_winback():
    # Пауза перед першим проходом — з усіх фонових задач ця найважча (сканує і Clients, і Лист1)
    await asyncio.sleep(35)
    while True:
        await send_winback_messages()
        await asyncio.sleep(86400)  # раз на добу


async def periodic_notify():
    await asyncio.sleep(15)
    while True:
        await notify_now()
        await asyncio.sleep(300)  # каждые 5 минут


def seconds_until(hour: int) -> float:
    now = datetime.now()
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def periodic_backup():
    """Щоночі надсилає копію таблиці першому адміністратору (без звуку)."""
    while True:
        await asyncio.sleep(seconds_until(BACKUP_HOUR))
        if ADMIN_IDS:
            await send_backup(ADMIN_IDS[0], silent=True)
        await asyncio.sleep(60)


ABON_REMINDER_TIME = "10:00"  # нагадування про платіж за абонемент Private


def seconds_until_hm(hm: str) -> float:
    hour, minute = (int(x) for x in hm.split(":"))
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def periodic_daily(hm: str, builder, name: str):
    """Щодня о hm (Пн–Сб) надсилає першому адміністратору текст від builder(); порожній текст — нічого."""
    while True:
        await asyncio.sleep(seconds_until_hm(hm))
        if datetime.now().weekday() == 6 or not ADMIN_IDS:  # неділя — вихідний
            await asyncio.sleep(60)
            continue
        try:
            text = await asyncio.to_thread(builder)
            if text:
                await bot.send_message(ADMIN_IDS[0], text)
        except Exception:
            logging.error(f"{name} не вдалося", exc_info=True)
        await asyncio.sleep(60)


async def periodic_pickup_reminders():
    """
    Раз на 5 хв: замовлення «Очікує», у яких в «Час» обране вікно (кнопкою), отримують нагадування
    приблизно за 30 хв до початку вікна. Відмітка — колонка «Нагадування» (дописується праворуч, якщо її нема).
    """
    await asyncio.sleep(90)
    while True:
        try:
            values = await asyncio.to_thread(sheet.get_all_values)
            if values and len(values) > 1:
                headers = values[0]
                col = {name: get_or_create_column(sheet, headers, name) for name in
                       ("Статус", "Час", "telegram_id", "Номер замовлення", "Нагадування")}
                now = datetime.now()
                for row_number, row in enumerate(values[1:], start=2):
                    get = lambda k: row[col[k]].strip() if col[k] < len(row) else ""  # noqa: E731
                    if get("Статус") not in ("", "Очікує") or get("Нагадування"):
                        continue
                    start = parse_slot(get("Час"), now)
                    if not start or not (timedelta(0) < start - now <= timedelta(minutes=35)):
                        continue
                    chat_id = get("telegram_id")
                    if not chat_id.isdigit():
                        continue
                    try:
                        await bot.send_message(
                            int(chat_id),
                            f"Нагадуємо: сьогодні {window_hours(get('Час'))} заберемо Ваші речі "
                            f"(замовлення {esc(get('Номер замовлення'))}).\n"
                            "Будь ласка, будьте вдома в цей час: заберемо речі й залишимо Вам чистий фірмовий пакет. "
                            "Якщо плани змінилися — напишіть нам "
                            "через «Зв’язатися з нами».",
                        )
                        mark = now.strftime("%Y-%m-%d %H:%M")
                    except (TelegramForbiddenError, TelegramBadRequest):
                        mark = "не доставлено"
                    await asyncio.to_thread(sheet.update_cell, row_number, col["Нагадування"] + 1, mark)
        except Exception:
            logging.error("Нагадування про забір не вдалися", exc_info=True)
        await asyncio.sleep(300)


class AdminAlertHandler(logging.Handler):
    """Збирає помилки з логу; periodic_alerts() раз на 10 хв надсилає адміну коротке зведення."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.count = 0
        self.last = ""

    def emit(self, record):
        try:
            msg = record.getMessage()
            # короткі обриви зв'язку з Telegram aiogram перепідключає сам — це не привід будити адміна
            if record.name.startswith("aiogram") and ("Failed to fetch updates" in msg or "NetworkError" in msg):
                return
            self.count += 1
            self.last = msg[:600]
        except Exception:
            pass


alert_handler = AdminAlertHandler()
logging.getLogger().addHandler(alert_handler)
API_HEALTH_URL = os.getenv("API_HEALTH_URL", "https://mini-mrip.onrender.com/api/prices")


async def api_is_up() -> bool:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.head(API_HEALTH_URL) as resp:
                return resp.status < 500
    except Exception:
        return False


async def periodic_alerts():
    """
    Раз на 10 хв: якщо в логах бота були помилки — одне зведення адміну;
    якщо API (Mini App, AI, ціни) двічі поспіль не відповідає — попередження, і окремо — коли знову працює.
    """
    await asyncio.sleep(120)
    api_failures, api_down_reported = 0, False
    while True:
        lines = []
        if alert_handler.count:
            lines.append(f"⚠️ У боті {alert_handler.count} помилок за 10 хв. Остання:\n<code>{esc(alert_handler.last)}</code>")
            alert_handler.count, alert_handler.last = 0, ""
        if await api_is_up():
            if api_down_reported:
                lines.append("✅ API (Mini App, AI-консультант) знову працює.")
            api_failures, api_down_reported = 0, False
        else:
            api_failures += 1
            if api_failures >= 2 and not api_down_reported:
                lines.append("🔴 API не відповідає вже ~20 хв: Mini App і AI-консультант можуть не працювати. "
                             "Перевірте сервіс mini на Render (Logs / Events).")
                api_down_reported = True
        if lines and ADMIN_IDS:
            try:
                await bot.send_message(ADMIN_IDS[0], "\n\n".join(lines))
            except Exception as e:
                print(f"⚠️ Сповіщення адміну не надіслано: {e}")
        await asyncio.sleep(600)


async def run_bot_with_restart():
    """
    Polling з автоматичним самовідновленням. Раніше polling і веб-сервер
    були запущені разом через asyncio.gather() — якщо polling падав
    (обрив мережі, конфлікт getUpdates при передеплої на Render тощо),
    виняток гасив ОБИДВІ задачі, і процес завершувався цілком. Render
    міг не піднімати його одразу сам, тому й доводилось рестартити руками.
    Тепер збій у polling просто логується і повторюється — веб-сервер
    (на який ходить АптаймБот) при цьому й не помічає, що щось було.
    """
    while True:
        try:
            await dp.start_polling(bot)
        except Exception as e:
            logging.error(f"⚠️ Бот (polling) впав, перезапускаю через 5 секунд: {e}")
            logging.error(traceback.format_exc())
            await asyncio.sleep(5)


async def main():
    print("✅ Бот запущен!")
    
    # Ваши фоновые задачи
    asyncio.create_task(periodic_notify())
    asyncio.create_task(check_consultation_statuses(bot))
    asyncio.create_task(periodic_winback())
    asyncio.create_task(periodic_prices())
    asyncio.create_task(periodic_backup())
    asyncio.create_task(periodic_alerts())
    asyncio.create_task(periodic_pickup_reminders())
    asyncio.create_task(periodic_daily(DIGEST_TIME, build_morning_digest, "Ранкове зведення"))
    asyncio.create_task(periodic_daily(EVENING_CHECK_TIME, build_evening_check, "Вечірня перевірка терміну"))
    asyncio.create_task(periodic_seasonal())
    asyncio.create_task(periodic_abonement_reminders())
    asyncio.create_task(setup_menu_button())
    asyncio.create_task(periodic_photo_links())
    
    # Настраиваем FastAPI-сервер uvicorn — саме він тримає порт живим для Render/АптаймБот
    port = int(os.environ.get("PORT", 8000))
    config = uvicorn.Config(app=app, host="0.0.0.0", port=port, log_level="info")
    server = uvicorn.Server(config)

    # Бот запускається окремою задачею з самовідновленням, а не gather() —
    # щоб його падіння не тягнуло за собою веб-сервер (і навпаки)
    asyncio.create_task(run_bot_with_restart())
    await server.serve()

if __name__ == "__main__":
    asyncio.run(main())