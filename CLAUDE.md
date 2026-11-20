# CLAUDE.md

## О проекте
Receipts API — бэкенд на FastAPI для учёта покупок по чекам. Пользователь сохраняет чеки с позициями в PostgreSQL и получает сводку расходов по категориям. Сервис сверяет сумму позиций с итогом чека. Текст чека (только текст, не фото) можно разобрать в структурированный чек через OpenAI Chat Completions: результат кэшируется в Redis, а в Postgres не пишется.

Проект переделывается в систему распознавания чеков ККМ и накладных З-2 (Казахстан): документы приходят через веб-приложение и Telegram-бота, результат выгружается в Excel. Целевое ТЗ лежит в `PRD.md`. Этот файл описывает текущий код.

## Стек
- Python 3.12 (Dockerfile, CI)
- FastAPI 0.141.1 (`fastapi[standard]`), Pydantic 2.13.5
- PostgreSQL 16 + psycopg 3.3.5 (`psycopg_pool`). ORM нет, только сырой SQL
- Alembic 1.20.0: миграции написаны вручную через `op.execute`, `target_metadata = None`, autogenerate не работает
- Redis 7, клиент redis 8.1.0 (`redis.asyncio`): кэш ответов LLM
- Авторизация: PyJWT 2.15.1 (HS256), argon2-cffi 25.1.0
- LLM: OpenAI Chat Completions через `httpx.AsyncClient`, модель `gpt-4o-mini` (config.py)
- Dev: pytest 9.1.1, pytest-env 1.7.1, ruff 0.17.0, mypy 2.3.1
- Точные версии закреплены только у прямых зависимостей. Lock-файла нет, транзитивные версии не закреплены.

## Команды
```bash
python -m venv .venv            # активация: .venv\Scripts\activate (Windows) / source .venv/bin/activate
pip install -r requirements-dev.txt   # включает requirements.txt
cp .env.example .env            # заполнить JWT_SECRET (обязательно непустой) и OPENAI_API_KEY

docker compose up -d db test_db cache_redis   # Postgres :5432, тестовый Postgres :5433, Redis :6379
alembic upgrade head
fastapi dev api.py              # http://localhost:8000, Swagger на /docs

docker compose up -d --build    # всё в Docker; контейнер api при каждом старте выполняет alembic upgrade head

# Проверки в том же порядке, что в CI (.github/workflows/ci.yml)
ruff format --check .
ruff check .
mypy .
pytest                          # запускать из корня репозитория
```
Отдельного шага сборки нет, собирается только Docker-образ.

## Структура (плоская, без пакета)
- `api.py`: приложение FastAPI. Здесь все роуты, `lifespan` (открывает пул БД, закрывает LLM-клиент и Redis), зависимость `get_current_user_id` и синглтоны `pool`, `hasher`, `llm_client`.
- `db.py`: все SQL-функции. Принимают явный `psycopg.Connection` и возвращают Pydantic-модели.
- `models.py`: Pydantic-схемы запросов и ответов.
- `security.py`: выпуск и проверка JWT, генерация refresh-токена, его SHA-256-хэш.
- `llm.py`: `LLMClient` (OpenAI), `SYSTEM_PROMPT`, исключения `ReceiptParseError` и `LLMServiceError`.
- `cache.py`: Redis-кэш разбора. Ключ `parse:<sha256(текст + список категорий)>`, TTL 24 ч.
- `config.py`: `load_dotenv()`, переменные окружения и константы (время жизни токенов, таймаут и модель OpenAI).
- `migrations/versions/`: 7 линейных миграций, head — `399c026bd8fb`.
- `conftest.py`, `test_api.py`: 57 тестовых функций через `TestClient` против реальных Postgres и Redis.
- `README.md`, `README.ru.md`: документация на английском и русском с одинаковой структурой.

## Архитектура и поток данных
Путь запроса: роут в `api.py` → валидация в `models.py` → функция из `db.py` на соединении из пула → Pydantic-модель ответа. Отдельного сервисного слоя нет. Логика распределена между роутами, SQL и вычисляемыми полями моделей.

Транзакции: каждый роут работает внутри `with pool.connection() as conn:`. При выходе из блока `psycopg_pool` делает commit, а при исключении — rollback. На этом построен PATCH: ошибка FK по категории откатывает всё редактирование чека.

Основной сценарий:
1. `POST /auth/register`: argon2-хэш пароля, INSERT в users, ответ 201 `{id, email}`. Повторный email даёт 409.
2. `POST /auth/login`: проверка пароля, затем выдача access JWT (15 мин, `sub` = user_id) и refresh-токена (`secrets.token_urlsafe(32)`, живёт 30 дней). В `refresh_tokens` хранится только SHA-256 токена.
3. Защищённые роуты получают user_id через `Depends(get_current_user_id)` (HTTPBearer). Каждый SQL по чекам фильтрует по `user_id`.
4. `POST /receipts/parse {text}`: берёт категории из БД, проверяет кэш в Redis. При промахе вызывает OpenAI (`response_format=json_object`, `temperature=0`). Имена категорий из ответа превращаются в `category_id`. Ответ — `ReceiptIn`, в Postgres ничего не пишется: клиент сам отправляет результат в `POST /receipts`.
5. `POST /receipts`: INSERT в receipts и `executemany` INSERT в items в одной транзакции. Ответ `ReceiptOut` содержит вычисляемые поля `calculated_total` (сумма позиций) и `discrepancy` (calculated_total − total).
6. `GET /receipts` (limit 1–100, offset), `GET`/`PATCH`/`DELETE /receipts/{id}`, `GET /receipts/stats?period_start&period_end`. Stats считает расходы по категориям, начало периода входит, конец — нет.
7. `POST /auth/refresh`: refresh-токен одноразовый (`DELETE … RETURNING`), взамен выдаётся новая пара (ротация). `POST /auth/logout` удаляет refresh-токен и всегда отвечает 204.
8. Прочее: `GET /me`, `GET /ping`, `GET /categories` (без авторизации), `POST /categories` (доступен любому авторизованному пользователю, категории общие для всех).

