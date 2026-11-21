"""Проверки миграций, которые меняют данные.

Миграция запускается прямо в тесте, внутри транзакции, которая в конце откатывается.
Так тест не трогает таблицу alembic_version и не мешает остальным тестам, а
Postgres умеет откатывать и DDL (DROP INDEX, CREATE INDEX).
"""

import importlib.util
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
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


# --- Таблицы документов (задача 1.2) ---

DOCUMENT_TABLES = {
    "documents",
    "document_pages",
    "document_lines",
    "document_checks",
    "document_audit",
    "vat_rates",
}


def table_names(conn: sa.Connection) -> set[str]:
    return set(
        conn.execute(
            sa.text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            )
        ).scalars()
    )


def add_user(conn: sa.Connection, email: str = "owner@mail.com") -> int:
    return conn.execute(
        sa.text(
            "INSERT INTO users (email, password_hash) VALUES (:email, 'hash') "
            "RETURNING id"
        ),
        {"email": email},
    ).scalar_one()


def insert(conn: sa.Connection, table: str, **columns: object) -> int:
    names = ", ".join(columns)
    placeholders = ", ".join(f":{name}" for name in columns)
    return conn.execute(
        sa.text(f"INSERT INTO {table} ({names}) VALUES ({placeholders}) RETURNING id"),
        columns,
    ).scalar_one()


def add_document(conn: sa.Connection, user_id: int, **columns: object) -> int:
    values: dict[str, object] = {
        "user_id": user_id,
        "type": "receipt",
        "status": "needs_review",
        "source": "manual",
    }
    return insert(conn, "documents", **(values | columns))


def add_line(conn: sa.Connection, document_id: int, **columns: object) -> int:
    values: dict[str, object] = {"document_id": document_id, "position": 1}
    return insert(conn, "document_lines", **(values | columns))


def count(conn: sa.Connection, table: str) -> int:
    return conn.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()


@pytest.mark.no_auth
def test_documents_tables_downgrade_and_upgrade(conn: sa.Connection):
    migration = load_migration("create_documents_tables")
    assert DOCUMENT_TABLES <= table_names(conn)

    run(conn, migration.downgrade)

    assert not DOCUMENT_TABLES & table_names(conn)

    run(conn, migration.upgrade)

    assert DOCUMENT_TABLES <= table_names(conn)


@pytest.mark.no_auth
def test_vat_rates_are_seeded_from_the_prd(conn: sa.Connection):
    rows = conn.execute(
        sa.text(
            "SELECT code, name, percent, valid_from, valid_to FROM vat_rates "
            "ORDER BY code"
        )
    ).all()

    assert [tuple(row) for row in rows] == [
        ("novat", "Без НДС", None, None, None),
        ("vat0", "0%", Decimal(0), None, None),
        ("vat12", "12%", Decimal(12), None, date(2025, 12, 31)),
        ("vat16", "16%", Decimal(16), date(2026, 1, 1), None),
        (
            "vat5",
            "5% (медикаменты и медицинские услуги)",
            Decimal(5),
            date(2026, 1, 1),
            None,
        ),
    ]


@pytest.mark.no_auth
def test_vat_rate_cannot_end_before_it_starts(conn: sa.Connection):
    with pytest.raises(sa.exc.IntegrityError):
        conn.execute(
            sa.text(
                "INSERT INTO vat_rates (code, name, percent, valid_from, valid_to) "
                "VALUES ('bad', 'bad', 1, '2026-02-01', '2026-01-01')"
            )
        )


@pytest.mark.no_auth
def test_same_file_cannot_be_stored_twice_by_one_user(conn: sa.Connection):
    user_id = add_user(conn)
    other_id = add_user(conn, "other@mail.com")
    sha = "a" * 64
    add_document(conn, user_id, sha256=sha)

    add_document(conn, other_id, sha256=sha)  # у другого пользователя можно

    with pytest.raises(sa.exc.IntegrityError):
        add_document(conn, user_id, sha256=sha)


