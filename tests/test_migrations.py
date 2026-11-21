"""Проверки миграций, которые меняют данные.

Миграция запускается прямо в тесте, внутри транзакции, которая в конце откатывается.
Так тест не трогает таблицу alembic_version и не мешает остальным тестам, а
Postgres умеет откатывать и DDL (DROP INDEX, CREATE INDEX).
"""

import importlib.util
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime, timezone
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


# --- Перенос receipts и items в документы (задача 1.3) ---

MOVE = "move_receipts_to_documents"
OLD_TABLES = {"receipts", "items"}
UTC = timezone.utc  # noqa: UP017


def to_old_schema(conn: sa.Connection) -> ModuleType:
    """Возвращает базу к виду до переноса: пустые receipts и items на месте."""
    migration = load_migration(MOVE)
    run(conn, migration.downgrade)
    assert OLD_TABLES <= table_names(conn)
    return migration


def add_category(conn: sa.Connection, name: str) -> int:
    return insert(conn, "categories", name=name)


def add_receipt(conn: sa.Connection, user_id: int, **columns: object) -> int:
    values: dict[str, object] = {
        "user_id": user_id,
        "purchased_at": datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
    }
    return insert(conn, "receipts", **(values | columns))


def add_item(conn: sa.Connection, receipt_id: int, **columns: object) -> int:
    values: dict[str, object] = {"receipt_id": receipt_id, "name": "товар", "price": 1}
    return insert(conn, "items", **(values | columns))


def snapshot_old(conn: sa.Connection) -> tuple[list[tuple], list[tuple]]:
    receipts = conn.execute(
        sa.text(
            "SELECT id, user_id, purchased_at, total, shop FROM receipts ORDER BY id"
        )
    ).all()
    items = conn.execute(
        sa.text(
            "SELECT id, receipt_id, name, price, category_id FROM items ORDER BY id"
        )
    ).all()
    return [tuple(row) for row in receipts], [tuple(row) for row in items]


def seed_old_receipts(conn: sa.Connection) -> dict[str, int]:
    """Чеки двух пользователей: с итогом и без, с магазином и без, с категориями и без."""
    owner = add_user(conn, "owner@mail.com")
    other = add_user(conn, "other@mail.com")
    food = add_category(conn, "еда")
    home = add_category(conn, "дом")

    ids = {"owner": owner, "other": other}
    # 20:00 UTC 1 марта это уже 2 марта по Алматы.
    ids["r1"] = add_receipt(
        conn,
        owner,
        purchased_at=datetime(2026, 3, 1, 20, 0, tzinfo=UTC),
        total=Decimal("650.00"),
        shop="ТОО Магнум",
    )
    ids["i1"] = add_item(
        conn, ids["r1"], name="молоко", price=Decimal("450.00"), category_id=food
    )
    ids["i2"] = add_item(conn, ids["r1"], name="хлеб", price=Decimal("200.00"))
    ids["r2"] = add_receipt(
        conn,
        owner,
        purchased_at=datetime(2026, 3, 5, 9, 0, 0, 123456, tzinfo=UTC),
        total=Decimal("100.00"),
        shop=None,
    )
    ids["i3"] = add_item(
        conn, ids["r2"], name="мыло", price=Decimal("100.00"), category_id=home
    )
    ids["r3"] = add_receipt(
        conn,
        owner,
        purchased_at=datetime(2026, 3, 6, 9, 0, tzinfo=UTC),
        total=None,
        shop="Аптека",
    )
    ids["i4"] = add_item(
        conn, ids["r3"], name="аспирин", price=Decimal("55.50"), category_id=food
    )
    ids["r4"] = add_receipt(
        conn,
        other,
        purchased_at=datetime(2026, 4, 1, tzinfo=UTC),
        total=Decimal("10.00"),
        shop="Чужой",
    )
    ids["i5"] = add_item(
        conn, ids["r4"], name="чужое", price=Decimal("10.00"), category_id=food
    )
    ids["r5"] = add_receipt(
        conn,
        owner,
        purchased_at=datetime(2026, 3, 7, 9, 0, tzinfo=UTC),
        total=Decimal("0.00"),
        shop="Пустой",
    )
    return ids


def document_rows(conn: sa.Connection) -> dict[int, dict]:
    rows = (
        conn.execute(
            sa.text(
                "SELECT id, user_id, type, status, source, doc_number, doc_date, issued_at, "
                "counterparty_name, counterparty_bin, fiscal_sign, total, vat_total, "
                "confirmed_at, confirmed_by, version, created_at, fields "
                "FROM documents ORDER BY id"
            )
        )
        .mappings()
        .all()
    )
    return {row["id"]: dict(row) for row in rows}


