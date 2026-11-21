from collections import defaultdict
from collections.abc import Collection
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from documents import (
    LINE_COLUMNS,
    TRANSITIONS,
    CurrentLine,
    DocumentNotFoundError,
    LineRecord,
    PatchPlan,
    Status,
    StatusConflictError,
    expand_header,
    expand_line,
)
from logging_setup import get_request_id
from models import (
    AuditEntryOut,
    CategoryOut,
    DocumentListOut,
    DocumentOut,
    DocumentState,
    FieldValueOut,
    ItemOut,
    LineOut,
    ReceiptOut,
    Stat,
    UserLoginOut,
    UserOut,
    VatRateOut,
)


def save_receipt(
    conn: psycopg.Connection,
    items: list[tuple[str, Decimal, int | None]],
    total: Decimal | None,
    shop: str | None,
    purchased_at: datetime | None,
    user_id: int,
) -> int:

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO receipts (purchased_at, total, shop, user_id)
            VALUES (COALESCE(%s, now()), %s, %s, %s)
            RETURNING id
            """,
            (purchased_at, total, shop, user_id),
        )

        fetched_row = cur.fetchone()

        if fetched_row is None:
            raise RuntimeError("INSERT не вернул id")

        receipt_id = fetched_row[0]

        items_values_list = [
            (name, price, receipt_id, category_id) for name, price, category_id in items
        ]

        cur.executemany(
            """
            INSERT INTO items (name, price, receipt_id, category_id) 
            VALUES (%s, %s, %s, %s)
            """,
            items_values_list,
        )

    return receipt_id


def fetch_receipt(
    conn: psycopg.Connection, receipt_id: int, user_id: int
) -> ReceiptOut | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, purchased_at, total, shop
            FROM receipts
            WHERE id = %s
            AND user_id = %s
            """,
            (receipt_id, user_id),
        )

        receipt_row = cur.fetchone()

        if receipt_row is None:
            return None

        cur.execute(
            """
            SELECT i.name, i.price, c.name AS category_name
            FROM items i
            LEFT JOIN categories c ON i.category_id = c.id
            WHERE i.receipt_id = %s 
            ORDER BY i.id
            """,
            (receipt_id,),
        )

        items_rows = cur.fetchall()

    items = [ItemOut(**item_row) for item_row in items_rows]

    return ReceiptOut(**receipt_row, items=items)


def fetch_receipts(
    conn: psycopg.Connection,
    limit: int,
    offset: int,
    user_id: int,
) -> list[ReceiptOut]:

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, shop, total, purchased_at
            FROM receipts
            WHERE user_id = %s
            ORDER BY purchased_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            (user_id, limit, offset),
        )

        receipts_dicts = cur.fetchall()

        if not receipts_dicts:
            return []

        receipts_ids = [receipt_dict["id"] for receipt_dict in receipts_dicts]

        cur.execute(
            """
            SELECT i.receipt_id, i.name, i.price, c.name AS category_name
            FROM items i
            LEFT JOIN categories c ON i.category_id = c.id
            WHERE i.receipt_id = ANY(%s)
            ORDER BY i.receipt_id, i.id
            """,
            (receipts_ids,),
        )

        items_dicts = cur.fetchall()

    items_by_receipt: dict[int, list[ItemOut]] = defaultdict(list)

    for item_dict in items_dicts:
        receipt_id = item_dict.pop("receipt_id")
        items_by_receipt[receipt_id].append(ItemOut(**item_dict))

    result = [
        ReceiptOut(**receipt_dict, items=items_by_receipt.get(receipt_dict["id"], []))
        for receipt_dict in receipts_dicts
    ]

    return result


def patch_receipt_fields(
    conn: psycopg.Connection, receipt_id: int, user_id: int, fields: dict
) -> bool:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
                SELECT shop, total, purchased_at FROM receipts
                WHERE id = %s 
                AND user_id = %s 
                FOR UPDATE
        """,
            (receipt_id, user_id),
        )
        current_fields = cur.fetchone()
    if current_fields is None:
        return False
    current_fields.update(fields)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE receipts 
            SET shop = %s, total = %s, purchased_at = %s
            WHERE id = %s
        """,
            (
                current_fields["shop"],
                current_fields["total"],
                current_fields["purchased_at"],
                receipt_id,
            ),
        )

    return True