@pytest.mark.no_auth
def test_documents_without_a_file_do_not_collide(conn: sa.Connection):
    """Документы ручного ввода не имеют файла, поэтому у них sha256 пуст."""
    user_id = add_user(conn)

    add_document(conn, user_id)
    add_document(conn, user_id)

    assert count(conn, "documents") == 2


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "columns",
    [
        pytest.param({"status": "done"}, id="unknown_status"),
        pytest.param({"type": "invoice"}, id="unknown_type"),
        pytest.param({"source": "email"}, id="unknown_source"),
        pytest.param({"ocr_engine": "magic"}, id="unknown_ocr_engine"),
        pytest.param({"parse_mode": "guess"}, id="unknown_parse_mode"),
        pytest.param({"total": -1}, id="negative_total"),
        pytest.param({"vat_total": -1}, id="negative_vat_total"),
        pytest.param({"counterparty_bin": "123"}, id="short_bin"),
        pytest.param({"counterparty_bin": "00074000130a"}, id="bin_with_letter"),
        pytest.param({"sha256": "abc"}, id="short_sha256"),
        pytest.param({"version": 0}, id="version_zero"),
        pytest.param({"page_count": -1}, id="negative_page_count"),
        pytest.param({"warnings_count": -1}, id="negative_warnings_count"),
    ],
)
def test_document_rejects_invalid_values(conn: sa.Connection, columns):
    user_id = add_user(conn)

    with pytest.raises(sa.exc.IntegrityError):
        add_document(conn, user_id, **columns)


@pytest.mark.no_auth
def test_document_defaults(conn: sa.Connection):
    user_id = add_user(conn)
    document_id = add_document(conn, user_id)

    row = (
        conn.execute(
            sa.text(
                "SELECT version, run_number, attempts, warnings_count, fields, "
                "created_at IS NOT NULL AS has_created_at FROM documents WHERE id = :id"
            ),
            {"id": document_id},
        )
        .mappings()
        .one()
    )

    assert dict(row) == {
        "version": 1,
        "run_number": 1,
        "attempts": 0,
        "warnings_count": 0,
        "fields": {},
        "has_created_at": True,
    }


@pytest.mark.no_auth
def test_lines_are_deleted_with_their_document(conn: sa.Connection):
    document_id = add_document(conn, add_user(conn))
    add_line(conn, document_id, position=1, name="молоко")
    add_line(conn, document_id, position=2, name="хлеб")

    conn.execute(sa.text("DELETE FROM documents WHERE id = :id"), {"id": document_id})

    assert count(conn, "document_lines") == 0


@pytest.mark.no_auth
def test_deleting_a_user_removes_documents_and_their_journal(conn: sa.Connection):
    user_id = add_user(conn)
    document_id = add_document(conn, user_id)
    add_line(conn, document_id)
    insert(
        conn,
        "document_audit",
        owner_id=user_id,
        document_id=document_id,
        actor="user",
        action="created",
    )

    conn.execute(sa.text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    assert count(conn, "documents") == 0
    assert count(conn, "document_lines") == 0
    assert count(conn, "document_audit") == 0


@pytest.mark.no_auth
def test_audit_outlives_the_deleted_document(conn: sa.Connection):
    """PRD §7.9: записи журнала сохраняются после удаления документа."""
    user_id = add_user(conn)
    document_id = add_document(conn, user_id)
    insert(
        conn,
        "document_audit",
        owner_id=user_id,
        document_id=document_id,
        actor="user",
        action="created",
    )

    conn.execute(sa.text("DELETE FROM documents WHERE id = :id"), {"id": document_id})

    remaining = conn.execute(sa.text("SELECT document_id FROM document_audit")).all()
    assert [row[0] for row in remaining] == [document_id]


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "action",
    [
        "created",
        "recognized",
        "type_changed",
        "field_changed",
        "line_added",
        "line_deleted",
        "confirmed",
        "unconfirmed",
        "reprocessed",
        "notification_sent",
        "deleted",
        "telegram_linked",
        "telegram_unlinked",
    ],
)
def test_audit_accepts_every_action_of_the_prd(conn: sa.Connection, action):
    user_id = add_user(conn)

    insert(conn, "document_audit", owner_id=user_id, actor="system", action=action)

    assert count(conn, "document_audit") == 1


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "columns",
    [
        pytest.param({"action": "edited"}, id="unknown_action"),
        pytest.param({"actor": "admin"}, id="unknown_actor"),
    ],
)
def test_audit_rejects_invalid_values(conn: sa.Connection, columns):
    user_id = add_user(conn)
    values = {"owner_id": user_id, "actor": "user", "action": "created"} | columns

    with pytest.raises(sa.exc.IntegrityError):
        insert(conn, "document_audit", **values)


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "columns",
    [
        pytest.param({"position": 0}, id="position_zero"),
        pytest.param({"quantity": 0}, id="zero_quantity"),
        pytest.param({"qty_to_release": 0}, id="zero_qty_to_release"),
        pytest.param({"price": -1}, id="negative_price"),
        pytest.param({"amount": -1}, id="negative_amount"),
        pytest.param({"discount": -1}, id="negative_discount"),
        pytest.param({"vat_amount": -1}, id="negative_vat_amount"),
        pytest.param({"vat_rate": "vat99"}, id="unknown_vat_rate"),
        pytest.param({"category_id": 999}, id="unknown_category"),
    ],
)
def test_line_rejects_invalid_values(conn: sa.Connection, columns):
    document_id = add_document(conn, add_user(conn))

    with pytest.raises(sa.exc.IntegrityError):
        add_line(conn, document_id, **columns)


