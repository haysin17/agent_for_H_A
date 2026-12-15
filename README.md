# Home Assistant AI Agent

Україномовний асистент для Home Assistant (HA) через Ollama. Працює в терміналі або приватному чаті Telegram. Читає стани пристроїв, показує погоду, будує графіки температури й керує освітленням, вимикачами та термостатами.

## Запуск із PowerShell

Потрібні Python 3.11 або новіший, доступ до REST API Home Assistant і сервер Ollama з моделлю, що підтримує виклики інструментів. Типова модель — `qwen3:14b`.

Виконайте в корені репозиторію. Якщо `.venv` уже існує, пропустіть перший рядок.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:OLLAMA_HOST = "https://ollama.example.com"
$env:HA_URL = "http://homeassistant:8123"
$env:OLLAMA_KEY = [System.Net.NetworkCredential]::new("", (Read-Host "Ключ Ollama" -AsSecureString)).Password
$env:HA_TOKEN = [System.Net.NetworkCredential]::new("", (Read-Host "Токен HA" -AsSecureString)).Password
.\.venv\Scripts\python.exe -m ha_agent
```

Замініть адреси на власні. Використовуйте довірене з’єднання та окремий обліковий запис HA з потрібними правами. Токен доступу створюється в профілі користувача HA. Секрети в цих командах вводяться приховано та залишаються у змінних середовища поточного процесу. Не зберігайте їх у Git.

Почніть із запитів «Чи доступний Home Assistant?» та «Яка температура у вітальні?». Порожній рядок завершує CLI. Для сумісності залишено `python agent_H_A.py`.

## Налаштування

[.env.example](.env.example) містить перелік змінних. Програма читає середовище процесу через `os.getenv`. Копіювання шаблону в `.env` саме собою нічого не завантажує.

| Змінна | Призначення |
| --- | --- |
| `OLLAMA_HOST`, `OLLAMA_KEY` | Обов’язкові адреса сервера та ключ Bearer |
| `OLLAMA_MODEL` | Типово `qwen3:14b` |
| `OLLAMA_CA_CERT` | Шлях до власного CA у форматі PEM. Порожнє значення вмикає системні сертифікати |
| `HA_URL` | Адреса без `/api`. Типово `http://homeassistant:8123` |
| `HA_TOKEN` | Обов’язковий токен HA |
| `TELEGRAM_BOT_TOKEN` | Перемикає програму з CLI на Telegram |
| `TELEGRAM_ALLOWED_USER_IDS` | Числові ID користувачів через кому. Обов’язкові для Telegram |

Для сумісності у Windows, коли `OLLAMA_CA_CERT` не задано й існує `D:\porada-access-ca.crt`, агент використовує цей файл. Для власного CA задайте шлях явно. Перевірка TLS залишається увімкненою.

### Telegram

Створіть бота через BotFather. У тому ж вікні PowerShell задайте свій ID замість прикладу й запустіть агента.

```powershell
$env:TELEGRAM_ALLOWED_USER_IDS = "123456789"
$env:TELEGRAM_BOT_TOKEN = [System.Net.NetworkCredential]::new("", (Read-Host "Токен Telegram" -AsSecureString)).Password
.\.venv\Scripts\python.exe -m ha_agent
```

Бот відповідає лише дозволеним користувачам у приватних чатах. `/start` виводить привітання, `/reset` очищає історію поточного діалогу. Для повернення до CLI зупиніть бота, виконайте `Remove-Item Env:TELEGRAM_BOT_TOKEN` і запустіть агента знову. Історія зберігається в пам’яті. Поки бот очікує підтвердження, інші повідомлення стоять у черзі.

## Можливості й обмеження

- Читання охоплює `light`, `switch`, `sensor`, `binary_sensor`, `climate`, `camera` і `weather`. Для камер доступний стан без відео. Графік температури за 1–168 годин надсилається у Telegram як SVG. CLI не зберігає файл.
- Назви, стани, дозволені атрибути, запити й історія передаються налаштованому серверу Ollama. Враховуйте це під час вибору сервера.
- Світло перемикається без підтвердження. Для `switch` і `climate` потрібна відповідь `y` у CLI або кнопка Telegram протягом 180 секунд. Перевіряйте назву, ID та параметри.
- Діапазон `brightness_pct` становить 0–100, `temperature` — 5–30 у шкалі HA. Конвертації одиниць немає. Для зміни температури модель має отримати ID у попередньому списку `climate` в межах поточного запиту. Обрізані зі списку ID не дозволяються.
- На один запит користувача дозволено одну спробу запису для кожного пристрою. Новий запит створює новий контекст. Після тайм-ауту не повторюйте `toggle` навмання. Спочатку запитайте поточний стан.
- `ok=true` означає прийняття команди HA. `confirmed` показує збіг із ціллю, `changed` — зміну спостережуваного значення. `null` означає брак даних. Якщо відповіді сервісу недостатньо, агент один раз перечитує стан. Пристрої з повільним оновленням можуть вимагати пізнішої перевірки.
- За невідомого результату запису (`execution_unknown`), непідтвердженого результату або відмови користувача агент завершує обробку запиту. У складеній команді попередні дії могли вже виконатися.

## Архітектура

```text
CLI / Telegram  →  agent.run_agent  ↔  Ollama
                          ↓
               tools.registry.invoke_tool
                          ↓
           entities / control / history / weather
                          ↓
                   ha_client  ↔  HA
```

`config.py` містить налаштування і правила доступу, `prompts.py` — інструкції моделі. `ToolContext` живе протягом одного запиту. Реєстр перевіряє аргументи за JSON Schema. Підтвердження і передавання вкладень реалізують інтерфейси CLI та Telegram.

Щоб додати інструмент, оголосіть функцію з декоратором `@tool` і параметром `*, context: ToolContext`. Для нового модуля додайте імпорт у `ha_agent/tools/__init__.py`. Обмежте доступні дані, перевірте аргументи й додайте тести успіху та відмови через `invoke_tool`. Приклад можна знайти в [weather.py](ha_agent/tools/weather.py).

## Перевірка змін

Для роботи з кодом і рев’ю дивіться [інструкції для агентів](AGENTS.md).

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m pytest -q
```

Тести використовують імітації зовнішніх сервісів. Для перевірки без доступу до локального кешу pytest додайте `-p no:cacheprovider`. [GitHub Actions](.github/workflows/ci.yml) запускає перевірки на Python 3.11 і 3.14. Дивіться також [план розвитку](ROADMAP.md).