Модель данных (по миграциям):
- `users(id, email UNIQUE varchar(100), password_hash, created_at)`
- `receipts(id, user_id FK→users CASCADE, purchased_at timestamptz NOT NULL, total numeric(10,2) ≥ 0 NULL, shop text NULL)`
- `items(id, receipt_id FK→receipts CASCADE, name text, price numeric(10,2) > 0, category_id FK→categories NULL)`. Количества и цены за единицу нет.
- `categories(id, name UNIQUE)`: общие для всех пользователей, 16 русских названий добавлены миграцией `27784ec9cde1`.
- `refresh_tokens(id, user_id FK→users CASCADE, token_hash UNIQUE, expires_at)`

## Переменные окружения
- `DATABASE_URL`: обязательна. Postgres для приложения и для alembic (`migrations/env.py`).
- `JWT_SECRET`: обязательна, ключ подписи HS256. Код проверяет только наличие переменной, пустая строка пройдёт.
- `REDIS_URL`: обязательна, без неё импорт `config.py` падает с KeyError. При этом ошибки Redis во время работы игнорируются.
- `OPENAI_API_KEY`: необязательна. Без неё `/receipts/parse` отвечает 503.
- docker-compose подставляет для сервиса api свои `DATABASE_URL` и `REDIS_URL` (адреса контейнеров). В тестах `DATABASE_URL`, `REDIS_URL` и `JWT_SECRET` задаёт `pytest.ini` через pytest-env.

## Соглашения в коде
- Схемы: `*In` для входа, `*Out` для выхода, `*Base`, `*Patch`. Входные модели объявлены с `extra="forbid"` и `str_strip_whitespace=True`.
- Функции БД называются по схеме глагол_сущность (`save_*`, `fetch_*`, `patch_*`, `delete_*`, `pop_*`). Первый аргумент — `conn`, вызываются с именованными аргументами.
- SQL пишется вручную с плейсхолдерами `%s`, где нужно — с `row_factory=dict_row`. Списки загружаются двумя запросами (`ANY(%s)`), без N+1.
- Роуты синхронные (`def`, выполняются в threadpool). Асинхронные только `/receipts/parse`, LLM и Redis. Синхронный код из async вызывается через `run_in_threadpool`.
- Ошибки: `HTTPException` с `detail` на русском, `raise … from None`. Ошибки psycopg переводятся в HTTP по классу: `UniqueViolation` → 409, `ForeignKeyViolation` → 400 или 401 в зависимости от имени constraint. Свои исключения имеют docstring на русском. Коды ошибок перечислены в `responses=` у роутов.
- Деньги хранятся как `Decimal` / `NUMERIC(10,2)`, время — как `AwareDatetime` / `TIMESTAMPTZ`. Дата без часового пояса даёт 422.
- Типы аннотированы везде: `X | None`, `Annotated[int, Depends(...)]`.
- Тесты — функции pytest, `parametrize` с `ids`, маркер `no_auth`. LLM подменяется через `monkeypatch` на `api.llm_client.parse_receipt_text`.
- Каждая фича приходит вместе с тестами и обновлением обоих README.

## Подводные камни
- Перед каждым тестом выполняется `TRUNCATE items, receipts, categories, users … CASCADE` и `flushdb` в Redis. Целевая БД берётся из `DATABASE_URL` в `pytest.ini` (localhost:5433, `receipts_test`). Для тестов должны быть запущены `test_db` и Redis.
- Тесты нужно запускать из корня: conftest применяет миграции по относительному пути `alembic.ini`.
- Без `DATABASE_URL`, `JWT_SECRET` и `REDIS_URL` падает любой импорт `config.py`, а значит и запуск, и pytest. Alembic требует `DATABASE_URL`.
- Порядок роутов важен: `/receipts/stats` объявлен раньше `/receipts/{receipt_id}`. Если поменять их местами, `stats` будет принят за id.
- Миграция `26aa9077aaa2` выполняет `TRUNCATE receipts … CASCADE`: на базе с данными она сотрёт чеки и позиции.
- Миграции пишутся вручную на SQL, ORM-моделей нет.
- В Pydantic `Decimal` не ограничен по числу знаков после запятой, а в БД — `NUMERIC(10,2)`. `DataError` в роутах не перехватывается.
- `patch_receipt_items` не фильтрует по `user_id`. Владельца заранее проверяет `patch_receipt_fields` (`SELECT … FOR UPDATE`) в той же транзакции.
- Logout не отзывает access-токен. Просроченные refresh-токены из таблицы не удаляются.
- Логирования, middleware, CORS и глобальных обработчиков исключений в коде нет.
- Кэш разбора не привязан к пользователю: ключ строится только из текста и списка категорий.
- URL OpenAI захардкожен в `LLMClient.URL`, модель задана в `config.py`. OCR и загрузки файлов в проекте нет.
- `requirements-dev.txt` ставит пакет `httpx2`, который нигде не импортируется. `httpx` используется в `llm.py`, но в requirements явно не указан.
- В `pytest.ini` и `ci.yml` закоммичен тестовый `JWT_SECRET`, его нельзя переиспользовать в `.env`.
- Конфига ruff нет (правила по умолчанию), `mypy.ini` минимальный. CI падает и на `ruff format --check`.

## Планы доработки