def patch_receipt_items(
    conn: psycopg.Connection,
    receipt_id: int,
    items: list[tuple[str, Decimal, int | None]],
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM items
            WHERE receipt_id = %s
            """,
            (receipt_id,),
        )

        items_values = [
            (name, price, receipt_id, category_id) for name, price, category_id in items
        ]

        cur.executemany(
            """
            INSERT INTO items (name, price, receipt_id, category_id)
            VALUES (%s,%s,%s,%s)
            """,
            items_values,
        )


def delete_receipt(conn: psycopg.Connection, receipt_id: int, user_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM receipts
            WHERE id = %s
            AND user_id = %s
        """,
            (receipt_id, user_id),
        )

        deleted = cur.rowcount == 1

    return deleted


def save_category(conn: psycopg.Connection, name: str) -> CategoryOut:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO categories (name)
            VALUES (%s)
            RETURNING id, name
            """,
            (name,),
        )

        created = cur.fetchone()

    if created is None:
        raise RuntimeError("INSERT не вернул строку")

    return CategoryOut(**created)


def fetch_categories(conn: psycopg.Connection) -> list[CategoryOut]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id, name FROM categories ORDER BY id")
        categories_dicts = cur.fetchall()
    return [CategoryOut(**category_dict) for category_dict in categories_dicts]


def fetch_categories_stats(
    conn: psycopg.Connection,
    period_start: datetime | None,
    period_end: datetime | None,
    user_id: int,
) -> list[Stat]:

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT c.name AS category_name, sum(i.price) AS total_expenses, count(i.id) AS items_count
            FROM items i
            LEFT JOIN categories c on i.category_id = c.id
            JOIN receipts r on i.receipt_id = r.id
            WHERE (%s::timestamptz IS NULL OR r.purchased_at >= %s)
            AND (%s::timestamptz IS NULL OR r.purchased_at < %s)
            AND r.user_id = %s
            GROUP BY c.name
            ORDER BY sum(i.price) DESC, c.name
        """,
            (period_start, period_start, period_end, period_end, user_id),
        )
        response = cur.fetchall()

    list_stats = [Stat(**stat) for stat in response]

    return list_stats


def save_user(
    conn: psycopg.Connection,
    email: str,
    password_hash: str,
) -> UserOut:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO users (email, password_hash)
            VALUES (%s, %s)
            RETURNING id
            """,
            (email, password_hash),
        )

        response = cur.fetchone()

        if response is None:
            raise RuntimeError("INSERT не вернул id")

        return UserOut(id=response["id"], email=email)


def get_user_by_email(conn: psycopg.Connection, email: str) -> UserLoginOut:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, password_hash
            FROM users
            WHERE email = %s
            LIMIT 1
            """,
            (email,),
        )

        fetched_row = cur.fetchone()

    if fetched_row is None:
        raise LookupError("Пользователь с таким email не найден")

    return UserLoginOut(**fetched_row)


def get_user_by_id(conn: psycopg.Connection, user_id: int) -> UserOut:

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, email
            FROM users
            WHERE id = %s
            LIMIT 1
            """,
            (user_id,),
        )

        fetched_row = cur.fetchone()

    if fetched_row is None:
        raise LookupError("Пользователь с таким id не найден")

    return UserOut(**fetched_row)


def save_refresh_token(
    conn: psycopg.Connection, token_hash: str, user_id: int, expires_at: datetime
) -> None:

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO refresh_tokens (user_id, token_hash, expires_at)
            VALUES (%s, %s, %s)
            """,
            (user_id, token_hash, expires_at),
        )


def pop_refresh_token(conn: psycopg.Connection, token_hash: str) -> int | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            DELETE FROM refresh_tokens
            WHERE token_hash = %s
            AND expires_at > now()
            RETURNING user_id
            """,
            (token_hash,),
        )
        fetched_row = cur.fetchone()

    if fetched_row is None:
        return None

    return fetched_row["user_id"]


def fetch_vat_rates(conn: psycopg.Connection) -> list[VatRateOut]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT code, name, percent, valid_from, valid_to
            FROM vat_rates
            ORDER BY percent DESC NULLS LAST, code
            """
        )
        rows = cur.fetchall()

    return [VatRateOut(**row) for row in rows]


