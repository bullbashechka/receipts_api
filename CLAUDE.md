# CLAUDE.md

## О проекте
Receipts API — бэкенд на FastAPI для учёта кассовых чеков ККМ и накладных З-2 (Казахстан). Пользователь вводит документы вручную через `/documents`: поля шапки и строки, у каждого значения уверенность и источник, статусы, журнал правок. По проверенным чекам считается сводка расходов по категориям. Есть автоматические проверки (арифметика, НДС, контрольный разряд БИН, прописью, дубликаты), подтверждение, реестр с поиском и фильтрами и выгрузка в Excel. Распознавания по фото пока нет.

Проект переделывается в систему распознавания чеков ККМ и накладных З-2 (Казахстан): документы приходят через веб-приложение и Telegram-бота, результат выгружается в Excel. Целевое ТЗ лежит в `PRD.md`, план работ в `TASKS.md`. Этапы 1 (модель документов и ручной ввод) и 2 (проверки, подтверждение, реестр, статистика, Excel) выполнены. Этот файл описывает текущий код.

## Стек
- Python 3.12 (Dockerfile)
- FastAPI 0.141.1 (`fastapi[standard-no-fastapi-cloud-cli]`), Pydantic 2.13.5, uvicorn (запуск в Docker)
- PostgreSQL 16 + psycopg 3.3.5 (`psycopg_pool`). ORM нет, только сырой SQL
- Alembic 1.20.0 (через SQLAlchemy, драйвер psycopg указан явно в `migrations/env.py`): миграции написаны вручную через `op.execute`, `target_metadata = None`, autogenerate не работает
- Redis 7, клиент redis 8.1.0 (`redis.asyncio`): подключён только модулем `cache.py` (кэш разбора), который сейчас не вызывается ни одним роутом. Очередь и лимиты появятся на этапах 3 и 7
- Авторизация: PyJWT 2.15.1 (HS256), argon2-cffi 25.1.0
- Excel: openpyxl 3.1.5 (и его et-xmlfile). В оба lock-файла они внесены вручную, с хэшами из PyPI, потому что `lock.sh` требует Docker: где Docker есть, перегенерировать `./scripts/lock.sh` и убедиться, что результат совпал. У openpyxl нет описаний типов, в `mypy.ini` для него `ignore_missing_imports`.
- LLM: OpenAI Chat Completions через `httpx.AsyncClient`, модель `gpt-4o-mini` (config.py). Код `llm.py` лежит до этапа 4 и ни к одному роуту не подключён
- `tzdata` в `requirements.in`: в `python:3.12-slim` нет системной базы часовых поясов, без неё `zoneinfo` не находит ни одного пояса (а старые базы считают Алматы UTC+6, а не UTC+5)
- Dev: pytest 9.1.1, pytest-env 1.7.1, ruff 0.17.0, mypy 2.3.1, httpx2 (его использует `TestClient` из Starlette; в коде проекта не импортируется, не удалять)
- Зависимости: прямые лежат в `requirements.in` и `requirements-dev.in`. `requirements.txt` и `requirements-dev.txt` — lock-файлы от `pip-compile` со всеми транзитивными версиями и хэшами, руками не правятся. Пересборка: `./scripts/lock.sh` (внутри `python:3.12-slim`, нужен Docker). Lock собран под Linux, пакетов только для Windows (`colorama`) в нём нет.

## Команды
```bash
python -m venv .venv            # активация: .venv\Scripts\activate (Windows) / source .venv/bin/activate
pip install -r requirements-dev.txt   # lock с хэшами, уже включает зависимости приложения
cp .env.example .env            # заполнить POSTGRES_PASSWORD, REDIS_PASSWORD, JWT_SECRET (openssl rand -hex 32); OPENAI_API_KEY пока не нужен

docker compose up -d db cache_redis        # Postgres :5432 и Redis :6379 с паролями, только на 127.0.0.1
docker compose up -d test_db test_redis    # для pytest: Postgres :5433 (в памяти), Redis :6380 (без пароля)
alembic upgrade head
fastapi dev api.py              # http://localhost:8000, Swagger на /docs
python manage.py vat-rates list|add|close   # справочник ставок НДС (в Docker: docker compose exec api python manage.py ...)

docker compose up -d --build    # всё в Docker; контейнер api при каждом старте выполняет alembic upgrade head

# Проверки (CI на GitHub нет, всё запускается локально)
./scripts/check.sh              # всё: lock, ruff format, ruff check, mypy, pytest, pip-audit, gitleaks
./scripts/check.sh --fast       # только ruff, mypy и pytest (во время работы)
pytest                          # можно из любого каталога
./scripts/lock.sh               # пересобрать lock после правки requirements*.in
git config core.hooksPath .githooks   # один раз в клоне: pre-push запускает check.sh при пуше в main
```
Отдельного шага сборки нет, собирается только Docker-образ.