@pytest.mark.no_auth
def test_line_positions_are_unique_within_a_document(conn: sa.Connection):
    document_id = add_document(conn, add_user(conn))
    other_id = add_document(conn, add_user(conn, "other@mail.com"))
    add_line(conn, document_id, position=1)
    add_line(conn, other_id, position=1)

    with pytest.raises(sa.exc.IntegrityError):
        # Уникальность проверяется в конце транзакции, поэтому ошибка видна при фиксации.
        add_line(conn, document_id, position=1)
        conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))


@pytest.mark.no_auth
def test_lines_can_swap_positions_in_one_transaction(conn: sa.Connection):
    """Перестановка строк при правке документа не должна упираться в уникальность."""
    document_id = add_document(conn, add_user(conn))
    first = add_line(conn, document_id, position=1, name="первая")
    second = add_line(conn, document_id, position=2, name="вторая")

    conn.execute(
        sa.text(
            "UPDATE document_lines SET position = 3 - position WHERE document_id = :id"
        ),
        {"id": document_id},
    )
    conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    rows: list[int] = list(
        conn.execute(
            sa.text("SELECT id FROM document_lines ORDER BY position")
        ).scalars()
    )
    assert rows == [second, first]


@pytest.mark.no_auth
def test_check_result_is_unique_per_document(conn: sa.Connection):
    document_id = add_document(conn, add_user(conn))
    insert(
        conn,
        "document_checks",
        document_id=document_id,
        code="LINES_TOTAL",
        result="passed",
    )

    with pytest.raises(sa.exc.IntegrityError):
        insert(
            conn,
            "document_checks",
            document_id=document_id,
            code="LINES_TOTAL",
            result="failed",
        )


@pytest.mark.no_auth
def test_check_result_must_be_known(conn: sa.Connection):
    document_id = add_document(conn, add_user(conn))

    with pytest.raises(sa.exc.IntegrityError):
        insert(
            conn, "document_checks", document_id=document_id, code="X", result="maybe"
        )


@pytest.mark.no_auth
def test_page_numbers_are_unique_within_a_document(conn: sa.Connection):
    document_id = add_document(conn, add_user(conn))
    insert(conn, "document_pages", document_id=document_id, page_number=1)

    with pytest.raises(sa.exc.IntegrityError):
        insert(conn, "document_pages", document_id=document_id, page_number=1)


@pytest.mark.no_auth
def test_substring_search_ignores_case_for_russian_and_kazakh_letters(
    conn: sa.Connection,
):
    """Поиск по реестру (§6.15) идёт через ILIKE. Если у базы локаль C, он не отличает
    регистр у букв кроме латиницы, и «Қазақстан» не найдётся по «қазақстан»."""
    user_id = add_user(conn)
    document_id = add_document(
        conn, user_id, counterparty_name="ТОО «ҚАЗАҚСТАН ҰЛТТЫҚ ӘҢГІМЕ ӨНІМ»"
    )

    found: list[int] = list(
        conn.execute(
            sa.text("SELECT id FROM documents WHERE counterparty_name ILIKE :pattern"),
            {"pattern": "%қазақстан ұлттық әңгіме өнім%"},
        ).scalars()
    )

    assert found == [document_id]


@pytest.mark.no_auth
def test_trigram_extension_is_installed(conn: sa.Connection):
    assert (
        conn.execute(
            sa.text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
        ).first()
        is not None
    )