@pytest.mark.no_auth
def test_receipts_become_documents_with_the_same_ids(conn: sa.Connection):
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)

    run(conn, migration.upgrade)

    assert not OLD_TABLES & table_names(conn)
    documents = document_rows(conn)
    assert list(documents) == [ids["r1"], ids["r2"], ids["r3"], ids["r4"], ids["r5"]]

    first = documents[ids["r1"]]
    assert (first["user_id"], first["type"], first["source"]) == (
        ids["owner"],
        "receipt",
        "manual",
    )
    assert first["status"] == "verified"
    assert first["version"] == 1
    assert first["fields"] == {
        "seller_name": {"value": "ТОО Магнум", "confidence": 1.0, "source": "user"},
        "issued_at": {
            "value": "2026-03-02T01:00:00+05:00",
            "confidence": 1.0,
            "source": "user",
        },
        "total": {"value": "650.00", "confidence": 1.0, "source": "user"},
    }
    # Колонки реестра совпадают с полями. Дата чека местная: 2 марта, а не 1 марта по UTC.
    assert first["counterparty_name"] == "ТОО Магнум"
    assert first["total"] == Decimal("650.00")
    assert first["doc_date"] == date(2026, 3, 2)
    assert first["issued_at"] == datetime(2026, 3, 1, 20, 0, tzinfo=UTC)
    assert first["doc_number"] is None
    assert first["counterparty_bin"] is None
    assert first["confirmed_at"] is not None
    assert first["confirmed_by"] == ids["owner"]
    # Новой даты поступления у старого чека нет, порядок списка сохраняется по дате чека.
    assert first["created_at"] == datetime(2026, 3, 1, 20, 0, tzinfo=UTC)

    assert documents[ids["r4"]]["user_id"] == ids["other"]
    assert documents[ids["r4"]]["confirmed_by"] == ids["other"]


@pytest.mark.no_auth
def test_receipt_without_a_shop_has_no_seller(conn: sa.Connection):
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)

    run(conn, migration.upgrade)

    second = document_rows(conn)[ids["r2"]]
    assert "seller_name" not in second["fields"]
    assert second["counterparty_name"] is None
    # Микросекунды сохраняются так же, как их записывает приложение.
    assert second["fields"]["issued_at"]["value"] == "2026-03-05T14:00:00.123456+05:00"


@pytest.mark.no_auth
def test_blank_shop_is_not_a_seller(conn: sa.Connection):
    migration = to_old_schema(conn)
    owner = add_user(conn)
    receipt_id = add_receipt(conn, owner, total=Decimal("5.00"), shop="   ")

    run(conn, migration.upgrade)

    document = document_rows(conn)[receipt_id]
    assert "seller_name" not in document["fields"]
    assert document["counterparty_name"] is None


@pytest.mark.no_auth
def test_receipt_without_a_total_goes_to_review(conn: sa.Connection):
    """Итог обязателен для подтверждения, поэтому такой чек не может быть «проверен»."""
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)

    run(conn, migration.upgrade)

    third = document_rows(conn)[ids["r3"]]
    assert third["status"] == "needs_review"
    assert "total" not in third["fields"]
    assert third["total"] is None
    assert third["confirmed_at"] is None
    assert third["confirmed_by"] is None
    assert third["fields"]["seller_name"]["value"] == "Аптека"


@pytest.mark.no_auth
def test_items_become_lines_with_the_same_ids(conn: sa.Connection):
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)
    food: int = conn.execute(
        sa.text("SELECT id FROM categories WHERE name = 'еда'")
    ).scalar_one()

    run(conn, migration.upgrade)

    lines = (
        conn.execute(
            sa.text(
                "SELECT id, document_id, position, name, quantity, price, amount, discount, "
                "vat_rate, vat_amount, category_id, confidence, sources "
                "FROM document_lines ORDER BY id"
            )
        )
        .mappings()
        .all()
    )
    assert [line["id"] for line in lines] == [
        ids[k] for k in ("i1", "i2", "i3", "i4", "i5")
    ]
    milk, bread, soap, aspirin, foreign = lines

    assert milk["document_id"] == ids["r1"]
    assert (milk["position"], bread["position"]) == (1, 2)
    assert milk["name"] == "молоко"
    # Количества у старых позиций не было: одна штука, цена за единицу равна сумме строки.
    assert milk["quantity"] == Decimal("1.000")
    assert milk["price"] == milk["amount"] == Decimal("450.00")
    assert milk["category_id"] == food
    assert milk["discount"] is None
    assert milk["vat_rate"] is None
    assert milk["vat_amount"] is None
    assert milk["confidence"] == {
        "name": 1.0,
        "quantity": 1.0,
        "price": 1.0,
        "amount": 1.0,
        "category_id": 1.0,
    }
    assert milk["sources"] == {
        "name": "user",
        "quantity": "user",
        "price": "user",
        "amount": "user",
        "category_id": "user",
    }
    assert bread["category_id"] is None
    assert "category_id" not in bread["confidence"]
    assert "category_id" not in bread["sources"]
    assert (soap["document_id"], soap["position"]) == (ids["r2"], 1)
    assert aspirin["price"] == Decimal("55.50")
    assert foreign["document_id"] == ids["r4"]


