# CLAUDE.md

## О проекте
Receipts API — бэкенд на FastAPI для учёта покупок по чекам. Пользователь сохраняет чеки с позициями в PostgreSQL и получает сводку расходов по категориям. Сервис сверяет сумму позиций с итогом чека. Текст чека (только текст, не фото) можно разобрать в структурированный чек через OpenAI Chat Completions: результат кэшируется в Redis, а в Postgres не пишется.

Проект переделывается в систему распознавания чеков ККМ и накладных З-2 (Казахстан): документы приходят через веб-приложение и Telegram-бота, результат выгружается в Excel. Целевое ТЗ лежит в `PRD.md`. Этот файл описывает текущий код.

## Стек
- Python 3.12 (Dockerfile, CI)
- FastAPI 0.141.1 (`fastapi[standard-no-fastapi-cloud-cli]`), Pydantic 2.13.5, uvicorn (запуск в Docker)
- PostgreSQL 16 + psycopg 3.3.5 (`psycopg_pool`). ORM нет, только сырой SQL
- Alembic 1.20.0 (через SQLAlchemy, драйвер psycopg указан явно в `migrations/env.py`): миграции написаны вручную через `op.execute`, `target_metadata = None`, autogenerate не работает
- Redis 7, клиент redis 8.1.0 (`redis.asyncio`): кэш ответов LLM
- Авторизация: PyJWT 2.15.1 (HS256), argon2-cffi 25.1.0
- LLM: OpenAI Chat Completions через `httpx.AsyncClient`, модель `gpt-4o-mini` (config.py)
- Dev: pytest 9.1.1, pytest-env 1.7.1, ruff 0.17.0, mypy 2.3.1, httpx2 (его использует `TestClient` из Starlette; в коде проекта не импортируется, не удалять)
- Зависимости: прямые лежат в `requirements.in` и `requirements-dev.in`. `requirements.txt` и `requirements-dev.txt` — lock-файлы от `pip-compile` со всеми транзитивными версиями и хэшами, руками не правятся. Пересборка: `./scripts/lock.sh` (внутри `python:3.12-slim`, нужен Docker). Lock собран под Linux, пакетов только для Windows (`colorama`) в нём нет.

## Команды
```bash
python -m venv .venv            # активация: .venv\Scripts\activate (Windows) / source .venv/bin/activate
pip install -r requirements-dev.txt   # lock с хэшами, уже включает зависимости приложения
cp .env.example .env            # заполнить POSTGRES_PASSWORD, REDIS_PASSWORD, JWT_SECRET (openssl rand -hex 32) и, если нужен разбор текста, OPENAI_API_KEY

docker compose up -d db cache_redis        # Postgres :5432 и Redis :6379 с паролями, только на 127.0.0.1
docker compose up -d test_db test_redis    # для pytest: Postgres :5433 (в памяти), Redis :6380 (без пароля)
alembic upgrade head
fastapi dev api.py              # http://localhost:8000, Swagger на /docs

docker compose up -d --build    # всё в Docker; контейнер api при каждом старте выполняет alembic upgrade head

# Проверки в том же порядке, что в CI (.github/workflows/ci.yml и security.yml)
./scripts/lock.sh               # после правки requirements*.in; CI падает, если lock не совпадает с .in
ruff format --check .
ruff check .
mypy .
pytest                          # можно из любого каталога
./scripts/audit.sh              # pip-audit по lock-файлу (через Docker, если pip-audit не установлен)
gitleaks git --no-banner .      # секреты в истории git (бинарник gitleaks нужно поставить отдельно)
```
Отдельного шага сборки нет, собирается только Docker-образ.