## Проверки перед main
GitHub Actions удалены: CI/CD только локальный. Перед каждым пушем в `main` и перед слиянием пулл-реквеста в `main` запускается `./scripts/check.sh` (полный, без `--fast`), результат сообщается пользователю. Хук `.githooks/pre-push` делает это сам при `git push` в `main`, но слияние кнопкой на GitHub его обходит: тогда скрипт запускается на ветке вручную до слияния. Скрипту нужны Docker (`test_db`, `test_redis`, `lock.sh`, `audit.sh`) и `gitleaks` (`brew install gitleaks`). Проверка обратимости миграций (`alembic downgrade base`) из CI не перенесена: живых данных нет, откат миграций сейчас не нужен.

## Структура (плоская, без пакета, роуты и тесты в подкаталогах)
- `api.py`: приложение FastAPI. `setup_logging`, `lifespan` (открывает пул БД, закрывает LLM-клиент и Redis), `RequestContextMiddleware`, подключение роутеров.
- `deps.py`: синглтоны `pool`, `hasher`, `llm_client`, `DUMMY_PASSWORD_HASH` и зависимость `get_current_user_id` (она же кладёт `user_id` в контекст логов). Роутеры берут общие объекты отсюда.
- `routers/`: `auth.py` (register, login, refresh, logout, `/me`), `categories.py`, `documents.py` (create, list (реестр), stats, get, audit, patch, delete, confirm, unconfirm; общая зависимость `registry_filters`), `exports.py` (`/documents/{id}/export.xlsx`, `/exports/registry.xlsx`), `vat_rates.py` (`GET /vat-rates`), `system.py` (`/ping`).
- `documents.py`: домен документов без SQL и HTTP. Схемы полей чека и З-2 (`ReceiptFields`, `ReceiptLine`, `Z2Fields`, `Z2Line`, все поля необязательны, `extra="forbid"`), типы с ограничениями (`Money`, `Quantity`, `Bin`, `Text`, `Moment`), `REQUIRED_HEADER`/`REQUIRED_LINE` (их читают проверки и подтверждение), названия полей `HEADER_LABELS`/`LINE_LABELS` (сообщения проверок и Excel), `Status`, `STATUS_NAMES`, `TRANSITIONS`, `registry_columns`, сборка и разворот полей (`new_fields`, `new_line_record`, `expand_header`, `expand_line`), разбор тела PATCH (`parse_patch`) и план изменений с записями журнала (`plan_patch`), `active_vat_rates`, исключения `DocumentNotFoundError`, `StatusConflictError`, `PatchError`.
- `amounts.py`: `normalize_money`, `bin_is_valid` (контрольный разряд БИН/ИИН, два набора весов), `format_money` (неразрывные пробелы), `format_date`, `format_datetime` в `APP_TZ`. Чистые функции.
- `words.py`: `parse_words` разбирает числа прописью по-русски и по-казахски (с «тенге/теңге/тиын» или без); строгий порядок слов, иначе `WordsParseError`.
- `checks.py`: движок проверок без SQL. `Snapshot` (типизированные значения шапки и строк), `CheckContext` (ставки НДС, сегодняшняя дата, номера похожих документов), `CHECKS` (список проверок по типам), `run_checks`, `missing_required`, `count_doubtful`. Новая проверка это функция `check_*` в `CHECKS`.
- `derive.py`: значения, которые система вычисляет сама (источник `computed`): итог чека (уверенность 0,5), итоги З-2, ставка НДС строки З-2, `prices_include_vat`. Вычисляется только пустое или уже вычисленное.
- `review.py`: единственное место, где SQL встречается с проверками. `recheck_document` (derive, проверки, запись `document_checks` и `warnings_count`, без подъёма `version`), `verify_document` (подтверждение, исключения `MissingFieldsError` и `WarningsNotAcknowledgedError`), `recheck_dependents` (дубликаты), `recheck_waiting_documents` (после смены справочника НДС).
- `stats.py`: `allocate_discount` и `aggregate_expenses` для сводки трат (скидка на чек раскладывается по строкам, чек без строк идёт в «Без категории»).
- `excel.py`: сборка файлов openpyxl (`document_workbook`, `registry_workbook`, `document_file_name`, `content_disposition`), без SQL.
- `manage.py`: команды управления, сейчас `vat-rates list|add|close` (`main(argv) -> int`); `add` и `close` в той же транзакции пересчитывают проверки документов «на проверке».
- `middleware.py`: `RequestContextMiddleware` (чистый ASGI): `X-Request-ID`, одна запись лога на запрос, перехват необработанных исключений с ответом 500 и кодом запроса.
- `logging_setup.py`: JSON-логи, маскирование секретов, контекст логов (`log_context`, `bind_log_context`). Не импортирует `config`, поэтому годится для всех сервисов и для миграций.
- `db.py`: все SQL-функции. Принимают явный `psycopg.Connection` и возвращают Pydantic-модели. Документы: `save_document`, `fetch_document(s)`, `lock_document`, `fetch_line_states`, `apply_patch`, `delete_document`, `transition_status`, `fetch_document_stats`, `save_audit`, `fetch_audit`; ставки: `fetch_vat_rates`, `save_vat_rate`, `close_vat_rate`; проверки: `replace_checks`, `save_derived`, `fetch_duplicate_ids`, `fetch_dependent_ids`; реестр: `RegistryFilter`, `fetch_documents` (фильтры, поиск, сортировка).
- `models.py`: Pydantic-схемы запросов и ответов (`ReceiptDocumentIn`/`Z2DocumentIn` с дискриминатором `type`, `DocumentPatch`, `DocumentOut`, `LineOut`, `FieldValueOut`, `AuditEntryOut`, `VatRateOut`, `Stat`, `ConfirmIn`, `RegistryOut`, `CheckOut`). `ReceiptIn` и `ItemIn` остались только ради `llm.py` и `cache.py` до этапа 4.
- `security.py`: выпуск и проверка JWT, генерация refresh-токена, его SHA-256-хэш.
- `llm.py`: `LLMClient` (OpenAI), `SYSTEM_PROMPT`, исключения `ReceiptParseError` и `LLMServiceError`. Роутов, которые его вызывают, нет, тестов тоже: этап 4 перепишет его.
- `cache.py`: Redis-кэш разбора. Ключ `parse:<sha256(текст + список категорий)>`, TTL 24 ч. Не вызывается, как и `llm.py`.
- `config.py`: `load_dotenv()`, проверка конфигурации (`validate_env`, при ошибке `sys.exit` с русским текстом), переменные окружения и константы (время жизни токенов, таймаут и модель OpenAI, `APP_TIMEZONE` и `APP_TZ`).
- `migrations/versions/`: 12 линейных миграций, head — `9c2e4a7b1d35` (`3f6b9a1d8c47` добавляет `document_checks.details`, `9c2e4a7b1d35` триграммный индекс по БИН контрагента). `a41f7c9d2b86` создаёт таблицы документов и `vat_rates`, `7be2d05c91fa` переносит в них чеки и удаляет `receipts` и `items`.
- `tests/`: 312 тестов с параметрами (прогон около минуты) через `TestClient` против реальных Postgres и Redis. Файл на ресурс (`test_auth.py`, `test_categories.py`, `test_documents.py`, `test_documents_patch.py`, `test_documents_delete.py`, `test_documents_stats.py`, `test_document_statuses.py`, `test_document_checks.py`, `test_document_confirm.py`, `test_documents_registry.py`, `test_exports.py`, `test_vat_rates.py`, `test_system.py`) плюс `test_config.py` (запуск с плохим `JWT_SECRET` и `CONFIDENCE_THRESHOLD`, `.env.example`), `test_logging.py` и юнит-тесты чистой логики `test_amounts.py` и `test_words.py`. Общие фикстуры в `tests/conftest.py`: `client`, `sql` (прямой запрос в тестовую базу), `make_document`, `make_category`, `create_user_and_return_auth`.
- `scripts/`: `check.sh` (все проверки перед main), `lock.sh` (сборка lock-файлов), `audit.sh` (pip-audit), `bench_registry.py` (замер реестра на 100 000 документов, запускать с `--confirm` только на тестовой базе).
- `.githooks/pre-push`: запускает `scripts/check.sh` при пуше в `main` (включается `git config core.hooksPath .githooks`).
- `.gitleaksignore` и `pip-audit-ignore.txt`: списки исключений для gitleaks и pip-audit.
- `README.md`, `README.ru.md`: документация на английском и русском с одинаковой структурой.