def save_vat_rate(
    conn: psycopg.Connection,
    code: str,
    name: str,
    percent: Decimal | None,
    valid_from: date | None,
    valid_to: date | None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO vat_rates (code, name, percent, valid_from, valid_to)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (code, name, percent, valid_from, valid_to),
        )


def close_vat_rate(conn: psycopg.Connection, code: str, valid_to: date) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE vat_rates SET valid_to = %s WHERE code = %s",
            (valid_to, code),
        )

        return cur.rowcount == 1


_INSERT_LINE = (
    f"INSERT INTO document_lines (document_id, position, {', '.join(LINE_COLUMNS)}, "
    "confidence, sources) "
    f"VALUES ({', '.join(['%s'] * (len(LINE_COLUMNS) + 4))})"
)

_DOCUMENT_COLUMNS = (
    "id, type, status, source, version, created_at, updated_at, confirmed_at, "
    "warnings_count, fields"
)


def _jsonb(value: Any) -> Jsonb | None:
    """Пустое значение хранится как NULL, а не как JSON null."""
    return None if value is None else Jsonb(value)


def save_document(
    conn: psycopg.Connection,
    user_id: int,
    doc_type: str,
    source: str,
    status: str,
    fields: dict[str, Any],
    registry: dict[str, Any],
    lines: list[LineRecord],
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO documents (
                user_id, type, status, source, fields, doc_number, doc_date, issued_at,
                counterparty_name, counterparty_bin, fiscal_sign, total, vat_total
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                user_id,
                doc_type,
                status,
                source,
                Jsonb(fields),
                registry["doc_number"],
                registry["doc_date"],
                registry["issued_at"],
                registry["counterparty_name"],
                registry["counterparty_bin"],
                registry["fiscal_sign"],
                registry["total"],
                registry["vat_total"],
            ),
        )

        fetched_row = cur.fetchone()

        if fetched_row is None:
            raise RuntimeError("INSERT не вернул id")

        document_id = fetched_row[0]

        cur.executemany(
            _INSERT_LINE,
            [
                (
                    document_id,
                    position,
                    *(line.columns[column] for column in LINE_COLUMNS),
                    Jsonb(line.confidence),
                    Jsonb(line.sources),
                )
                for position, line in enumerate(lines, start=1)
            ],
        )

    return document_id


def _documents_out(
    cur: psycopg.Cursor[dict[str, Any]], rows: list[dict[str, Any]]
) -> list[DocumentOut]:
    """Собирает документы из строк documents. Строки всех документов берутся одним запросом."""
    if not rows:
        return []

    types = {row["id"]: row["type"] for row in rows}

    cur.execute(
        f"""
        SELECT id, document_id, position, confidence, sources, {", ".join(LINE_COLUMNS)}
        FROM document_lines
        WHERE document_id = ANY(%s)
        ORDER BY document_id, position
        """,
        (list(types),),
    )

    lines_by_document: dict[int, list[LineOut]] = defaultdict(list)

    for line in cur.fetchall():
        document_id = line["document_id"]
        expanded = expand_line(
            types[document_id], line, line["confidence"], line["sources"]
        )
        lines_by_document[document_id].append(
            LineOut(
                id=line["id"],
                position=line["position"],
                fields={code: FieldValueOut(**item) for code, item in expanded.items()},
            )
        )

    documents = []

    for row in rows:
        header = expand_header(row["type"], row["fields"])
        documents.append(
            DocumentOut(
                **{key: value for key, value in row.items() if key != "fields"},
                fields={code: FieldValueOut(**item) for code, item in header.items()},
                lines=lines_by_document.get(row["id"], []),
            )
        )

    return documents


