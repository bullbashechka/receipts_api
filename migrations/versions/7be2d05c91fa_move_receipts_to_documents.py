"""move receipts to documents

Revision ID: 7be2d05c91fa
Revises: a41f7c9d2b86
Create Date: 2026-11-21 17:05:41.620318

Переносит чеки из receipts и items в документы и удаляет старые таблицы (PRD §6.19).

upgrade:
- Каждый чек становится документом типа receipt с источником manual. У документа тот же id,
  что был у чека, у строки тот же id, что был у позиции. Последовательности сдвигаются за
  самый большой id, поэтому новые документы не конфликтуют с перенесёнными, а downgrade
  возвращает данные в точности.
- shop -> seller_name, purchased_at -> issued_at (в APP_TIMEZONE, как пишет приложение),
  total -> total. Уверенность 1,0, источник user. Пустой магазин не переносится.
- Чек с итогом становится «проверен». Итог обязателен для подтверждения (PRD §6.12), поэтому
  чек без итога становится «требует проверки»: человек его дополнит и подтвердит.
- Позиция становится строкой: quantity = 1, price и amount равны старой цене.
- Даты создания и изменения равны дате чека. У старых чеков даты поступления нет, а так
  список по умолчанию (новые сверху) сохраняет прежний порядок по дате чека.
- В журнал пишется запись «создан» от system с пометкой migrated_from.
- receipts и items удаляются.

downgrade:
- Возвращает receipts и items из документов типа receipt с источником manual. Накладные З-2 и
  загруженные документы в старые таблицы не помещаются и остаются в documents.
- Документы, которые не помещаются в старые таблицы (нет даты чека, у строки нет названия или
  суммы больше нуля, число не влезает в NUMERIC(10,2)), миграцию останавливают: ничего не
  меняется, сообщение называет номера документов, исправлять их должен человек.
- Перенесённые документы и их записи журнала удаляются.

Миграция не импортирует код приложения: схема приложения будет меняться, а эта миграция
должна всегда делать то же самое. Часовой пояс она читает из APP_TIMEZONE сама.
"""

import json
import os
from collections.abc import Sequence
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op
from pydantic import AwareDatetime, TypeAdapter

# revision identifiers, used by Alembic.
revision: str = "7be2d05c91fa"
down_revision: str | Sequence[str] | None = "a41f7c9d2b86"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEFAULT_TIMEZONE = "Asia/Almaty"
SERIAL_MAX = 2_147_483_647  # предел INTEGER у старых receipts.id и items.id
NUMERIC_10_2_LIMIT = 100_000_000  # NUMERIC(10,2) хранит значения меньше этого

# Так же, как приложение записывает момент времени в documents.fields.
MOMENT = TypeAdapter(AwareDatetime)


def user_value(value: Any) -> dict[str, Any]:
    return {"value": value, "confidence": 1.0, "source": "user"}


def reset_sequence(table: str) -> None:
    """Следующий id таблицы будет больше самого большого из имеющихся."""
    op.execute(
        f"""
        SELECT setval(
            pg_get_serial_sequence('{table}', 'id'),
            COALESCE((SELECT max(id) FROM {table}), 1),
            (SELECT max(id) IS NOT NULL FROM {table})
        )
        """
    )


def upgrade() -> None:
    bind = op.get_bind()
    timezone = ZoneInfo(os.environ.get("APP_TIMEZONE", DEFAULT_TIMEZONE).strip())

    receipts = bind.execute(
        sa.text(
            "SELECT id, user_id, purchased_at, total, shop FROM receipts ORDER BY id"
        )
    ).all()
    items = bind.execute(
        sa.text(
            "SELECT id, receipt_id, name, price, category_id FROM items "
            "ORDER BY receipt_id, id"
        )
    ).all()

    documents: list[dict[str, Any]] = []
    audit: list[dict[str, Any]] = []

    for receipt in receipts:
        local_time = receipt.purchased_at.astimezone(timezone)
        shop = (receipt.shop or "").strip()
        verified = receipt.total is not None

        fields: dict[str, Any] = {
            "issued_at": user_value(MOMENT.dump_python(local_time, mode="json"))
        }
        if shop:
            fields["seller_name"] = user_value(shop)
        if verified:
            fields["total"] = user_value(str(receipt.total))

        documents.append(
            {
                "id": receipt.id,
                "user_id": receipt.user_id,
                "status": "verified" if verified else "needs_review",
                "verified": verified,
                "confirmed_by": receipt.user_id if verified else None,
                "fields": json.dumps(fields),
                "doc_date": local_time.date(),
                "issued_at": receipt.purchased_at,
                "counterparty_name": shop or None,
                "total": receipt.total,
            }
        )
        audit.append(
            {
                "owner_id": receipt.user_id,
                "document_id": receipt.id,
                "details": json.dumps(
                    {"source": "manual", "migrated_from": "receipts"}
                ),
            }
        )

    if documents:
        bind.execute(
            sa.text(
                """
                INSERT INTO documents (
                    id, user_id, type, status, source, fields, doc_date, issued_at,
                    counterparty_name, total, created_at, updated_at,
                    confirmed_at, confirmed_by
                )
                VALUES (
                    :id, :user_id, 'receipt', :status, 'manual', CAST(:fields AS jsonb),
                    :doc_date, :issued_at, :counterparty_name, :total,
                    :issued_at, :issued_at,
                    CASE WHEN CAST(:verified AS boolean) THEN now() END, :confirmed_by
                )
                """
            ),
            documents,
        )
        bind.execute(
            sa.text(
                """
                INSERT INTO document_audit (owner_id, document_id, actor, action, details)
                VALUES (:owner_id, :document_id, 'system', 'created', CAST(:details AS jsonb))
                """
            ),
            audit,
        )

    lines: list[dict[str, Any]] = []
    position_in_receipt: dict[int, int] = {}

    for item in items:
        position = position_in_receipt.get(item.receipt_id, 0) + 1
        position_in_receipt[item.receipt_id] = position

        name = item.name.strip() or None
        values: dict[str, Any] = {
            "quantity": 1,
            "price": str(item.price),
            "amount": str(item.price),
        }
        if name is not None:
            values["name"] = name
        if item.category_id is not None:
            values["category_id"] = item.category_id

        lines.append(
            {
                "id": item.id,
                "document_id": item.receipt_id,
                "position": position,
                "name": name,
                "price": item.price,
                "category_id": item.category_id,
                "confidence": json.dumps(dict.fromkeys(values, 1.0)),
                "sources": json.dumps(dict.fromkeys(values, "user")),
            }
        )

    if lines:
        bind.execute(
            sa.text(
                """
                INSERT INTO document_lines (
                    id, document_id, position, name, quantity, price, amount,
                    category_id, confidence, sources
                )
                VALUES (
                    :id, :document_id, :position, :name, 1, :price, :price,
                    :category_id, CAST(:confidence AS jsonb), CAST(:sources AS jsonb)
                )
                """
            ),
            lines,
        )

    reset_sequence("documents")
    reset_sequence("document_lines")

    op.execute("DROP TABLE items")
    op.execute("DROP TABLE receipts")