## Архитектура и поток данных
Путь запроса: `RequestContextMiddleware` → роут в `routers/*.py` → валидация в `models.py` → функция из `db.py` на соединении из пула → Pydantic-модель ответа. Отдельного сервисного слоя нет. Логика распределена между роутами, SQL и вычисляемыми полями моделей.

Транзакции: каждый роут работает внутри `with pool.connection() as conn:`. При выходе из блока `psycopg_pool` делает commit, а при исключении — rollback. На этом построен PATCH: ошибка FK по категории откатывает всё редактирование документа, вместе со строками и записями журнала.

Основной сценарий:
1. `POST /auth/register`: argon2-хэш пароля, INSERT в users, ответ 201 `{id, email}`. Повторный email даёт 409.
2. `POST /auth/login`: ровно одна проверка argon2 (для неизвестного email пароль сверяется с `DUMMY_PASSWORD_HASH`, ответ 401 одинаковый), затем выдача access JWT (15 мин, `sub` = user_id) и refresh-токена (`secrets.token_urlsafe(32)`, живёт 30 дней). В `refresh_tokens` хранится только SHA-256 токена.
3. Защищённые роуты получают user_id через `Depends(get_current_user_id)` (HTTPBearer). Каждый SQL по документам фильтрует по `user_id`.
4. `POST /documents {type, fields, lines}`: тип `receipt` или `z2` выбирает дискриминатор в `models.py`, схема полей из `documents.py` проверяет значения. Документ создаётся со статусом `needs_review`, источником `manual`, уверенностью 1,0 и источником значений `user` (недостающее количество чека и номер строки З-2 заполняются сами с источником `computed`). `save_document` пишет `fields` (JSONB `{код: {value, confidence, source}}`), колонки реестра из `registry_columns` и строки в `document_lines`. Запись «создан» в `document_audit` идёт в той же транзакции. Затем `review.recheck_document` (значения `derive.py` и проверки `checks.py`) или при `confirm=true` `review.verify_document`: нарушение правил (422 или 409) откатывает транзакцию, и документ не создаётся.
5. `GET /documents/{id}` разворачивает все коды типа (пустые с `null`), строки идут вторым запросом. `GET /documents` это реестр: фильтры `type`, `status` (повторяемый), `source`, `date_from`/`date_to` (включительно, по `doc_date`), `counterparty` (12 цифр это точный БИН), `q` (UNION запросов по колонкам, `%`/`_` экранируются), `has_warnings`, `ids`, `sort`, limit 1–100, offset. Строки и проверки страницы читаются запросами `ANY(%s)`, затем `count` и `verified_count` (те же фильтры без статуса: сколько уйдёт в Excel). `GET /documents/{id}/audit` отдаёт журнал владельца.
6. `PATCH /documents/{id} {version, fields?, lines?}`: `lock_document` (`SELECT … FOR UPDATE`), затем 409 на устаревшую `version`, 409 на статус не `needs_review`, `parse_patch` (схема по типу из базы, ошибки как 422 с путём `body.fields.<код>` / `body.lines.<i>.<код>`), `plan_patch` (что меняется и какие записи журнала нужны), `apply_patch` и `save_audit` по записи на изменение. Запрос без реальных изменений ничего не пишет и не поднимает `version`. После изменения идут `recheck_document` и `recheck_dependents`. Вычисляемое (`computed`) поле, присланное в `fields`, закрепляется как `user` (запись в журнале с `details.accepted_computed`), а `computed`-значение строки, которого клиент не прислал, не стирается. `DELETE` блокирует строку, пишет в журнал «удалён» со снимком (`DocumentOut.snapshot()`) и удаляет. `POST /documents/{id}/unconfirm` и любая будущая смена статуса идут через `db.transition_status`, один условный `UPDATE … WHERE status = ANY(…)` с подъёмом `version`. `GET /documents/stats` суммирует `amount` строк чеков по категориям, начало периода входит, конец нет, по умолчанию только статус `verified`. Скидка на весь чек раскладывается по строкам пропорционально, а чек без строк идёт в «Без категории» (`stats.py`).
7. `POST /auth/refresh`: refresh-токен одноразовый (`DELETE … RETURNING`), взамен выдаётся новая пара (ротация). `POST /auth/logout` удаляет refresh-токен и всегда отвечает 204.
8. Прочее: `GET /me`, `GET /ping`, `GET /categories` (без авторизации), `POST /categories` (доступен любому авторизованному пользователю, категории общие для всех), `GET /vat-rates` (без авторизации; менять ставки можно только через `manage.py`).
9. Проверки и вычисляемые значения. `review.recheck_document` в транзакции изменения читает документ под `FOR UPDATE`, вычисляет `computed`-значения (`save_derived`: без подъёма `version` и без журнала), прогоняет проверки и пишет `document_checks` и `warnings_count` (непройденные проверки плюс поля с уверенностью ниже `CONFIDENCE_THRESHOLD`). Документ `verified` пропускается: его проверки заморожены до `unconfirm`. Замечание `DUPLICATE` получает только более поздний документ; `recheck_dependents` после изменения и удаления пересчитывает тех, у кого оно зависит от этого документа.
10. `POST /documents/{id}/confirm {version, acknowledged_warnings}`: `lock_document`, версия и статус, затем `review.verify_document`: свежий пересчёт, 422 (`MissingFieldsError`, `loc` называет поле) при незаполненных обязательных, 409 (`WarningsNotAcknowledgedError`, `detail.warnings` со всеми текущими замечаниями), если принятые коды не покрывают непройденные проверки. При 409 роут выходит из транзакции без исключения, чтобы свежие проверки сохранились. Затем `transition_status` и запись `confirmed` с принятыми замечаниями. `unconfirm` пересчитывает проверки.
11. Excel (`routers/exports.py`, `excel.py`): `GET /documents/{id}/export.xlsx` и `GET /exports/registry.xlsx`, только `verified`. Реестр берёт фильтры реестра без `status`, лимит `EXPORT_LIMIT` = 5000, пусто или больше лимита даёт 422, лист «Сведения» объясняет невыгруженное. Текст пишется как строка (защита от формул), управляющие символы убираются.