## Структура (плоская, без пакета, роуты и тесты в подкаталогах)
- `api.py`: приложение FastAPI. `setup_logging`, `lifespan` (открывает пул БД, закрывает LLM-клиент и Redis), `RequestContextMiddleware`, подключение роутеров.
- `deps.py`: синглтоны `pool`, `hasher`, `llm_client`, `DUMMY_PASSWORD_HASH` и зависимость `get_current_user_id` (она же кладёт `user_id` в контекст логов). Роутеры берут общие объекты отсюда.
- `routers/`: `auth.py` (register, login, refresh, logout, `/me`), `categories.py`, `receipts.py` (временный, его заменят роуты `/documents`, задача 1.8 из `TASKS.md`), `system.py` (`/ping`).
- `middleware.py`: `RequestContextMiddleware` (чистый ASGI): `X-Request-ID`, одна запись лога на запрос, перехват необработанных исключений с ответом 500 и кодом запроса.
- `logging_setup.py`: JSON-логи, маскирование секретов, контекст логов (`log_context`, `bind_log_context`). Не импортирует `config`, поэтому годится для всех сервисов и для миграций.
- `db.py`: все SQL-функции. Принимают явный `psycopg.Connection` и возвращают Pydantic-модели.
- `models.py`: Pydantic-схемы запросов и ответов.
- `security.py`: выпуск и проверка JWT, генерация refresh-токена, его SHA-256-хэш.
- `llm.py`: `LLMClient` (OpenAI), `SYSTEM_PROMPT`, исключения `ReceiptParseError` и `LLMServiceError`.
- `cache.py`: Redis-кэш разбора. Ключ `parse:<sha256(текст + список категорий)>`, TTL 24 ч.
- `config.py`: `load_dotenv()`, проверка конфигурации (`validate_env`, при ошибке `sys.exit` с русским текстом), переменные окружения и константы (время жизни токенов, таймаут и модель OpenAI).
- `migrations/versions/`: 8 линейных миграций, head — `62c485ef5f79`.
- `tests/`: 99 тестовых функций через `TestClient` против реальных Postgres и Redis. Файл на ресурс (`test_auth.py`, `test_receipts.py`, `test_receipts_stats.py`, `test_receipts_parse.py`, `test_categories.py`, `test_system.py`) плюс `test_config.py`, `test_logging.py`, `test_migrations.py`. Общие фикстуры в `tests/conftest.py`.
- `scripts/`: `lock.sh` (сборка lock-файлов), `audit.sh` (pip-audit).
- `.github/workflows/`: `ci.yml` (lock, ruff, mypy, миграции, pytest) и `security.yml` (gitleaks, pip-audit; также по понедельникам). `.gitleaksignore` и `pip-audit-ignore.txt` — списки исключений.
- `README.md`, `README.ru.md`: документация на английском и русском с одинаковой структурой.

## Архитектура и поток данных
Путь запроса: `RequestContextMiddleware` → роут в `routers/*.py` → валидация в `models.py` → функция из `db.py` на соединении из пула → Pydantic-модель ответа. Отдельного сервисного слоя нет. Логика распределена между роутами, SQL и вычисляемыми полями моделей.

Транзакции: каждый роут работает внутри `with pool.connection() as conn:`. При выходе из блока `psycopg_pool` делает commit, а при исключении — rollback. На этом построен PATCH: ошибка FK по категории откатывает всё редактирование чека.

Основной сценарий:
1. `POST /auth/register`: argon2-хэш пароля, INSERT в users, ответ 201 `{id, email}`. Повторный email даёт 409.
2. `POST /auth/login`: ровно одна проверка argon2 (для неизвестного email пароль сверяется с `DUMMY_PASSWORD_HASH`, ответ 401 одинаковый), затем выдача access JWT (15 мин, `sub` = user_id) и refresh-токена (`secrets.token_urlsafe(32)`, живёт 30 дней). В `refresh_tokens` хранится только SHA-256 токена.
3. Защищённые роуты получают user_id через `Depends(get_current_user_id)` (HTTPBearer). Каждый SQL по чекам фильтрует по `user_id`.
4. `POST /receipts/parse {text}`: берёт категории из БД, проверяет кэш в Redis. При промахе вызывает OpenAI (`response_format=json_object`, `temperature=0`). Имена категорий из ответа превращаются в `category_id`. Ответ — `ReceiptIn`, в Postgres ничего не пишется: клиент сам отправляет результат в `POST /receipts`.
5. `POST /receipts`: INSERT в receipts и `executemany` INSERT в items в одной транзакции. Ответ `ReceiptOut` содержит вычисляемые поля `calculated_total` (сумма позиций) и `discrepancy` (calculated_total − total).
6. `GET /receipts` (limit 1–100, offset), `GET`/`PATCH`/`DELETE /receipts/{id}`, `GET /receipts/stats?period_start&period_end`. Stats считает расходы по категориям, начало периода входит, конец — нет.
7. `POST /auth/refresh`: refresh-токен одноразовый (`DELETE … RETURNING`), взамен выдаётся новая пара (ротация). `POST /auth/logout` удаляет refresh-токен и всегда отвечает 204.
8. Прочее: `GET /me`, `GET /ping`, `GET /categories` (без авторизации), `POST /categories` (доступен любому авторизованному пользователю, категории общие для всех).

