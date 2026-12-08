# ARCHITECTURE — Пральня Вдома

_Обновлено: 2026-11-27 (ИИ-ассистент v1). Ранее: 2026-11-25. Составлено по коду веток `main`; настройки Render не проверялись._

## Схема

```
Клиент ──► Сайт (GitHub Pages, pralnyavdoma) ──ссылки t.me/CleanHomeKyivBot?start=order|atelier|b2b──┐
                                                                                                      ▼
Клиент ──► Telegram-бот (Render, Pralnya/PralnyaVdoma.py, aiogram 3 + polling) ──gspread──► Google Sheet «Pralnya»
             │  ИИ: вопросы → POST /api/ai/bot (ассистент в API)                               ▲
             │  фоновые задачи: статусы (5 мин), ателье/B2B статусы, winback (24 ч)            │
             └─ FastAPI «/» только для пинга аптайм-ботом                                       │
                                                                                               │
Клиент ──► Mini App (GitHub Pages, mini/frontend) ──fetch──► API (Render, mini/api.py, FastAPI) ─┘
                                                              ИИ-ассистент: assistant/brain.py (Gemini) — один для бота и Mini App
                                                              уведомления клиенту и админу через Bot API
```

## Компоненты

### Бот — `Mykich/Pralnya`
- Один файл `PralnyaVdoma.py` (~3 900 строк): меню, FSM-сценарии (MemoryStorage, состояние теряется при рестарте), админка (`ADMIN_IDS` в коде), рассылки, новости.
- Цены: словарь `PRICE_LIST` + `ITEM_ALIASES`, тексты прайса захардкожены в хендлерах.
- Таблица: сервис-аккаунт из файла `pralnya-feee1a9984bf.json` (в `.gitignore`, в репозиторий не попадает), открывает таблицу по имени «Pralnya».
- Переменные окружения: `TELEGRAM_TOKEN`, `PORT`, необязательная `AI_URL` (по умолчанию `https://mini-mrip.onrender.com/api/ai/bot`). `GEMINI_API_KEY` боту больше не нужен.
- `watcher.py` (локальный перезапуск), `check.py` (список моделей Gemini) — вспомогательные.
- `bot_errors.log` закоммичен в репозиторий (не должен).