Модель данных (по миграциям):
- `users(id, email UNIQUE varchar(100), password_hash, created_at)` плюс уникальный индекс `users_email_lower_key` по `lower(email)`
- `documents(id bigserial, user_id FK→users CASCADE (fk_documents_users), type receipt|z2|unknown, status uploaded|processing|needs_review|verified|failed, source web|telegram|manual, sha256, …, fields jsonb, doc_number, doc_date, issued_at, counterparty_name, counterparty_bin, fiscal_sign, total numeric(15,2), vat_total, warnings_count, version, …, confirmed_at, confirmed_by)`. Колонки реестра (`doc_number` … `vat_total`) считаются из `fields` функцией `registry_columns` при каждой записи и отдельно не правятся. Уникальный частичный индекс `(user_id, sha256)`, триграммные индексы (`pg_trgm`) на названии контрагента, номере и названии строки.
- `document_lines(id bigserial, document_id FK→documents CASCADE, position, line_no, name, nomenclature_number, unit, qty_to_release, quantity numeric(15,3) > 0, price/amount/discount/vat_amount numeric(15,2) ≥ 0, vat_rate FK→vat_rates, category_id FK→categories, confidence jsonb, sources jsonb)`. Строки чека и З-2 лежат вместе, графа 6 З-2 это `quantity`, графа 8 это `amount` (названия граф только в API, `CODE_TO_COLUMN`). `(document_id, position)` уникально, но `DEFERRABLE INITIALLY DEFERRED`: при правке строки можно менять местами.
- `document_pages`: пуста до этапов 3–4.
- `document_checks(id, document_id FK→documents CASCADE, code, result passed|failed|skipped, message, fields jsonb, details jsonb, created_at)`: по строке на проверку, `UNIQUE(document_id, code)`, пересчитывается целиком. `details.document_ids` у `DUPLICATE` (по нему ищутся зависимые документы, индекс gin).
- `document_audit(id, owner_id FK→users CASCADE, document_id bigint БЕЗ внешнего ключа, actor user|system, action, field_path, old_value, new_value, details jsonb, request_id, created_at)`: журнал только дополняется и переживает удалённый документ.
- `vat_rates(code PK, name, percent, valid_from, valid_to)`: границы включительно, пустая граница значит «без ограничения». Пять ставок добавляет миграция `a41f7c9d2b86`.
- `categories(id, name UNIQUE)`: общие для всех пользователей, 16 русских названий добавлены миграцией `27784ec9cde1`.
- `refresh_tokens(id, user_id FK→users CASCADE, token_hash UNIQUE, expires_at)`