Модель данных (по миграциям):
- `users(id, email UNIQUE varchar(100), password_hash, created_at)` плюс уникальный индекс `users_email_lower_key` по `lower(email)`
- `receipts(id, user_id FK→users CASCADE, purchased_at timestamptz NOT NULL, total numeric(10,2) ≥ 0 NULL, shop text NULL)`
- `items(id, receipt_id FK→receipts CASCADE, name text, price numeric(10,2) > 0, category_id FK→categories NULL)`. Количества и цены за единицу нет.
- `categories(id, name UNIQUE)`: общие для всех пользователей, 16 русских названий добавлены миграцией `27784ec9cde1`.
- `refresh_tokens(id, user_id FK→users CASCADE, token_hash UNIQUE, expires_at)`

## Переменные окружения
- `DATABASE_URL`: обязательна. Postgres для приложения и для alembic (`migrations/env.py`, он читает её сам и не импортирует `config`).
- `JWT_SECRET`: обязательна, ключ подписи HS256, не короче 32 символов. Пустой или короткий ключ завершает запуск.
- `REDIS_URL`: обязательна. Ошибки Redis во время работы не роняют запрос, но пишутся в лог предупреждением.
- `OPENAI_API_KEY`: необязательна. Без неё `/receipts/parse` отвечает 503.
- `LOG_LEVEL`: необязательна, по умолчанию `INFO`. Неизвестное значение завершает запуск.
- `POSTGRES_PASSWORD`, `REDIS_PASSWORD`: читает только docker compose (пароли контейнеров `db` и `cache_redis`), в `.env` они подставляются в `DATABASE_URL` и `REDIS_URL`. Приложение их не читает.
- Остальные переменные из `.env.example` (S3, luna6, Telegram, метрики, резервные копии и т. д.) нужны на следующих этапах, код их пока не читает.
- `config.py` собирает все проблемы конфигурации сразу и завершает процесс сообщением на русском без значений секретов. Сообщение появляется при любом импорте `config`: при запуске, в pytest.
- docker-compose подставляет для сервиса api свои `DATABASE_URL` и `REDIS_URL` (адреса контейнеров, пароли из `.env`). В тестах `DATABASE_URL` и `REDIS_URL` задаёт `pytest.ini` через pytest-env, а `JWT_SECRET` каждый раз генерирует `tests/conftest.py` до импорта `config`.

## Соглашения в коде
- Схемы: `*In` для входа, `*Out` для выхода, `*Base`, `*Patch`. Входные модели объявлены с `extra="forbid"` и `str_strip_whitespace=True`.
- Функции БД называются по схеме глагол_сущность (`save_*`, `fetch_*`, `patch_*`, `delete_*`, `pop_*`). Первый аргумент — `conn`, вызываются с именованными аргументами.
- SQL пишется вручную с плейсхолдерами `%s`, где нужно — с `row_factory=dict_row`. Списки загружаются двумя запросами (`ANY(%s)`), без N+1.
- Роуты синхронные (`def`, выполняются в threadpool). Асинхронные только `/receipts/parse`, LLM и Redis. Синхронный код из async вызывается через `run_in_threadpool`.
- Ошибки: `HTTPException` с `detail` на русском, `raise … from None`. Ошибки psycopg переводятся в HTTP по классу: `UniqueViolation` → 409, `ForeignKeyViolation` → 400 или 401 в зависимости от имени constraint. Свои исключения имеют docstring на русском. Коды ошибок перечислены в `responses=` у роутов.
- Деньги хранятся как `Decimal` / `NUMERIC(10,2)`, время — как `AwareDatetime` / `TIMESTAMPTZ`. Дата без часового пояса даёт 422.
- Типы аннотированы везде: `X | None`, `Annotated[int, Depends(...)]`.
- Тесты — функции pytest, `parametrize` с `ids`, маркер `no_auth`. LLM подменяется через `monkeypatch` на `deps.llm_client.parse_receipt_text`. Подмена для проверки числа вызовов argon2 — обёртка вокруг `routers.auth.hasher`.
- Логи: `logging.getLogger(__name__)`, поля §9.2 передаются через `extra={...}` (`stage`, `external_service`, `duration_ms` и т. д.). `request_id` и `user_id` в записи попадают из контекста сами, дополнить контекст можно через `bind_log_context(document_id=...)`. Не-спецификационные ключи в `extra` в лог не попадают.
- Каждая фича приходит вместе с тестами и обновлением обоих README.

