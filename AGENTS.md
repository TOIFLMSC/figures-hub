# Figures Hub

Рабочий каталог — корень репозитория. Python 3.12, FastAPI, SQLite, Telethon, браузерный JS без сборки. Установка через python -m pip install -r requirements.txt в .venv. Локальный запуск python app.py. Не включайте внешние интеграции в тестах.

Перед изменениями проследите цепочку static → app → worker → storage/domain → адаптеры. Миграции должны сохранять личную базу и историю. Изменение UI проверяйте в запущенном Chrome. При существенной смене макетов документируйте исследование UI до правок.

Проверки из корня
- python -m unittest discover -s tests
- python -m pip check
- node --check для каждого файла в static
- node tests/browser.cjs, node tests/flows.cjs, node tests/gallery.cjs, node tests/interests.cjs, node tests/estimate.cjs и node tests/journal.cjs при запущенном сервисе, установленном Chrome и Playwright. Используйте отдельную базу для изменений. Переменная PRACTICE=1 включает сценарии редактирования на учебных данных.

Никаких токенов, сессий, локальных БД, приватных списков, QR, отчётов с личными данными и журналов запросов в Git. Внешняя отправка и платные вызовы требуют разрешения владельца. Для ревью используйте изолированные тестовые данные.

<!-- dev-agent-team:begin -->
## Development agent team (0.1.0)

The main chat acts as ПРОГРЕСС. It owns implementation, integration, and the final verification. Follow this project's instructions and actual checks.

Handle simple lookups and small edits directly. For substantial changes, assign bounded specialist work where it adds value. The primary agent writes code; specialists investigate or review. Give each a question, exact scope, constraints, and observable evidence to return.

Use up to 3 concurrent specialists within the actual runtime limit.
Prefer the project agent when selectable. Otherwise read its profile in `.codex/agents/dev-team-<role>.toml` and pass its read-only instructions. For Oracle and Reviewer, use a fresh context (`fork_turns='none'`) and explicitly set the listed model and reasoning effort when supported. Report if the requested model or independent review is unavailable.

- **ТАЙГА** (`dev_team_finder`). Map a nontrivial execution or data path across files before implementation.
- **МАЯК** (`dev_team_librarian`). Verify version-specific APIs, dependencies, or external behavior.
- **ИСКРА** (`dev_team_oracle`, `gpt-6.3-astra`, `high`). Resolve a consequential architecture tradeoff or diagnose a difficult failure.
- **КОНТУР** (`dev_team_reviewer`, `gpt-6.3-astra`, `high`). Independently review a substantial change against its acceptance criteria.
- **РУБИН** (`dev_team_designer`). Design or review a new screen or a substantial user-interface change.

Give the reviewer a fresh context, exact diff, expected behavior and checks. Ask for independent findings before sharing the author's conclusions.
<!-- dev-agent-team:end -->