## Переменные окружения
- `DATABASE_URL`: обязательна. Postgres для приложения и для alembic (`migrations/env.py`, он читает её сам и не импортирует `config`).
- `JWT_SECRET`: обязательна, ключ подписи HS256, не короче 32 символов. Пустой или короткий ключ завершает запуск.
- `REDIS_URL`: обязательна. Ошибки Redis во время работы не роняют запрос, но пишутся в лог предупреждением.
- `OPENAI_API_KEY`: необязательна и сейчас нигде не используется (разбор текста удалён, распознавание на этапе 4).
- `APP_TIMEZONE`: необязательна, по умолчанию `Asia/Almaty`. Часовой пояс, в котором читаются дата и время без смещения. Неизвестное название завершает запуск. В тестах её задаёт `pytest.ini`.
- `LOG_LEVEL`: необязательна, по умолчанию `INFO`. Неизвестное значение завершает запуск.
- `CONFIDENCE_THRESHOLD`: необязательна, по умолчанию 0,8, число больше 0 и не больше 1, иначе запуск завершается. Поле с уверенностью ниже порога считается сомнительным и входит в `warnings_count`.
- `POSTGRES_PASSWORD`, `REDIS_PASSWORD`: читает только docker compose (пароли контейнеров `db` и `cache_redis`), в `.env` они подставляются в `DATABASE_URL` и `REDIS_URL`. Приложение их не читает.
- Остальные переменные из `.env.example` (S3, luna6, Telegram, метрики, резервные копии и т. д.) нужны на следующих этапах, код их пока не читает.
- `config.py` собирает все проблемы конфигурации сразу и завершает процесс сообщением на русском без значений секретов. Сообщение появляется при любом импорте `config`: при запуске, в pytest.
- docker-compose подставляет для сервиса api свои `DATABASE_URL` и `REDIS_URL` (адреса контейнеров, пароли из `.env`). В тестах `DATABASE_URL` и `REDIS_URL` задаёт `pytest.ini` через pytest-env, а `JWT_SECRET` каждый раз генерирует `tests/conftest.py` до импорта `config`.