@pytest.mark.no_auth
def test_receipt_without_items_has_no_lines(conn: sa.Connection):
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)

    run(conn, migration.upgrade)

    assert (
        conn.execute(
            sa.text("SELECT count(*) FROM document_lines WHERE document_id = :id"),
            {"id": ids["r5"]},
        ).scalar_one()
        == 0
    )
    assert document_rows(conn)[ids["r5"]]["status"] == "verified"


@pytest.mark.no_auth
def test_every_migrated_document_is_journaled_by_the_system(conn: sa.Connection):
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)

    run(conn, migration.upgrade)

    rows = conn.execute(
        sa.text(
            "SELECT owner_id, document_id, actor, action, details FROM document_audit "
            "ORDER BY document_id"
        )
    ).all()
    assert [tuple(row) for row in rows] == [
        (
            ids["other" if key == "r4" else "owner"],
            ids[key],
            "system",
            "created",
            {"source": "manual", "migrated_from": "receipts"},
        )
        for key in ("r1", "r2", "r3", "r4", "r5")
    ]


@pytest.mark.no_auth
def test_category_statistics_are_the_same_before_and_after(conn: sa.Connection):
    migration = to_old_schema(conn)
    seed_old_receipts(conn)
    window = {
        "start": datetime(2026, 3, 2, tzinfo=UTC),
        "end": datetime(2026, 4, 1, tzinfo=UTC),
    }

    before = conn.execute(
        sa.text(
            "SELECT r.user_id, c.name, sum(i.price), count(i.id) FROM items i "
            "JOIN receipts r ON i.receipt_id = r.id LEFT JOIN categories c ON i.category_id = c.id "
            "WHERE r.purchased_at >= :start AND r.purchased_at < :end "
            "GROUP BY r.user_id, c.name ORDER BY 1, 2 NULLS LAST"
        ),
        window,
    ).all()
    before_all = conn.execute(
        sa.text(
            "SELECT r.user_id, c.name, sum(i.price), count(i.id) FROM items i "
            "JOIN receipts r ON i.receipt_id = r.id LEFT JOIN categories c ON i.category_id = c.id "
            "GROUP BY r.user_id, c.name ORDER BY 1, 2 NULLS LAST"
        )
    ).all()

    run(conn, migration.upgrade)

    # Чек без итога стал «требует проверки», а старая статистика считала все чеки:
    # поэтому сравнение идёт по двум статусам, как со включённым include_unverified.
    new_sql = (
        "SELECT d.user_id, c.name, sum(l.amount), count(l.id) FROM document_lines l "
        "JOIN documents d ON l.document_id = d.id LEFT JOIN categories c ON l.category_id = c.id "
        "WHERE d.type = 'receipt' AND d.status IN ('verified', 'needs_review') {where} "
        "GROUP BY d.user_id, c.name ORDER BY 1, 2 NULLS LAST"
    )
    after = conn.execute(
        sa.text(
            new_sql.format(where="AND d.issued_at >= :start AND d.issued_at < :end")
        ),
        window,
    ).all()
    after_all = conn.execute(sa.text(new_sql.format(where=""))).all()

    assert before and before_all
    assert after == before
    assert after_all == before_all


@pytest.mark.no_auth
def test_new_documents_get_ids_after_the_migrated_ones(conn: sa.Connection):
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)

    run(conn, migration.upgrade)

    new_document = add_document(conn, ids["owner"])
    new_line = add_line(conn, new_document)
    assert new_document > max(ids["r1"], ids["r2"], ids["r3"], ids["r4"], ids["r5"])
    assert new_line > max(ids["i1"], ids["i2"], ids["i3"], ids["i4"], ids["i5"])


@pytest.mark.no_auth
def test_migration_of_an_empty_database(conn: sa.Connection):
    migration = to_old_schema(conn)

    run(conn, migration.upgrade)

    assert not OLD_TABLES & table_names(conn)
    assert count(conn, "documents") == 0
    assert count(conn, "document_audit") == 0
    add_document(conn, add_user(conn))  # последовательности в порядке