def fetch_document(
    conn: psycopg.Connection, document_id: int, user_id: int
) -> DocumentOut | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_DOCUMENT_COLUMNS}
            FROM documents
            WHERE id = %s
            AND user_id = %s
            """,
            (document_id, user_id),
        )

        row = cur.fetchone()

        if row is None:
            return None

        (document,) = _documents_out(cur, [row])

    return document


def fetch_documents(
    conn: psycopg.Connection,
    user_id: int,
    doc_type: str | None,
    limit: int,
    offset: int,
) -> DocumentListOut:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_DOCUMENT_COLUMNS}
            FROM documents
            WHERE user_id = %s
            AND (%s::text IS NULL OR type = %s)
            ORDER BY created_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            (user_id, doc_type, doc_type, limit, offset),
        )

        rows = cur.fetchall()
        documents = _documents_out(cur, rows)

        cur.execute(
            """
            SELECT count(*) AS total_count
            FROM documents
            WHERE user_id = %s
            AND (%s::text IS NULL OR type = %s)
            """,
            (user_id, doc_type, doc_type),
        )

        counted = cur.fetchone()

    if counted is None:
        raise RuntimeError("count не вернул строку")

    return DocumentListOut(items=documents, total_count=counted["total_count"])


def save_audit(
    conn: psycopg.Connection,
    owner_id: int,
    action: str,
    document_id: int | None = None,
    actor: str = "user",
    field_path: str | None = None,
    old_value: Any = None,
    new_value: Any = None,
    details: Any = None,
) -> None:
    """Запись журнала. Идёт в той же транзакции, что и изменение: откат убирает обе."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_audit (
                owner_id, document_id, actor, action, field_path,
                old_value, new_value, details, request_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                owner_id,
                document_id,
                actor,
                action,
                field_path,
                _jsonb(old_value),
                _jsonb(new_value),
                _jsonb(details),
                get_request_id(),
            ),
        )


def fetch_audit(
    conn: psycopg.Connection, document_id: int, user_id: int
) -> list[AuditEntryOut] | None:
    """Журнал документа. None, если документа нет или он чужой."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT 1 FROM documents WHERE id = %s AND user_id = %s",
            (document_id, user_id),
        )

        if cur.fetchone() is None:
            return None

        cur.execute(
            """
            SELECT id, created_at, actor, action, field_path,
                   old_value, new_value, details, request_id
            FROM document_audit
            WHERE document_id = %s
            AND owner_id = %s
            ORDER BY id
            """,
            (document_id, user_id),
        )

        rows = cur.fetchall()

    return [AuditEntryOut(**row) for row in rows]


_UPDATE_LINE = (
    f"UPDATE document_lines SET position = %s, "
    f"{', '.join(f'{column} = %s' for column in LINE_COLUMNS)}, "
    "confidence = %s, sources = %s WHERE id = %s AND document_id = %s"
)


def lock_document(
    conn: psycopg.Connection, document_id: int, user_id: int
) -> DocumentState | None:
    """Читает документ и держит блокировку до конца транзакции: две одновременные правки
    одного документа выполняются по очереди. None, если документа нет или он чужой."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT type, status, version, fields
            FROM documents
            WHERE id = %s
            AND user_id = %s
            FOR UPDATE
            """,
            (document_id, user_id),
        )

        row = cur.fetchone()

    return None if row is None else DocumentState(**row)


def fetch_line_states(conn: psycopg.Connection, document_id: int) -> list[CurrentLine]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT id, position, confidence, sources, {", ".join(LINE_COLUMNS)}
            FROM document_lines
            WHERE document_id = %s
            ORDER BY position
            """,
            (document_id,),
        )

        rows = cur.fetchall()

    return [
        CurrentLine(
            id=row["id"],
            position=row["position"],
            columns={column: row[column] for column in LINE_COLUMNS},
            confidence=row["confidence"],
            sources=row["sources"],
        )
        for row in rows
    ]


def apply_patch(
    conn: psycopg.Connection,
    document_id: int,
    plan: PatchPlan,
    registry: dict[str, Any],
) -> None:
    """Записывает изменения документа и поднимает версию. Вызывается под блокировкой
    lock_document. Строки меняются в одной транзакции с шапкой."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE documents
            SET fields = %s, doc_number = %s, doc_date = %s, issued_at = %s,
                counterparty_name = %s, counterparty_bin = %s, fiscal_sign = %s,
                total = %s, vat_total = %s, version = version + 1, updated_at = now()
            WHERE id = %s
            """,
            (
                Jsonb(plan.fields),
                registry["doc_number"],
                registry["doc_date"],
                registry["issued_at"],
                registry["counterparty_name"],
                registry["counterparty_bin"],
                registry["fiscal_sign"],
                registry["total"],
                registry["vat_total"],
                document_id,
            ),
        )

        if plan.delete_line_ids:
            cur.execute(
                "DELETE FROM document_lines WHERE document_id = %s AND id = ANY(%s)",
                (document_id, plan.delete_line_ids),
            )

        cur.executemany(
            _UPDATE_LINE,
            [
                (
                    position,
                    *(record.columns[column] for column in LINE_COLUMNS),
                    Jsonb(record.confidence),
                    Jsonb(record.sources),
                    line_id,
                    document_id,
                )
                for line_id, position, record in plan.update_lines
            ],
        )

        cur.executemany(
            _INSERT_LINE,
            [
                (
                    document_id,
                    position,
                    *(record.columns[column] for column in LINE_COLUMNS),
                    Jsonb(record.confidence),
                    Jsonb(record.sources),
                )
                for position, record in plan.insert_lines
            ],
        )


