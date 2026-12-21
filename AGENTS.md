# Figures Hub

Рабочий каталог — корень репозитория. Python 3.12, FastAPI, SQLite, Telethon, браузерный JS без сборки. Установка через python -m pip install -r requirements.txt в .venv. Локальный запуск python app.py. Не включайте внешние интеграции в тестах.

Перед изменениями проследите цепочку static → app → worker → storage/domain → адаптеры. Миграции должны сохранять личную базу и историю. Изменение UI проверяйте в запущенном Chrome. При существенной смене макетов документируйте исследование UI до правок.

Проверки из корня
- python -m unittest discover -s tests
- python -m pip check
- node --check для каждого файла в static
- node tests/browser.cjs, node tests/flows.cjs, node tests/gallery.cjs, node tests/interests.cjs, node tests/estimate.cjs и node tests/journal.cjs при запущенном сервисе, установленном Chrome и Playwright. Используйте отдельную базу для изменений. Переменная PRACTICE=1 включает сценарии редактирования на учебных данных.

Никаких токенов, сессий, локальных БД, приватных списков, QR, отчётов с личными данными и журналов запросов в Git. Внешняя отправка и платные вызовы требуют разрешения владельца. Для ревью используйте изолированные тестовые данные.