@pytest.mark.no_auth
def test_downgrade_brings_back_the_same_receipts_and_items(conn: sa.Connection):
    migration = to_old_schema(conn)
    seed_old_receipts(conn)
    before = snapshot_old(conn)
    assert before[0] and before[1]
    run(conn, migration.upgrade)

    run(conn, migration.downgrade)

    assert snapshot_old(conn) == before
    assert count(conn, "documents") == 0
    assert count(conn, "document_lines") == 0
    assert count(conn, "document_audit") == 0


@pytest.mark.no_auth
def test_downgrade_restores_the_old_constraints(conn: sa.Connection):
    migration = to_old_schema(conn)

    names: set[str] = set(
        conn.execute(
            sa.text(
                "SELECT conname FROM pg_constraint WHERE conrelid IN "
                "('receipts'::regclass, 'items'::regclass) "
                "UNION SELECT indexname FROM pg_indexes WHERE tablename IN ('receipts', 'items')"
            )
        ).scalars()
    )

    assert {
        "receipts_pkey",
        "receipts_total_check",
        "fk_receipts_users",
        "idx_receipts_user_id",
        "idx_receipts_purchased_at",
        "items_pkey",
        "items_name_check",
        "items_price_check",
        "items_receipt_id_fkey",
        "items_category_id_fkey",
        "idx_items_receipt_id",
        "idx_items_category_id",
    } <= names
    del migration


@pytest.mark.no_auth
def test_old_receipts_are_removed_with_their_owner_after_downgrade(
    conn: sa.Connection,
):
    migration = to_old_schema(conn)
    ids = seed_old_receipts(conn)
    run(conn, migration.upgrade)
    run(conn, migration.downgrade)

    conn.execute(sa.text("DELETE FROM users WHERE id = :id"), {"id": ids["owner"]})

    receipts, items = snapshot_old(conn)
    assert [row[0] for row in receipts] == [ids["r4"]]
    assert [row[0] for row in items] == [ids["i5"]]


@pytest.mark.no_auth
def test_downgrade_keeps_documents_that_are_not_manual_receipts(conn: sa.Connection):
    migration = to_old_schema(conn)
    owner = add_user(conn)
    run(conn, migration.upgrade)
    z2 = add_document(conn, owner, type="z2")
    uploaded = add_document(
        conn, owner, source="web", status="uploaded", sha256="a" * 64
    )
    manual = add_document(
        conn, owner, issued_at=datetime(2026, 3, 1, tzinfo=UTC), total=1
    )
    add_line(conn, manual, name="x", amount=1)
    for document_id in (z2, uploaded, manual):
        insert(
            conn,
            "document_audit",
            owner_id=owner,
            document_id=document_id,
            actor="user",
            action="created",
        )

    run(conn, migration.downgrade)

    assert sorted(document_rows(conn)) == sorted([z2, uploaded])
    audit_ids: Iterable[int] = conn.execute(
        sa.text("SELECT document_id FROM document_audit ORDER BY document_id")
    ).scalars()
    assert sorted(audit_ids) == sorted([z2, uploaded])
    assert [row[0] for row in snapshot_old(conn)[0]] == [manual]


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "document, line",
    [
        pytest.param({"issued_at": None}, {"name": "x", "amount": 1}, id="no_date"),
        pytest.param({}, {"name": "x"}, id="line_without_amount"),
        pytest.param({}, {"name": "x", "amount": 0}, id="line_with_zero_amount"),
        pytest.param({}, {"amount": 5}, id="line_without_name"),
        pytest.param({}, {"name": "   ", "amount": 5}, id="line_with_blank_name"),
        pytest.param(
            {"total": 10**8}, {"name": "x", "amount": 1}, id="total_too_large"
        ),
        pytest.param({}, {"name": "x", "amount": 10**8}, id="line_amount_too_large"),
    ],
)
def test_downgrade_refuses_documents_that_do_not_fit_the_old_tables(
    conn: sa.Connection, document, line
):
    migration = to_old_schema(conn)
    owner = add_user(conn)
    run(conn, migration.upgrade)
    values = {"issued_at": datetime(2026, 3, 1, tzinfo=UTC), "total": 1} | document
    bad = add_document(conn, owner, **values)
    add_line(conn, bad, **line)
    fine = add_document(
        conn, owner, issued_at=datetime(2026, 3, 2, tzinfo=UTC), total=1
    )
    add_line(conn, fine, name="x", amount=1)

    with pytest.raises(RuntimeError) as error:
        run(conn, migration.downgrade)

    message = str(error.value)
    assert "ничего не изменено" in message
    assert f"документ {bad}" in message
    assert f"документ {fine}" not in message
    # Данные не тронуты, старые таблицы не создавались.
    assert sorted(document_rows(conn)) == sorted([bad, fine])
    assert not OLD_TABLES & table_names(conn)