### API — `Mykich/mini/api.py`
- Эндпоинты: `GET/POST /api/cabinet`, `POST /api/order` (+ `/api/orders`, `/api/order/`), `POST /api/b2b`, `POST /api/ai` (Mini App, подпись initData), `POST /api/ai/bot` (бот, заголовок `X-Bot-Signature` = HMAC-SHA256 от TELEGRAM_TOKEN).
- Сервис-аккаунт из `credentials.json`; таблица по имени.
- Переменные окружения: `TELEGRAM_TOKEN`, `ADMIN_CHAT_ID`, `GEMINI_API_KEY`, `PORT`; необязательные `GEMINI_MODEL` (по умолч. gemini-2.5-flash), `AI_USER_HOURLY` (20), `AI_USER_DAILY` (60), `AI_GLOBAL_DAILY` (1500). `OPENAI_API_KEY` больше не нужен.
- **ИИ-ассистент** (`assistant/`): база знаний `assistant/knowledge/*.md` (о компании, график, условия, политика повреждений) + `catalog/prices.json` (прайс, доставка, Club, «только после осмотра») целиком в системном промпте; модель Gemini через `google-genai`; лимиты сообщений; ответ — обычный текст без Markdown. Чтобы ассистент «узнал» новое — правим эти файлы.
- **Память и передача администратору** (ассистент v2, 2026-11-27): помнит последние 12 сообщений разговора (отдельно бот и Mini App, забывает после 2 ч тишины или рестарта). Если нужна людина (просит менеджера, скарга, пошкоджена річ, конкретне замовлення, нет ответа в базе) — модель ставит метку `[[ADMIN]]`, API шлёт разговор в `ADMIN_CHAT_ID` с командой `/reply_<id>`; не чаще раза в 30 мин на клиента. `/reply_` в боте работает только для `ADMIN_IDS`.
- **Заказы, кнопки, журнал** (ассистент v3, 2026-11-27): инструмент `get_my_orders` (Gemini function calling) — API отдаёт модели только заказы этого клиента (по telegram_id из подписи) и его скидку Club; общий код с кабинетом — `collect_client_data()`. Кнопки под ответом: метки `[[BTN:...]]`, до 2; бот — inline-кнопки `ai:order|price|atelier|contact` (вызывают те же обработчики, что меню), Mini App — `order|atelier|cabinet`. Журнал вопросов — лист `AI_log` (Дата | Канал | Telegram ID | Ім'я | Питання | Відповідь | Кнопки | Передано адміну); лист создаётся вручную, без него журнал не пишется.
- Скидка Pralnya Club: 5% от 2 000 ₴, 10% от 5 000 ₴ трат. Абонемент Private (`abonement.py`, одинаковый в бот и API): к заказу применяется большая из скидок Club и уровня абонемента.

### Mini App — `Mykich/mini/frontend`
- `index.html` + Tailwind CDN, `services.js` (каталог `servicesData`, используется), `data.js` (старый каталог `SERVICES`, не используется), `app.js` (логика, адрес API `mini-mrip.onrender.com`).

### Сайт — `Mykich/pralnyavdoma`
- Адрес: `https://pralnyavdoma.com.ua` (файл `CNAME`; старый `mykich.github.io/pralnyavdoma` перенаправляет). Прайс сайт берёт из `GET mini-mrip.onrender.com/api/prices`, поэтому домен есть в CORS API (mini#24).
- Статический `index.html`, `style/`, `js/`, `img/`. Папка `textolite/` (PHP-редактор) лишняя.

## Google Sheet «Pralnya»

| Лист | Назначение | Кто пишет |
|---|---|---|
| Лист1 | заказы прачечной, колонки A–S (новые колонки только справа от S: бот и API пишут по позиции) (Дата … telegram_id, Оплата, Дата готовності, Рейтинг) | бот, API; Q–R вручную; S бот |
| Atelier | заявки ателье, A–K | бот, API |
| B2B_General | заявки B2B, A–L (L без заголовка) | бот, API |
| Clients | клиенты, A–G; E «subscription» = уровень абонемента Private (2500/5000), F «subscription_expires» = сплачено до | бот, API |
| 💳 Баланс | журнал денег абонемента Private: оплата/поповнення (+), списання за заказ и повернення (−); баланс = сумма по telegram_id | бот (создаёт сам) |
| 📈 Клієнти | статистика по клиентам: заказы, траты без отменённых, уровень Club, дни без заказа | формулы (ARRAYFORMULA) |
| 🧾 Приймання | приёмка на стойке: одна строка = одна вещь (бирка PV-123-1, состояние, риск/согласие, фото, цена за вещь, квитанция, выдача) | вручную / бот (позже) |
| _Розрахунок (скрытый) | нормализация даты/суммы/telegram_id из Лист1, итоги по клиентам | формулы |
| 📊 Дашборд, 👤 Картка клієнта, 📋 Пайплайн, ✅ Завдання | отчёты и задачи | формулы / вручную |
| Config, News | приветствие, новости | бот (Config B1 не используется) |

## Источники правды (сейчас и цель)

| Данные | Сейчас | Цель |
|---|---|---|
| Цены | `PRICE_LIST` бота, `services.js`, `data.js`, промпт ИИ API, `index.html` сайта | один каталог, из которого читают все |
| Статусы | `ORDER_STATUSES` бота, словарь в `save_new_status`, строки в API, списки на «Пайплайн» | один словарь |
| Дата | бот `дд.мм.рррр`, API `рррр-мм-дд [чч:мм]` | один формат (решить) |
| Номер заказа | PV-/ORD-, ATL- (бот с 01.12 тоже ATL-, старые AT- остаются), B2B- двух видов | один генератор |