## Соглашения в коде
- Схемы: `*In` для входа, `*Out` для выхода, `*Base`, `*Patch`. Входные модели объявлены с `extra="forbid"` и `str_strip_whitespace=True`. Схемы полей документов (`documents.py`) тоже `extra="forbid"`, но все поля у них необязательны.
- Функции БД называются по схеме глагол_сущность (`save_*`, `fetch_*`, `patch_*`, `delete_*`, `pop_*`). Первый аргумент — `conn`, вызываются с именованными аргументами.
- SQL пишется вручную с плейсхолдерами `%s`, где нужно — с `row_factory=dict_row`. Списки загружаются двумя запросами (`ANY(%s)`), без N+1.
- Роуты синхронные (`def`, выполняются в threadpool). Асинхронных роутов сейчас нет (появятся на этапе 4 вместе с LLM, Redis и OCR). Синхронный код из async вызывается через `run_in_threadpool`.
- Ошибки: `HTTPException` с `detail` на русском, `raise … from None`. Ошибки psycopg переводятся в HTTP по классу: `UniqueViolation` → 409, `ForeignKeyViolation` → 400 или 401 в зависимости от имени constraint (`fk_documents_users` → 401, `fk_document_lines_categories` и `fk_document_lines_vat_rates` → 400, остальное пробрасывается). Тело PATCH проверяется вручную в `parse_patch`, ошибки поднимаются как `RequestValidationError`. Сообщение о недоступном действии: `Действие недоступно в статусе <название>` без кавычек. Свои исключения имеют docstring на русском. Коды ошибок перечислены в `responses=` у роутов.
- Деньги хранятся как `Decimal` / `NUMERIC(15,2)`, количества как `NUMERIC(15,3)`, время как `TIMESTAMPTZ`. Время чека без пояса читается в `APP_TZ`, с поясом переводится в него (тип `Moment`). Границы периода в `/documents/stats` обязаны быть с поясом (`AwareDatetime`), иначе 422.
- Изменение документа и запись в `document_audit` делаются в одной транзакции (`save_audit` принимает то же `conn`). Любое изменение документа, в том числе смена статуса, поднимает `version`.
- Типы аннотированы везде: `X | None`, `Annotated[int, Depends(...)]`.
- Тесты — функции pytest, `parametrize` с `ids`, маркер `no_auth`. Внешние сервисы будут подменяться через `monkeypatch` на синглтонах из `deps.py` (сейчас роуты внешних сервисов не вызывают). Подмена для проверки числа вызовов argon2 — обёртка вокруг `routers.auth.hasher`.
- Логи: `logging.getLogger(__name__)`, поля §9.2 передаются через `extra={...}` (`stage`, `external_service`, `duration_ms` и т. д.). `request_id` и `user_id` в записи попадают из контекста сами, дополнить контекст можно через `bind_log_context(document_id=...)`. Не-спецификационные ключи в `extra` в лог не попадают.
- Каждая фича приходит вместе с тестами и обновлением обоих README.

## Изучение кода
Для нетривиального поиска по репозиторию используй `/code-scout`: широкое чтение кода передаётся дешёвому субагенту-разведчику, и содержимое ненужных файлов не попадает в контекст основного агента. Если нужен один известный файл или узкий поиск, читай напрямую.

## Разработка через тесты (TDD)
Новая функциональность и исправления ошибок пишутся по циклу «красный → зелёный → рефакторинг». Код без падающего перед ним теста не пишем.

1. **Красный.** Сначала тест, который описывает поведение через публичный интерфейс: HTTP-запрос через `TestClient` (код ответа, тело, `detail`), функцию из `db.py` или `config`/`logging_setup`. Запустить его (`pytest tests/test_x.py::test_name`) и убедиться, что он падает по ожидаемой причине: нет роута (404/405), неверный код, не то поле. Падение из-за опечатки, импорта или незапущенных `test_db`/`test_redis` не считается красным шагом.
2. **Зелёный.** Минимальный код, после которого тест проходит. Не добавлять поведение, которого не требует ни один тест.
3. **Рефакторинг.** Убрать дублирование и привести к соглашениям проекта при зелёных тестах. Затем `./scripts/check.sh --fast`, а перед пушем в `main` полный `./scripts/check.sh`.

Правила:
- Один цикл — одно поведение. Большую задачу из `TASKS.md` разбивать на маленькие шаги: сначала успешный сценарий, затем ошибки (401, 404 чужого ресурса, 409, 422, 400 по FK), затем граничные значения.
- Ошибка из баг-репорта сначала воспроизводится тестом, который падает на текущем коде, и только потом чинится. Тест остаётся как регрессионный.
- Тест кладётся в файл своего ресурса (`tests/test_<ресурс>.py`), общие фикстуры — в `tests/conftest.py`. Варианты одного правила оформляются через `parametrize` с `ids`.
- Тесты идут против настоящих Postgres и Redis. Подменяются только внешние сервисы (OpenAI, а дальше OCR, S3, Telegram) через `monkeypatch` на синглтоне из `deps.py`. Сеть в тестах не используется.
- Изоляция чужих данных проверяется явно: для каждого роута с `user_id` есть тест, где второй пользователь получает 404, а не чужой объект.