def downgrade() -> None:
    bind = op.get_bind()

    misfits: list[int] = list(
        bind.execute(
            sa.text(
                f"""
                SELECT d.id FROM documents d
                WHERE d.type = 'receipt' AND d.source = 'manual'
                AND (
                    d.issued_at IS NULL
                    OR d.total >= {NUMERIC_10_2_LIMIT}
                    OR d.id > {SERIAL_MAX}
                    OR EXISTS (
                        SELECT 1 FROM document_lines l
                        WHERE l.document_id = d.id
                        AND NOT COALESCE(
                            l.name IS NOT NULL AND length(trim(l.name)) > 0
                            AND l.amount IS NOT NULL AND l.amount > 0
                            AND l.amount < {NUMERIC_10_2_LIMIT}
                            AND l.id <= {SERIAL_MAX},
                            false
                        )
                    )
                )
                ORDER BY d.id
                """
            )
        ).scalars()
    )

    if misfits:
        listed = "\n".join(f"  - документ {document_id}" for document_id in misfits)
        raise RuntimeError(
            "Миграция остановлена, ничего не изменено: есть чеки ручного ввода, которые "
            "не помещаются в старые таблицы receipts и items. В старых таблицах у чека "
            "обязательна дата, у позиции обязательны название и сумма больше нуля, а "
            "суммы не могут быть больше 99 999 999,99.\n"
            f"Документы:\n{listed}\n"
            "Исправьте или удалите их и запустите миграцию снова."
        )

    op.execute("""
        CREATE TABLE receipts (
            id SERIAL PRIMARY KEY,
            purchased_at TIMESTAMPTZ NOT NULL,
            total NUMERIC(10,2) CONSTRAINT receipts_total_check CHECK (total >= 0),
            shop TEXT,
            user_id INTEGER NOT NULL,
            CONSTRAINT fk_receipts_users
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """)
    op.execute("CREATE INDEX idx_receipts_user_id ON receipts (user_id)")
    op.execute("CREATE INDEX idx_receipts_purchased_at ON receipts (purchased_at)")

    op.execute("""
        CREATE TABLE items (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL
                CONSTRAINT items_name_check CHECK (length(trim(name)) > 0),
            price NUMERIC(10,2) NOT NULL
                CONSTRAINT items_price_check CHECK (price > 0),
            receipt_id INTEGER NOT NULL
                CONSTRAINT items_receipt_id_fkey
                    REFERENCES receipts (id) ON DELETE CASCADE,
            category_id INTEGER
                CONSTRAINT items_category_id_fkey REFERENCES categories (id)
        )
    """)
    op.execute("CREATE INDEX idx_items_receipt_id ON items (receipt_id)")
    op.execute("CREATE INDEX idx_items_category_id ON items (category_id)")

    op.execute("""
        INSERT INTO receipts (id, purchased_at, total, shop, user_id)
        SELECT id, issued_at, total, counterparty_name, user_id
        FROM documents
        WHERE type = 'receipt' AND source = 'manual'
        ORDER BY id
    """)
    op.execute("""
        INSERT INTO items (id, name, price, receipt_id, category_id)
        SELECT l.id, l.name, l.amount, l.document_id, l.category_id
        FROM document_lines l
        JOIN documents d ON l.document_id = d.id
        WHERE d.type = 'receipt' AND d.source = 'manual'
        ORDER BY l.id
    """)

    reset_sequence("receipts")
    reset_sequence("items")

    op.execute("""
        DELETE FROM document_audit
        WHERE document_id IN (
            SELECT id FROM documents WHERE type = 'receipt' AND source = 'manual'
        )
    """)
    op.execute("DELETE FROM documents WHERE type = 'receipt' AND source = 'manual'")
