import itertools
import os
import secrets
import struct
from collections.abc import Callable, Iterator
from pathlib import Path

# Секрет JWT для тестов создаётся заново при каждом запуске и нигде не хранится.
# Он должен появиться до первого импорта config, иначе config не даст запуститься.
os.environ["JWT_SECRET"] = secrets.token_urlsafe(48)

import psycopg
import pytest
import redis
from alembic import command
from alembic.config import Config
from fakes import FakeLLM, FakeLuna6, FakeTelegram, extraction
from fastapi.testclient import TestClient

import deps
from api import app
from config import DATABASE_URL, REDIS_URL
from deps import job_queue, storage
from storage import StorageUnavailableError

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"

redis_client = redis.Redis.from_url(REDIS_URL)


@pytest.fixture(scope="session", autouse=True)
def apply_migrations_head() -> None:
    command.upgrade(Config(str(ALEMBIC_INI)), "head")


@pytest.fixture(scope="session", autouse=True)
def create_bucket() -> None:
    storage.ensure_bucket()


@pytest.fixture(scope="session")
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clean_db() -> Iterator[None]:
    with psycopg.connect(DATABASE_URL) as conn, conn.cursor() as cur:
        cur.execute(
            "TRUNCATE documents, document_audit, categories, users, telegram_updates, "
            "telegram_state, notifications_outbox RESTART IDENTITY CASCADE"
        )
    yield


@pytest.fixture(autouse=True)
def clean_cache() -> None:
    redis_client.flushdb()


@pytest.fixture(autouse=True)
def fake_luna6(monkeypatch) -> FakeLuna6:
    """luna6 в тестах подменена: по умолчанию отвечает нейтральным текстом без признаков
    документа, как и положено сервису, которого в тестах нет. Тест настраивает ответ сам."""
    import worker

    fake = FakeLuna6()
    monkeypatch.setattr(worker, "luna6_client", fake)
    return fake


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch) -> FakeLLM:
    """OpenAI в тестах подменён: по умолчанию тип «не удалось определить», поэтому документ
    после обработки остаётся без полей, как и положено сервису, которого в тестах нет."""
    import worker

    fake = FakeLLM()
    monkeypatch.setattr(worker, "llm_client", fake)
    return fake


# Накладная на двух листах, снятых отдельно. Первый лист: шапка формы З-2 с номером и датой.
FIRST_SHEET_TEXT = (
    "Форма З-2\nНАКЛАДНАЯ НА ОТПУСК ЗАПАСОВ НА СТОРОНУ\nНомер документа 0098\n"
    "Дата составления 15.12.2025\nподлежит отпуску\nотпущено"
)
# Второй лист: только хвост с подписями, ни номера, ни даты, ни суммы.
SECOND_SHEET_TEXT = "подпись расшифровка подписи"
# Размеры фото листов: по ширине страницы подменённая luna6 узнаёт лист.
FIRST_SHEET = (64, 48)
SECOND_SHEET = (90, 60)


@pytest.fixture
def sheets(fake_luna6: FakeLuna6, fake_llm: FakeLLM) -> None:
    """luna6 читает лист по ширине страницы: так тексты не зависят от порядка чтения
    страниц. LLM извлекает поля накладной, а лист без признаков остаётся без типа."""
    from llm import Classification

    def responder(png: bytes) -> str:
        width = struct.unpack(">I", png[16:20])[0]
        return SECOND_SHEET_TEXT if width == SECOND_SHEET[0] else FIRST_SHEET_TEXT

    fake_luna6.responder = responder
    fake_llm.classification = Classification("unknown", 0.9)
    fake_llm.answer = extraction(
        "z2",
        {
            "org_name": ("ТОО Digital Steppe Systems", 0.9),
            "doc_number": ("0098", 0.9),
            "doc_date": ("2025-12-15", 0.9),
        },
    )


@pytest.fixture(autouse=True)
def fake_telegram(monkeypatch) -> FakeTelegram:
    """Bot API подменён целиком: настоящих запросов в Telegram тесты не делают."""
    fake = FakeTelegram()
    monkeypatch.setattr(deps, "telegram_client", fake.client())
    return fake


@pytest.fixture(autouse=True)
def clean_storage(create_bucket) -> None:
    storage.delete_prefix("")


@pytest.fixture
def create_user_and_return_login(client: TestClient, clean_db):
    def _make(
        email: str = "example@mail.com",
        password: str = "password-example",
    ) -> dict[str, str]:
        response = client.post(
            "/auth/register", json={"email": email, "password": password}
        )

        assert response.status_code == 201

        login_response = client.post(
            "/auth/login",
            json={
                "email": email,
                "password": password,
            },
        )

        assert login_response.status_code == 200

        return login_response.json()

    return _make