Какие тесты писать (тесты должны приносить больше пользы, чем стоят поддержки и времени прогона):
- Основа — интеграционные тесты бэкенда: HTTP через `TestClient` против настоящих Postgres и Redis. Правило схемы, лимит или нормализация значения проверяются через роут (`test_create_rejects_invalid`, `test_create_receipt`), а не отдельным юнит-тестом схемы.
- Сквозные сценарии (несколько запросов подряд) — только короткие и только для критического: регистрация → вход → `/me`, ротация refresh-токена, секреты не попадают в логи.
- Юнит-тесты — совсем минимум: только чистая логика, которую через API не достать или достать слишком дорого (маскирование секретов, таблица переходов статусов, выбор ставки НДС на дату). Один-два граничных случая, не перебор.
- Не пишем: проверку того, что уже гарантирует FastAPI или Pydantic (422 на не-число в пути, `limit=0`, пустые заголовки), 401 для каждого роута отдельно (для этого один `test_no_token` в `test_auth.py`, новый защищённый роут добавляется туда), 404 на несуществующий id, если уже есть 404 на чужой документ, прямые проверки CHECK-ограничений таблиц, тесты разовых миграций данных (живых данных нет, см. память), повтор одного правила для каждого поля и каждого статуса (хватает одного представителя).
- Тесты проверяют поведение, а не реализацию: не завязываться на текст SQL, порядок внутренних вызовов или приватные функции, если это не часть требования (как число вызовов argon2 при логине).
- Существующие тесты не правятся, чтобы стать зелёными. Если тест мешает, значит меняется требование: это нужно сказать явно и поправить тест отдельным шагом.

