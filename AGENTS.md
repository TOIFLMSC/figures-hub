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
## Development agent team (0.2.0)

The main thread is ПРОГРЕСС (gpt-6.3-astra, high, Standard by default). Honor user overrides. Own decisions, progress updates, integration, final checks and release. Handle small edits and routine work directly. For substantial work, create dedicated child threads for the relevant stages. Reuse the author for fixes. Only the coordinator delegates. Child threads return evidence and do not release.

Use up to 3 concurrent specialists within the actual runtime limit. Give each the original request, delegated freedom, agreed decisions, scope, baseline, constraints and acceptance checks. Share concise findings between threads. Start specialists with fresh context (fork_turns='none'). Prefer the project role. Otherwise pass its .codex/agents/dev-team-<role>.toml contract and explicitly set the listed model and reasoning effort when supported. Report missing capabilities.

Delegate implementation and tests to the developer. Assign one writer per file. Parallelize independent scopes. Other specialists are read-only. For a small isolated coding task use gpt-6.2-sol medium if available.

- **ТАЙГА** (`dev_team_finder`, `gpt-6.2-sol`, `medium`). Map a nontrivial execution or data path across files before implementation.
- **МАЯК** (`dev_team_librarian`, `gpt-6.3-astra`, `medium`). Verify version-specific APIs, dependencies, or external behavior.
- **ИСКРА** (`dev_team_oracle`, `gpt-6.3-astra`, `high`). Resolve a consequential architecture tradeoff or diagnose a difficult failure.
- **КОНТУР** (`dev_team_reviewer`, `gpt-6.3-astra`, `medium`). Independently review a substantial change against its acceptance criteria.
- **РУБИН** (`dev_team_designer`, `gpt-6.2-sol`, `high`). Design or review a new screen or a substantial user-interface change.
- **РАЗРАБОТЧИК** (`dev_team_developer`, `gpt-6.2-sol`, `high`). Implement a bounded feature or fix and its tests in an assigned child thread.

Give the independent reviewer the original goal, stable diff and checks before sharing author conclusions. For critical auth, payments or recovery use an independent gpt-6.3-astra high review with the same read-only contract, unless the user specifies otherwise. Reserve xhigh for exceptional complexity.
<!-- dev-agent-team:end -->

## Фоновые задачи в Windows

Для фоновых задач из Codex выбирай `pythonw.exe` в том же окружении, где выполняется скрипт. Для задач приложения используй `.venv/Scripts/pythonw.exe`, для задач окружения vision — `data/nsfw-vision/venv/Scripts/pythonw.exe`. Сохраняй перенаправление журналов. При запуске из PowerShell дождись завершения через пайп и проверь `$LASTEXITCODE`.

```powershell
& $py -B $script 2>&1 | ForEach-Object { $_.ToString() }
if ($LASTEXITCODE -ne 0) { throw "Python exited with $LASTEXITCODE" }
```

Для MCP и хуков сохраняй раздельные stdout и stderr. Для дочерних процессов через `subprocess` используй `creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)`. Для интерактивных команд с вводом и остановкой через Ctrl+C оставляй консольный Python.

## Toinex · проверка проекта

Для Figures Hub сохраняй фактическую привязку к библиотеке и обработчикам на ПК, включая штатные права управления и импорт VK. При изменении загрузки измеряй холодное и повторное открытие на сопоставимой по размеру библиотеке, фиксируй время до первых карточек и готовности к работе, число запросов и объём данных. Сравни локальный и реальный маршрут через VPS. Имитацию задержки отмечай отдельно. Не запускай платную обработку и рассылки для теста.

При изменениях доступа, WebUI или поставки применяй общий стандарт Toinex. В рабочем пространстве владельца он находится в `News Hub/docs/superpowers/specs/toinex-standard.md` от корня Codex Projects. Если стандарт недоступен, укажи это. Перед сдачей проверь затронутые сценарии текущей сборки и укажи непроверенное.

## Figures Hub · выпуск на домен

Для завершённых доработок Figures Hub координатор по умолчанию публикует проверенные изменения кода и тестов в публичном репозитории TOIFLMSC/figures-hub, создаёт PR, если его ещё нет, запускает CI, проводит независимое ревью и тестирование, устраняет замечания и проверяет итоговый коммит. После успешных проверок и CI влить PR и сразу выпустить проверенную версию без повторного запроса на деплой. Обновить затронутые рабочие обработчики на ПК и сайт anime-figures.toinex.com, выполнить необходимые перезапуски и проверить работу после выпуска. Если владелец ограничил задачу подготовкой, есть блокирующее замечание, не прошла проверка или требуется новое согласование вне действующей схемы, не переключать затронутую службу и сообщить причину.

Следовать инструкции docs/fh-release.md из figure-lab/mvp. Сверять реально работающую сборку, согласованный состав, SHA-256 пакета, клиент после входа и откат. Сохранять PIN, семь прав и данные. Не применять исторические stage.py, каталоги candidate и переход на прежний просмотр.
