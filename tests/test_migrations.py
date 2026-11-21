"""Проверки миграций, которые меняют данные.

Миграция запускается прямо в тесте, внутри транзакции, которая в конце откатывается.
Так тест не трогает таблицу alembic_version и не мешает остальным тестам, а
Postgres умеет откатывать и DDL (DROP INDEX, CREATE INDEX).
"""

import importlib.util
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from config import DATABASE_URL

VERSIONS_DIR = Path(__file__).resolve().parent.parent / "migrations" / "versions"

EMAIL_INDEX = "users_email_lower_key"


def load_migration(name_part: str) -> ModuleType:
    (path,) = VERSIONS_DIR.glob(f"*_{name_part}.py")
    spec = importlib.util.spec_from_file_location(f"migration_{name_part}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def conn() -> Iterator[sa.Connection]:
    engine = sa.create_engine(
        DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
    )
    with engine.connect() as connection:
        transaction = connection.begin()
        yield connection
        transaction.rollback()
    engine.dispose()


def run(conn: sa.Connection, migration_function: Callable[[], None]) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        migration_function()


def add_users(conn: sa.Connection, *emails: str) -> None:
    for email in emails:
        conn.execute(
            sa.text("INSERT INTO users (email, password_hash) VALUES (:email, 'hash')"),
            {"email": email},
        )


def user_emails(conn: sa.Connection) -> list[str]:
    return list(conn.execute(sa.text("SELECT email FROM users ORDER BY id")).scalars())


def index_exists(conn: sa.Connection) -> bool:
    return (
        conn.execute(
            sa.text("SELECT 1 FROM pg_indexes WHERE indexname = :name"),
            {"name": EMAIL_INDEX},
        ).first()
        is not None
    )


def drop_email_index(conn: sa.Connection) -> None:
    """Возвращает базу в состояние до миграции."""
    conn.execute(sa.text(f"DROP INDEX {EMAIL_INDEX}"))


@pytest.mark.no_auth
def test_lowercase_emails_upgrade(conn: sa.Connection):
    migration = load_migration("lowercase_user_emails")
    drop_email_index(conn)
    add_users(conn, "Mixed@Mail.COM", "already@mail.com", "UPPER@MAIL.COM")

    run(conn, migration.upgrade)

    assert user_emails(conn) == ["mixed@mail.com", "already@mail.com", "upper@mail.com"]
    assert index_exists(conn)


@pytest.mark.no_auth
def test_lowercase_emails_upgrade_on_empty_table(conn: sa.Connection):
    migration = load_migration("lowercase_user_emails")
    drop_email_index(conn)

    run(conn, migration.upgrade)

    assert user_emails(conn) == []
    assert index_exists(conn)


@pytest.mark.no_auth
def test_lowercase_emails_upgrade_stops_on_case_duplicates(conn: sa.Connection):
    migration = load_migration("lowercase_user_emails")
    drop_email_index(conn)
    add_users(conn, "Solo@Mail.com", "Ivan@Mail.com", "ivan@mail.com", "IVAN@mail.com")

    with pytest.raises(RuntimeError) as error:
        run(conn, migration.upgrade)

    message = str(error.value)
    assert "ничего не изменено" in message
    assert "Группы дубликатов (1)" in message
    # В сообщении номера аккаунтов, но не адреса почты.
    assert "id 2, 3, 4" in message
    assert "mail.com" not in message.split("SELECT")[0].lower()
    # Ничего не изменено, даже у аккаунта без дубликата.
    assert user_emails(conn) == [
        "Solo@Mail.com",
        "Ivan@Mail.com",
        "ivan@mail.com",
        "IVAN@mail.com",
    ]
    assert not index_exists(conn)


@pytest.mark.no_auth
def test_lowercase_emails_downgrade_drops_index(conn: sa.Connection):
    migration = load_migration("lowercase_user_emails")
    assert index_exists(conn)

    run(conn, migration.downgrade)

    assert not index_exists(conn)


@pytest.mark.no_auth
def test_database_rejects_emails_that_differ_only_in_case(conn: sa.Connection):
    add_users(conn, "ivan@mail.com")

    with pytest.raises(sa.exc.IntegrityError):
        add_users(conn, "Ivan@Mail.com")