## Подводные камни
- Перед каждым тестом выполняется `TRUNCATE documents, document_audit, categories, users … CASCADE` и `flushdb` в Redis. `vat_rates` не чистится: тесты, которые добавляют или закрывают ставки, сами возвращают справочник (фикстура в `tests/test_vat_rates.py`). Целевая БД берётся из `DATABASE_URL` в `pytest.ini` (localhost:5433, `receipts_test`), Redis — localhost:6380. Для тестов должны быть запущены `test_db` и `test_redis`.
- Тесты можно запускать из любого каталога: conftest берёт `alembic.ini` по абсолютному пути, а `pytest.ini` задаёт `testpaths = tests` и `pythonpath = .`.
- `docker compose` читает `.env` целиком: без `POSTGRES_PASSWORD` и `REDIS_PASSWORD` не стартует ни одна команда, даже `docker compose up -d test_db`.
- Postgres запоминает пароль при первом создании тома `db_data`. Смена `POSTGRES_PASSWORD` в `.env` у существующей базы не действует: нужен `docker compose down -v` (данные удалятся) или `ALTER USER`. Тестовая база в tmpfs этой проблемы не имеет.
- Диск виртуальной машины Docker Desktop может быть заполнен: тогда Postgres падает с `No space left on device`. `test_db` и `test_redis` диск не используют.
- `import config` без `DATABASE_URL` или `REDIS_URL`, с коротким `JWT_SECRET` или неверным `LOG_LEVEL` завершает процесс через `sys.exit` (код 1, без трассировки). Alembic требует только `DATABASE_URL`.
- Порядок роутов важен: в `routers/documents.py` `/documents/stats` объявлен раньше `/documents/{document_id}`. Если поменять их местами, `stats` будет принят за id. FastAPI 0.141 оборачивает включённые роутеры в `_IncludedRouter`, поэтому порядок смотрят в `router.routes` самого роутера, а не в `app.routes`.
- Миграция `26aa9077aaa2` выполняет `TRUNCATE receipts … CASCADE`: на базе с данными она сотрёт чеки и позиции. Затрагивает только накат с версии без `user_id` в чеках.
- Миграция `7be2d05c91fa` переносит `receipts` и `items` в документы с теми же `id` (и сдвигает последовательности), поэтому `downgrade` возвращает старые данные точь-в-точь. Чек без итога становится `needs_review`, остальные `verified`. `created_at` перенесённого документа равен дате чека, чтобы порядок списка не изменился. `downgrade` бросает `RuntimeError` с номерами документов и ничего не меняет, если чек ручного ввода не помещается в старые таблицы (нет даты, у строки нет названия или суммы больше нуля, число не влезает в `NUMERIC(10,2)`). Накладные З-2 и загруженные документы он оставляет в `documents`, а перенесённые документы и их записи журнала удаляет. Миграция не импортирует код приложения и читает `APP_TIMEZONE` из окружения сама.
- Миграция `62c485ef5f79` приводит email к нижнему регистру Python-методом `.lower()` (так делает и приложение) и создаёт индекс `users_email_lower_key`. Если есть аккаунты, различающиеся только регистром, она бросает `RuntimeError` с номерами аккаунтов (без почты) и ничего не меняет: объединять их должен человек. `downgrade` удаляет индекс, прежний регистр не возвращает.
- Миграции пишутся вручную на SQL, ORM-моделей нет. Отдельных тестов на миграции нет: `conftest.py` накатывает `alembic upgrade head` на тестовую базу перед прогоном, этого достаточно, пока нет живых данных. Когда появятся данные, которые нужно сохранить, миграцию с переносом данных снова проверять тестом внутри откатываемой транзакции через `Operations.context`.
- `DataError` в роутах не перехватывается, поэтому схемы в `documents.py` повторяют колонки: деньги до 9 999 999 999 999,99 с двумя знаками, количества с тремя, годы 1900–2100, в тексте нет NUL и одиночных суррогатов (Postgres не принимает их в text и JSONB). Меняя колонку, меняйте и тип в схеме. БИН проверяется на 12 цифр, а контрольный разряд ловит проверка `BIN_CHECKSUM`: это замечание, а не причина отказать.
- `apply_patch`, `delete_document` и `fetch_line_states` не фильтруют по `user_id`: владельца заранее проверяет `lock_document` (`SELECT … FOR UPDATE`) в той же транзакции. Вызывать их без него нельзя.
- Журнал и версия: запись в `document_audit` не имеет внешнего ключа на `documents`, поэтому `DELETE FROM documents` её не трогает, а `TRUNCATE users … CASCADE` убирает её по `owner_id`. Путь поля в журнале: `fields.<код>`, `lines[<позиция с 1>].<код>`, `lines.order`; коды те же, что в API (`qty_released`, а не `quantity`).
- Тесты на гонки (`test_simultaneous_edits_…`, `test_of_two_competing_actions_…`) запускают два потока через `ThreadPoolExecutor` на общем `client` и проходили стабильно при многократном повторе. Если такой тест начнёт мигать, сначала проверьте блокировки в приложении (`FOR UPDATE`, условный `UPDATE`).
- Logout не отзывает access-токен. Просроченные refresh-токены из таблицы не удаляются.
- Контекст логов (`logging_setup.log_context`) — изменяемый словарь в `ContextVar`: код в потоках пула дополняет тот же словарь, поэтому `user_id` виден middleware. Заменять его на отдельные `ContextVar`-значения нельзя: изменения из потока не вернутся.
- Логи: `setup_logging` отключает `uvicorn.access` (запрос пишет middleware), сбрасывает обработчики `uvicorn` и ставит `httpx`, `httpx2`, `httpcore`, `sqlalchemy.engine` на WARNING (в адресах Telegram токен бота, в SQL параметры). Email, пароли и токены в логи не пишем: маскирование в `mask_secrets` лишь вторая линия защиты.
- `migrations/env.py` вызывает `setup_logging` вместо `fileConfig` из `alembic.ini`: `fileConfig` отключает уже созданные логгеры приложения. Секция `[loggers]` в `alembic.ini` больше не действует.
- CORS в коде нет.
- Кэш разбора (`cache.py`) не привязан к пользователю: ключ строится только из текста и списка категорий. Сейчас он не используется, этап 4 заменит ключ на `parse:<тип>:<sha256(…)>`.
- URL OpenAI захардкожен в `LLMClient.URL`, модель задана в `config.py`. OCR и загрузки файлов в проекте нет.
- Чеки возврата не поддерживаются: сумма вернувшегося чека добавится к расходам. Скидка на весь чек (`discount` в шапке) раскладывается по категориям только в сводке трат, а в Excel остаётся как на бумаге.
- `httpx` используется в `llm.py` и указан в `requirements.in` явно. `httpx2` — зависимость `TestClient` из Starlette (без него предупреждение об устаревании), хотя PRD §8 называет его неиспользуемым.
- Тестовый `JWT_SECRET` когда-то был закоммичен в `pytest.ini` и `.github/workflows/ci.yml` (файла больше нет) и остался в истории git: три находки gitleaks внесены в `.gitleaksignore`. Этот ключ нельзя использовать на настоящих серверах. Новые находки роняют `scripts/check.sh`.
- Конфига ruff нет (правила по умолчанию ruff 0.17: E402 не включён, зато RUF100 включён, то есть лишний `# noqa` — ошибка), `mypy.ini` минимальный. `ruff format --check` проходит.
- Проверки и вычисляемые значения пишет только `review.recheck_document`: вызывать его нужно везде, где меняются данные документа (создание, PATCH, `unconfirm`, подтверждение). Он не поднимает `version` и пропускает `verified` документы. Не писать в `document_checks` в обход него.
- Порядок блокировок: документы блокируются по возрастанию `id` (зависимый по `DUPLICATE` документ всегда новее), иначе два сохранения могут повиснуть друг на друге.
- Поиск `q` в реестре собран как `UNION` запросов по колонкам, чтобы каждая ветка брала свой триграммный индекс. Переписывать его на `OR` по колонкам или `EXISTS` нельзя: на 100 000 документов страница перестаёт укладываться в 300 мс (проверяет `scripts/bench_registry.py`).
- Фикстура `restore_vat_rates` (`tests/test_vat_rates.py`) возвращает справочник обновлением, а не `DELETE`: на ставки ссылаются строки документов, и удаление падало бы на внешнем ключе, оставляя справочник испорченным.
- Правило PRD «поле из непройденной проверки получает уверенность 0,4» и сверка с QR (`QR_MATCH`, всегда `skipped`) появятся вместе с распознаванием: у документов ручного ввода уверенность 1,0.

## Планы доработки