## Изучение кода
Для нетривиального поиска по репозиторию используй `/code-scout`: широкое чтение кода передаётся дешёвому субагенту-разведчику, и содержимое ненужных файлов не попадает в контекст основного агента. Если нужен один известный файл или узкий поиск, читай напрямую.

## Разработка через тесты (TDD)
Новая функциональность и исправления ошибок пишутся по циклу «красный → зелёный → рефакторинг». Код без падающего перед ним теста не пишем.

1. **Красный.** Сначала тест, который описывает поведение через публичный интерфейс: HTTP-запрос через `TestClient` (код ответа, тело, `detail`), функцию из `db.py` или `config`/`logging_setup`. Запустить его (`pytest tests/test_x.py::test_name`) и убедиться, что он падает по ожидаемой причине: нет роута (404/405), неверный код, не то поле. Падение из-за опечатки, импорта или незапущенных `test_db`/`test_redis` не считается красным шагом.
2. **Зелёный.** Минимальный код, после которого тест проходит. Не добавлять поведение, которого не требует ни один тест.
3. **Рефакторинг.** Убрать дублирование и привести к соглашениям проекта при зелёных тестах. Затем полный прогон в порядке CI: `ruff format --check .`, `ruff check .`, `mypy .`, `pytest`.

Правила:
- Один цикл — одно поведение. Большую задачу из `TASKS.md` разбивать на маленькие шаги: сначала успешный сценарий, затем ошибки (401, 404 чужого ресурса, 409, 422, 400 по FK), затем граничные значения.
- Ошибка из баг-репорта сначала воспроизводится тестом, который падает на текущем коде, и только потом чинится. Тест остаётся как регрессионный.
- Тест кладётся в файл своего ресурса (`tests/test_<ресурс>.py`), общие фикстуры — в `tests/conftest.py`. Варианты одного правила оформляются через `parametrize` с `ids`.
- Тесты идут против настоящих Postgres и Redis. Подменяются только внешние сервисы (OpenAI, а дальше OCR, S3, Telegram) через `monkeypatch` на синглтоне из `deps.py`. Сеть в тестах не используется.
- Изоляция чужих данных проверяется явно: для каждого роута с `user_id` есть тест, где второй пользователь получает 404, а не чужой объект.
- Миграция, которая меняет данные, тоже начинается с теста в `tests/test_migrations.py` (по схеме из «Подводных камней»).
- Тесты проверяют поведение, а не реализацию: не завязываться на текст SQL, порядок внутренних вызовов или приватные функции, если это не часть требования (как число вызовов argon2 при логине).
- Существующие тесты не правятся, чтобы стать зелёными. Если тест мешает, значит меняется требование: это нужно сказать явно и поправить тест отдельным шагом.