@pytest.fixture
def create_user_and_return_auth(
    client: TestClient, clean_db, create_user_and_return_login
) -> Callable[..., dict[str, str]]:
    def _make(
        email: str = "example@mail.com",
        password: str = "password-example",
    ) -> dict[str, str]:
        credentials = create_user_and_return_login(email=email, password=password)

        token = credentials["access_token"]

        return {"Authorization": f"Bearer {token}"}

    return _make


@pytest.fixture(autouse=True)
def default_user(
    request, client: TestClient, create_user_and_return_auth
) -> Iterator[None]:
    if request.node.get_closest_marker("no_auth"):
        yield
        return
    client.headers.update(create_user_and_return_auth())
    yield
    client.headers.pop("Authorization", None)


@pytest.fixture
def make_category(client: TestClient) -> Callable[..., dict]:
    def _make(name="Тест"):
        response = client.post(
            "/categories",
            json={"name": name},
        )

        assert response.status_code == 201
        return response.json()

    return _make


@pytest.fixture
def sql() -> Callable[..., list[tuple]]:
    """Прямой запрос в тестовую базу: подготовить состояние, которого нет в API, или
    проверить, что осталось в таблицах. Изменения фиксируются сразу."""

    def _run(query: str, params: tuple = ()) -> list[tuple]:
        with psycopg.connect(DATABASE_URL) as conn:
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else []

    return _run


@pytest.fixture
def insert_document(client: TestClient, sql) -> Callable[..., int]:
    """Документ в нужном состоянии прямо в базе, как его оставляют приём файла и worker:
    по умолчанию загруженный файл без типа. Владелец это текущий пользователь клиента,
    если не указан user_id. Возвращает id."""

    def _insert(
        *,
        status: str = "uploaded",
        type: str = "unknown",
        source: str = "web",
        user_id: int | None = None,
        sha256: str | None = None,
        file_name: str | None = None,
        file_format: str | None = None,
        page_count: int | None = None,
        last_error: str | None = None,
    ) -> int:
        owner = user_id if user_id is not None else client.get("/me").json()["id"]
        ((document_id,),) = sql(
            "INSERT INTO documents (user_id, type, status, source, sha256, file_name, "
            "file_format, page_count, last_error) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                owner,
                type,
                status,
                source,
                sha256,
                file_name,
                file_format,
                page_count,
                last_error,
            ),
        )
        return document_id

    return _insert


class BrokenRedis:
    """Redis, который не отвечает на любые команды."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("down")

        return fail


@pytest.fixture
def redis_down(monkeypatch) -> None:
    """Очередь заданий не достаёт Redis; остальное работает."""
    monkeypatch.setattr(job_queue, "client", BrokenRedis())


@pytest.fixture
def storage_down(monkeypatch) -> list[str]:
    """Хранилище файлов не отвечает. Возвращает ключи, которые пытались записать."""
    attempts: list[str] = []

    def fail(key, *args, **kwargs):
        attempts.append(key)
        raise StorageUnavailableError("down")

    monkeypatch.setattr(storage, "put", fail)
    monkeypatch.setattr(storage, "get", fail)
    monkeypatch.setattr(storage, "copy", fail)
    return attempts


@pytest.fixture
def upload_document(client: TestClient) -> Callable[..., int]:
    """Загружает файл через веб (по умолчанию разный JPEG каждый раз) и возвращает id."""
    from make_files import jpeg

    counter = itertools.count()

    def _upload(name: str = "check.jpg", content: bytes | None = None) -> int:
        body = content if content is not None else jpeg(64 + next(counter), 48)
        response = client.post(
            "/documents/upload",
            files=[("files", (name, body, "application/octet-stream"))],
        )
        assert response.status_code == 202
        assert response.json()[0]["result"] == "created", response.json()
        return response.json()[0]["document_id"]

    return _upload


@pytest.fixture
def process_jobs() -> Callable[[], int]:
    """Обрабатывает всё, что лежит в очереди, как worker. Возвращает число заданий."""
    import worker

    def _run() -> int:
        handled = 0
        while batch := job_queue.read("test-worker", count=10):
            for job in batch:
                worker.handle_job(job)
                handled += 1
        return handled

    return _run


@pytest.fixture
def make_document(client: TestClient) -> Callable[..., dict]:
    def _make(type="receipt", fields=None, lines=None):
        response = client.post(
            "/documents",
            json={"type": type, "fields": fields or {}, "lines": lines or []},
        )
        assert response.status_code == 201
        return response.json()

    return _make