def delete_document(conn: psycopg.Connection, document_id: int, user_id: int) -> bool:
    """Удаляет документ вместе со строками, страницами и проверками (ON DELETE CASCADE).
    Журнал не удаляется: у него нет внешнего ключа на documents."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM documents WHERE id = %s AND user_id = %s",
            (document_id, user_id),
        )

        return cur.rowcount == 1


def transition_status(
    conn: psycopg.Connection,
    document_id: int,
    user_id: int,
    to_status: Status,
    from_statuses: Collection[Status],
) -> None:
    """Переводит документ в to_status, если он сейчас в одном из from_statuses.

    Проверка и смена статуса это один условный UPDATE, поэтому из двух одновременных
    действий (например, «Подтвердить» и «Распознать заново») проходит одно: второе ждёт
    блокировки строки, видит уже новый статус и получает StatusConflictError.
    Поднимает версию. Подтверждение запоминает время и пользователя, выход из него стирает.

    DocumentNotFoundError: документа нет или он чужой. ValueError: переход не описан
    в TRANSITIONS, это ошибка вызывающего кода, а не пользователя."""
    for status in from_statuses:
        if (status, to_status) not in TRANSITIONS:
            raise ValueError(
                f"переход {status.value} → {to_status.value} не предусмотрен"
            )

    confirming = to_status == Status.VERIFIED

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE documents
            SET status = %s, version = version + 1, updated_at = now(),
                confirmed_at = CASE WHEN %s::boolean THEN now() END,
                confirmed_by = CASE WHEN %s::boolean THEN %s::integer END
            WHERE id = %s
            AND user_id = %s
            AND status = ANY(%s)
            RETURNING id
            """,
            (
                to_status.value,
                confirming,
                confirming,
                user_id,
                document_id,
                user_id,
                [status.value for status in from_statuses],
            ),
        )

        if cur.fetchone() is not None:
            return

        cur.execute(
            "SELECT status FROM documents WHERE id = %s AND user_id = %s",
            (document_id, user_id),
        )

        row = cur.fetchone()

    if row is None:
        raise DocumentNotFoundError(document_id)

    raise StatusConflictError(Status(row["status"]))


def fetch_document_stats(
    conn: psycopg.Connection,
    user_id: int,
    period_start: datetime | None,
    period_end: datetime | None,
    include_unverified: bool,
) -> list[Stat]:
    """Расходы по категориям: сумма строк чеков за период по дате чека.

    Начало периода входит, конец нет. Считаются подтверждённые чеки, а с include_unverified
    ещё и те, что ждут проверки. Строки без суммы не считаются. Скидка на позицию уже учтена
    в сумме строки, скидка на весь чек по категориям не раскладывается."""
    statuses = [Status.VERIFIED.value]
    if include_unverified:
        statuses.append(Status.NEEDS_REVIEW.value)

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT c.name AS category_name,
                   sum(l.amount) AS total_expenses,
                   count(l.id) AS items_count
            FROM document_lines l
            JOIN documents d ON l.document_id = d.id
            LEFT JOIN categories c ON l.category_id = c.id
            WHERE d.user_id = %s
            AND d.type = 'receipt'
            AND d.status = ANY(%s)
            AND l.amount IS NOT NULL
            AND (%s::timestamptz IS NULL OR d.issued_at >= %s)
            AND (%s::timestamptz IS NULL OR d.issued_at < %s)
            GROUP BY c.name
            ORDER BY sum(l.amount) DESC, c.name
            """,
            (user_id, statuses, period_start, period_start, period_end, period_end),
        )

        rows = cur.fetchall()

    return [Stat(**row) for row in rows]
