# Фірмові банери бота

Банери 1280×640 у стилі сайту (шрифти Cormorant Garamond + Manrope, кольори з `pralnyavdoma/style/site.css`, логотип і фото з сайту).
Готові файли лежать у `assets/banners/` і надсилаються ботом функцією `send_banner()`:

| Файл | Де показується |
|---|---|
| `welcome.jpg` | /start (клієнт) |
| `price.jpg` | кнопка «Прайс» |
| `atelier.jpg` | «Заявка в ательє» і посилання з сайту `?start=atelier` |

## Як змінити банер
1. Поправити текст у `tools/banners/<назва>.html` (фото беруться з сусідньої папки репозиторію сайту `pralnyavdoma`).
2. Відрендерити PNG (потрібні Node.js і Playwright): `node shot.js welcome price atelier` у цій папці.
3. Перевести PNG у JPG (якість 90) і покласти в `assets/banners/` з тією ж назвою.

Текст під банером (підпис) — у `PralnyaVdoma.py`, не довше 1024 символів, інакше бот надішле його без картинки.