## Подводные камни
- Перед каждым тестом выполняется `TRUNCATE items, receipts, categories, users … CASCADE` и `flushdb` в Redis. Целевая БД берётся из `DATABASE_URL` в `pytest.ini` (localhost:5433, `receipts_test`), Redis — localhost:6380. Для тестов должны быть запущены `test_db` и `test_redis`.
- Тесты можно запускать из любого каталога: conftest берёт `alembic.ini` по абсолютному пути, а `pytest.ini` задаёт `testpaths = tests` и `pythonpath = .`.
- `docker compose` читает `.env` целиком: без `POSTGRES_PASSWORD` и `REDIS_PASSWORD` не стартует ни одна команда, даже `docker compose up -d test_db`.
- Postgres запоминает пароль при первом создании тома `db_data`. Смена `POSTGRES_PASSWORD` в `.env` у существующей базы не действует: нужен `docker compose down -v` (данные удалятся) или `ALTER USER`. Тестовая база в tmpfs этой проблемы не имеет.
- Диск виртуальной машины Docker Desktop может быть заполнен: тогда Postgres падает с `No space left on device`. `test_db` и `test_redis` диск не используют.
- `import config` без `DATABASE_URL` или `REDIS_URL`, с коротким `JWT_SECRET` или неверным `LOG_LEVEL` завершает процесс через `sys.exit` (код 1, без трассировки). Alembic требует только `DATABASE_URL`.
- Порядок роутов важен: в `routers/receipts.py` `/receipts/stats` объявлен раньше `/receipts/{receipt_id}`. Если поменять их местами, `stats` будет принят за id. FastAPI 0.141 оборачивает включённые роутеры в `_IncludedRouter`, поэтому порядок смотрят в `router.routes` самого роутера, а не в `app.routes`.
- Миграция `26aa9077aaa2` выполняет `TRUNCATE receipts … CASCADE`: на базе с данными она сотрёт чеки и позиции.
- Миграция `62c485ef5f79` приводит email к нижнему регистру Python-методом `.lower()` (так делает и приложение) и создаёт индекс `users_email_lower_key`. Если есть аккаунты, различающиеся только регистром, она бросает `RuntimeError` с номерами аккаунтов (без почты) и ничего не меняет: объединять их должен человек. `downgrade` удаляет индекс, прежний регистр не возвращает.
- Миграции пишутся вручную на SQL, ORM-моделей нет. Миграцию, которая меняет данные, тестируют в `tests/test_migrations.py` внутри откатываемой транзакции через `Operations.context`, без настоящих `alembic downgrade`.
- В Pydantic `Decimal` не ограничен по числу знаков после запятой, а в БД — `NUMERIC(10,2)`. `DataError` в роутах не перехватывается.
- `patch_receipt_items` не фильтрует по `user_id`. Владельца заранее проверяет `patch_receipt_fields` (`SELECT … FOR UPDATE`) в той же транзакции.
- Logout не отзывает access-токен. Просроченные refresh-токены из таблицы не удаляются.
- Контекст логов (`logging_setup.log_context`) — изменяемый словарь в `ContextVar`: код в потоках пула дополняет тот же словарь, поэтому `user_id` виден middleware. Заменять его на отдельные `ContextVar`-значения нельзя: изменения из потока не вернутся.
- Логи: `setup_logging` отключает `uvicorn.access` (запрос пишет middleware), сбрасывает обработчики `uvicorn` и ставит `httpx`, `httpx2`, `httpcore`, `sqlalchemy.engine` на WARNING (в адресах Telegram токен бота, в SQL параметры). Email, пароли и токены в логи не пишем: маскирование в `mask_secrets` лишь вторая линия защиты.
- `migrations/env.py` вызывает `setup_logging` вместо `fileConfig` из `alembic.ini`: `fileConfig` отключает уже созданные логгеры приложения. Секция `[loggers]` в `alembic.ini` больше не действует.
- CORS в коде нет.
- Кэш разбора не привязан к пользователю: ключ строится только из текста и списка категорий.
- URL OpenAI захардкожен в `LLMClient.URL`, модель задана в `config.py`. OCR и загрузки файлов в проекте нет.
- `httpx` используется в `llm.py` и указан в `requirements.in` явно. `httpx2` — зависимость `TestClient` из Starlette (без него предупреждение об устаревании), хотя PRD §8 называет его неиспользуемым.
- Тестовый `JWT_SECRET` когда-то был закоммичен в `pytest.ini` и `ci.yml` и остался в истории git: три находки gitleaks внесены в `.gitleaksignore`. Этот ключ нельзя использовать на настоящих серверах. Новые находки роняют `security.yml`.
- Конфига ruff нет (правила по умолчанию ruff 0.17: E402 не включён, зато RUF100 включён, то есть лишний `# noqa` — ошибка), `mypy.ini` минимальный. `ruff format --check` проходит.

## Планы доработки
