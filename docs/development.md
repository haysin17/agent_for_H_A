# Розробка

Виконуйте команди з кореня репозиторію у PowerShell. Спочатку створіть віртуальне середовище за [інструкцією запуску](../README.md#швидкий-старт-у-powershell).

## Як додати інструмент

Щоб додати інструмент, оголосіть функцію з декоратором `@tool` і параметром `*, context: ToolContext`. Для нового модуля додайте імпорт у `ha_agent/tools/__init__.py`. Обмежте доступні дані, перевірте аргументи й додайте тести успіху та відмови через `invoke_tool`. Приклад можна знайти в [weather.py](../ha_agent/tools/weather.py). Оновіть перелік у [тесті реєстру](../tests/test_registry.py).

## Перевірка змін

Для роботи з кодом і рев’ю дивіться [інструкції для агентів](../AGENTS.md).

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
git diff --check
```

Тести використовують імітації зовнішніх сервісів. [GitHub Actions](../.github/workflows/ci.yml) запускає перевірки на Python 3.11 і 3.14. Дивіться також [план розвитку](../ROADMAP.md).

## Порівняння моделей

[Шість українських сценаріїв](../benchmarks/compare.py) відтворюють читання температури, вибір пристрою, неоднозначні назви та дві команди в різних кімнатах. Команда нижче звертається до налаштованого сервера Ollama. Вона підміняє Home Assistant тестовими даними та не запускає Telegram. Для звичайних тестів pytest сервер Ollama не потрібен.

```powershell
.\.venv\Scripts\python.exe -m benchmarks.compare qwen3:14b qwen3.8:latest
```

Для порівняння з додатковим системним промптом передайте `--prompt шлях-до-файлу.txt` з текстом у UTF-8. Кожен рядок результату — JSON. `proposed` містить цілі викликів керування, що дійшли до перевірки, `writes` — дії в імітації HA. [Результати порівняння](../benchmarks/RESULTS.md) містять умови та обмеження вимірювань.

[← До README](../README.md)
