import os
import secrets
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
from fastapi.testclient import TestClient

from api import app
from config import DATABASE_URL, REDIS_URL

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"

redis_client = redis.Redis.from_url(REDIS_URL)


@pytest.fixture(scope="session", autouse=True)
def apply_migrations_head() -> None:
    command.upgrade(Config(str(ALEMBIC_INI)), "head")


@pytest.fixture(scope="session")
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clean_db() -> Iterator[None]:
    with psycopg.connect(DATABASE_URL) as conn, conn.cursor() as cur:
        cur.execute(
            "TRUNCATE items, receipts, documents, document_audit, categories, users "
            "RESTART IDENTITY CASCADE"
        )
    yield


@pytest.fixture(autouse=True)
def clean_cache() -> None:
    redis_client.flushdb()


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
def make_receipt(client: TestClient) -> Callable[..., dict]:
    def _make(shop="Тест", total=100, items=None, purchased_at=None):

        if items is None:
            items = [{"name": "товар", "price": 100}]

        response = client.post(
            "/receipts",
            json={
                "shop": shop,
                "total": total,
                "items": items,
                "purchased_at": purchased_at,
            },
        )
        assert response.status_code == 201
        return response.json()

    return _make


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
def make_document(client: TestClient) -> Callable[..., dict]:
    def _make(type="receipt", fields=None, lines=None):
        response = client.post(
            "/documents",
            json={"type": type, "fields": fields or {}, "lines": lines or []},
        )
        assert response.status_code == 201
        return response.json()

    return _make
