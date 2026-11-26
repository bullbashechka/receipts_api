import json
import re
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from checks import CheckResult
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
from handwriting import plain_text
from logging_setup import get_request_id
from models import (
    AuditEntryOut,
    CategoryOut,
    CheckOut,
    DocumentListOut,
    DocumentOut,
    DocumentState,
    FieldValueOut,
    LineOut,
    OcrPageOut,
    OcrTextOut,
    PageOut,
    RegistryOut,
    Stat,
    SummaryOut,
    UserLoginOut,
    UserOut,
    VatRateOut,
)
from stats import aggregate_expenses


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

_REGISTRY_KEYS = (
    "doc_number",
    "doc_date",
    "counterparty_name",
    "counterparty_bin",
    "total",
    "vat_total",
)

_DOCUMENT_COLUMNS = (
    "id, type, type_source, status, source, version, created_at, updated_at, "
    "confirmed_at, warnings_count, file_name, file_format, page_count, run_number, "
    "last_error AS failure_reason, ocr_engine, parse_mode, recognition, lines_edited, "
    f"fields, {', '.join(_REGISTRY_KEYS)}"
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

    cur.execute(
        """
        SELECT document_id, code, result, message, fields, details
        FROM document_checks
        WHERE document_id = ANY(%s)
        ORDER BY id
        """,
        (list(types),),
    )

    checks_by_document: dict[int, list[CheckOut]] = defaultdict(list)

    for check in cur.fetchall():
        checks_by_document[check["document_id"]].append(
            CheckOut(
                **{key: value for key, value in check.items() if key != "document_id"}
            )
        )

    cur.execute(
        """
        SELECT document_id, page_number, ocr_engine, warnings
        FROM document_pages
        WHERE document_id = ANY(%s)
        ORDER BY document_id, page_number
        """,
        (list(types),),
    )

    pages_by_document: dict[int, list[PageOut]] = defaultdict(list)

    for page in cur.fetchall():
        pages_by_document[page["document_id"]].append(
            PageOut(
                page_number=page["page_number"],
                ocr_engine=page["ocr_engine"],
                warnings=page["warnings"],
            )
        )

    continuations = _fetch_continuations(cur, list(types))

    documents = []

    for row in rows:
        header = expand_header(row["type"], row["fields"])
        own = {
            key: value
            for key, value in row.items()
            if key != "fields" and key not in _REGISTRY_KEYS
        }
        documents.append(
            DocumentOut(
                **own,
                registry=RegistryOut(**{key: row[key] for key in _REGISTRY_KEYS}),
                fields={code: FieldValueOut(**item) for code, item in header.items()},
                lines=lines_by_document.get(row["id"], []),
                checks=checks_by_document.get(row["id"], []),
                pages=pages_by_document.get(row["id"], []),
                continuation_of=continuations.get(row["id"]),
            )
        )

    return documents


# Лист без шапки: распознанный документ из файла, у которого не нашлось ни типа, ни номера,
# даты и итога, ни строк. Обычно это второй лист накладной, сфотографированный отдельно.
def _headerless(alias: str) -> str:
    return f"""(
        {alias}.status = 'needs_review' AND {alias}.file_format IS NOT NULL
        AND ({alias}.type = 'unknown' OR (
            {alias}.doc_number IS NULL AND {alias}.doc_date IS NULL AND {alias}.total IS NULL
            AND NOT EXISTS (
                SELECT 1 FROM document_lines l WHERE l.document_id = {alias}.id))))"""


# Сколько может пройти между загрузкой документа и его следующего листа.
CONTINUATION_WINDOW = timedelta(minutes=10)


def _continuation_targets(
    cur: psycopg.Cursor[dict[str, Any]], document_ids: list[int]
) -> dict[int, tuple[int, str]]:
    """Для листов без шапки: документ, продолжением которого лист похож, и его статус. Это
    ближайший предыдущий документ того же пользователя из того же источника, загруженный
    незадолго до листа, который сам не лист без шапки (так третий лист указывает на первый,
    а не на второй)."""
    cur.execute(
        f"""
        SELECT s.id, t.id AS target_id, t.status AS target_status
        FROM documents s
        CROSS JOIN LATERAL (
            SELECT p.id, p.status
            FROM documents p
            WHERE p.user_id = s.user_id AND p.id < s.id AND p.source = s.source
                AND p.created_at >= s.created_at - %s
                AND NOT {_headerless("p")}
            ORDER BY p.id DESC
            LIMIT 1
        ) t
        WHERE s.id = ANY(%s) AND {_headerless("s")}
        """,
        (CONTINUATION_WINDOW, document_ids),
    )
    return {
        row["id"]: (row["target_id"], row["target_status"]) for row in cur.fetchall()
    }


def _fetch_continuations(
    cur: psycopg.Cursor[dict[str, Any]], document_ids: list[int]
) -> dict[int, int]:
    """Подсказка «похоже на продолжение»: только если документ можно дополнить, то есть он
    «требует проверки» или «ошибка обработки», а не подтверждён и не распознаётся."""
    return {
        sheet_id: target_id
        for sheet_id, (target_id, status) in _continuation_targets(
            cur, document_ids
        ).items()
        if status in ("needs_review", "failed")
    }


@dataclass(frozen=True)
class SheetTarget:
    """Документ, продолжением которого похож лист, для сводки в Telegram."""

    target_id: int
    status: str
    # У документа есть неотправленная сводка: лист сообщается после неё.
    summary_pending: bool
    # Сообщение со сводкой документа в чате: вопрос о листе приходит ответом на него.
    summary_message_id: int | None = None


def fetch_sheet_target(
    conn: psycopg.Connection, document_id: int
) -> SheetTarget | None:
    """Если документ это лист без шапки: его документ при любом статусе. Иначе None."""
    with conn.cursor(row_factory=dict_row) as cur:
        found = _continuation_targets(cur, [document_id]).get(document_id)
        if found is None:
            return None
        target_id, status = found
        cur.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM notifications_outbox
                WHERE document_id = %(id)s AND kind <> 'reply' AND status = 'pending'
            ) AS pending,
            (
                SELECT sent_message_id FROM notifications_outbox
                WHERE document_id = %(id)s AND kind <> 'reply' AND status = 'sent'
                ORDER BY finished_at DESC, id DESC
                LIMIT 1
            ) AS message_id
            """,
            {"id": target_id},
        )
        row = cur.fetchone()
    if row is None:
        return SheetTarget(target_id, status, False)
    return SheetTarget(target_id, status, bool(row["pending"]), row["message_id"])


# --- листы документа: файлы присоединённых документов, следующие страницы ---


@dataclass(frozen=True)
class DocumentSheet:
    from_document_id: int
    object_key: str
    sha256: str
    file_name: str | None
    file_format: str
    page_count: int | None


def fetch_document_sheets(
    conn: psycopg.Connection, document_id: int
) -> list[DocumentSheet]:
    """Листы документа в порядке загрузки (по номеру присоединённого документа)."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT from_document_id, object_key, sha256, file_name, file_format, page_count
            FROM document_sheets WHERE document_id = %s ORDER BY from_document_id
            """,
            (document_id,),
        )
        return [DocumentSheet(**row) for row in cur.fetchall()]


def fetch_source_file(conn: psycopg.Connection, document_id: int) -> DocumentSheet:
    """Исходный файл документа как будущий лист другого документа. Вызывается под
    lock_document, у документа есть файл."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id AS from_document_id, '' AS object_key, sha256, file_name, file_format,
                   page_count
            FROM documents WHERE id = %s
            """,
            (document_id,),
        )
        row = cur.fetchone()
    if row is None or row["sha256"] is None or row["file_format"] is None:
        raise RuntimeError("у документа нет исходного файла")
    return DocumentSheet(**row)


def save_document_sheets(
    conn: psycopg.Connection,
    document_id: int,
    user_id: int,
    sheets: Sequence[DocumentSheet],
) -> None:
    """Записывает листы документа и обнуляет число страниц: worker посчитает их заново."""
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO document_sheets (
                document_id, user_id, from_document_id, object_key, sha256, file_name,
                file_format, page_count
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    document_id,
                    user_id,
                    sheet.from_document_id,
                    sheet.object_key,
                    sheet.sha256,
                    sheet.file_name,
                    sheet.file_format,
                    sheet.page_count,
                )
                for sheet in sheets
            ],
        )
        cur.execute(
            "UPDATE documents SET page_count = NULL WHERE id = %s", (document_id,)
        )


# Документ a это копия документа b (PRD §6.9, DUPLICATE, с отклонением из TASKS.md 2.3):
# у чека совпадает фискальный признак либо БИН продавца, номер, дата и итог; у З-2 совпадают
# БИН организации (а без БИНа её наименование без учёта регистра), номер и дата.
_DUPLICATE_MATCH = """(
    (a.type = 'receipt' AND (
        (a.fiscal_sign IS NOT NULL AND b.fiscal_sign = a.fiscal_sign)
        OR (a.counterparty_bin IS NOT NULL AND a.doc_number IS NOT NULL
            AND a.doc_date IS NOT NULL AND a.total IS NOT NULL
            AND b.counterparty_bin = a.counterparty_bin AND b.doc_number = a.doc_number
            AND b.doc_date = a.doc_date AND b.total = a.total)))
    OR (a.type = 'z2' AND a.doc_number IS NOT NULL AND a.doc_date IS NOT NULL
        AND b.doc_number = a.doc_number AND b.doc_date = a.doc_date
        AND CASE WHEN a.counterparty_bin IS NOT NULL
                 THEN b.counterparty_bin = a.counterparty_bin
                 ELSE a.counterparty_name IS NOT NULL
                      AND lower(b.counterparty_name) = lower(a.counterparty_name)
            END)
)"""


def fetch_duplicate_ids(conn: psycopg.Connection, document_id: int) -> list[int]:
    """Более ранние документы того же пользователя и типа, на которые документ похож.
    Сравниваются документы «на проверке» и «проверен»: у загруженных и упавших нет полей.
    Замечание получает только более поздний документ, поэтому смотрим только назад."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT b.id
            FROM documents a
            JOIN documents b ON b.user_id = a.user_id AND b.type = a.type
                AND b.id < a.id AND b.status IN ('needs_review', 'verified')
            WHERE a.id = %s AND {_DUPLICATE_MATCH}
            ORDER BY b.id
            """,
            (document_id,),
        )
        return [row[0] for row in cur.fetchall()]


def fetch_dependent_ids(
    conn: psycopg.Connection, document_id: int, user_id: int, deleted: bool
) -> list[int]:
    """Документы «на проверке», у которых результат DUPLICATE мог измениться из-за
    документа document_id: те, у кого замечание на него ссылается, и (если документ не
    удалён) более поздние, которые на него теперь похожи."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT d.id
            FROM document_checks c
            JOIN documents d ON d.id = c.document_id
            WHERE c.code = 'DUPLICATE' AND c.details @> %s
            AND d.user_id = %s AND d.status = 'needs_review'
            """,
            (Jsonb({"document_ids": [document_id]}), user_id),
        )
        ids = {row[0] for row in cur.fetchall()}

        if not deleted:
            cur.execute(
                f"""
                SELECT a.id
                FROM documents a
                JOIN documents b ON b.user_id = a.user_id AND b.type = a.type
                    AND b.id < a.id
                WHERE b.id = %s AND a.status = 'needs_review' AND {_DUPLICATE_MATCH}
                """,
                (document_id,),
            )
            ids |= {row[0] for row in cur.fetchall()}

    return sorted(ids)


def replace_checks(
    conn: psycopg.Connection,
    document_id: int,
    results: Sequence[CheckResult],
    warnings_count: int,
) -> None:
    """Записывает результаты проверок вместо прежних и число замечаний документа. Версию
    документа не меняет: проверки это производная от данных, а не правка."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM document_checks WHERE document_id = %s", (document_id,)
        )

        cur.executemany(
            """
            INSERT INTO document_checks (document_id, code, result, message, fields, details)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    document_id,
                    result.code,
                    result.result,
                    result.message,
                    Jsonb(result.fields),
                    _jsonb(result.details),
                )
                for result in results
            ],
        )

        cur.execute(
            "UPDATE documents SET warnings_count = %s WHERE id = %s",
            (warnings_count, document_id),
        )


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


@dataclass(frozen=True)
class RegistryFilter:
    """Фильтры реестра (PRD §6.15). Пустые не применяются."""

    doc_type: str | None = None
    statuses: Sequence[str] | None = None
    source: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    counterparty: str | None = None
    q: str | None = None
    has_warnings: bool | None = None
    ids: Sequence[int] | None = None
    # Только документы с номером больше этого: плашка «Новых документов» в реестре.
    newer_than: int | None = None


_BIN = re.compile(r"\d{12}")

# Сортировка реестра: ключ параметра sort без знака минус -> колонка.
SORT_COLUMNS = {"date": "d.doc_date", "uploaded_at": "d.created_at", "total": "d.total"}


def _like(text: str) -> str:
    """Шаблон ILIKE для подстроки: %, _ и \\ в тексте ищутся как обычные символы."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _registry_where(
    user_id: int, filters: RegistryFilter, with_statuses: bool = True
) -> tuple[str, list[Any]]:
    clauses = ["d.user_id = %s"]
    params: list[Any] = [user_id]

    if filters.doc_type is not None:
        clauses.append("d.type = %s")
        params.append(filters.doc_type)
    if with_statuses and filters.statuses:
        clauses.append("d.status = ANY(%s)")
        params.append(list(filters.statuses))
    if filters.source is not None:
        clauses.append("d.source = %s")
        params.append(filters.source)
    if filters.date_from is not None:
        clauses.append("d.doc_date >= %s")
        params.append(filters.date_from)
    if filters.date_to is not None:
        clauses.append("d.doc_date <= %s")
        params.append(filters.date_to)
    if filters.counterparty:
        # 12 цифр это БИН/ИИН и он ищется точно, иначе это часть наименования.
        if _BIN.fullmatch(filters.counterparty):
            clauses.append("d.counterparty_bin = %s")
            params.append(filters.counterparty)
        else:
            clauses.append("d.counterparty_name ILIKE %s")
            params.append(_like(filters.counterparty))
    if filters.q:
        # Объединение отдельных запросов, а не OR по полям: у каждого поля свой триграммный
        # индекс, и планировщик берёт его только в запросе по одному полю. Подзапрос
        # считается один раз, а не для каждого документа, как было бы с EXISTS.
        clauses.append(
            """d.id IN (
                SELECT id FROM documents WHERE user_id = %s AND doc_number ILIKE %s
                UNION SELECT id FROM documents
                      WHERE user_id = %s AND counterparty_name ILIKE %s
                UNION SELECT id FROM documents
                      WHERE user_id = %s AND counterparty_bin ILIKE %s
                UNION SELECT l.document_id FROM document_lines l
                      JOIN documents x ON x.id = l.document_id
                      WHERE x.user_id = %s AND l.name ILIKE %s)"""
        )
        pattern = _like(filters.q)
        for _ in range(4):
            params += [user_id, pattern]
    if filters.has_warnings is not None:
        clauses.append(
            "d.warnings_count > 0" if filters.has_warnings else "d.warnings_count = 0"
        )
    if filters.ids is not None:
        clauses.append("d.id = ANY(%s)")
        params.append(list(filters.ids))
    if filters.newer_than is not None:
        clauses.append("d.id > %s")
        params.append(filters.newer_than)

    return " AND ".join(clauses), params


def fetch_documents(
    conn: psycopg.Connection,
    user_id: int,
    filters: RegistryFilter,
    sort: str,
    limit: int,
    offset: int,
) -> DocumentListOut:
    """Страница реестра. Строки документов читаются вторым запросом на всю страницу.
    sort: date, uploaded_at или total, с «-» в начале для убывания."""
    column = SORT_COLUMNS[sort.lstrip("-")]
    direction = "DESC" if sort.startswith("-") else "ASC"

    where, params = _registry_where(user_id, filters)
    verified_where, verified_params = _registry_where(
        user_id, filters, with_statuses=False
    )

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_DOCUMENT_COLUMNS}
            FROM documents d
            WHERE {where}
            ORDER BY {column} {direction} NULLS LAST, d.id {direction}
            LIMIT %s OFFSET %s
            """,
            [*params, limit, offset],
        )

        rows = cur.fetchall()
        documents = _documents_out(cur, rows)

        cur.execute(f"SELECT count(*) AS n FROM documents d WHERE {where}", params)
        total_count = cur.fetchone()

        cur.execute(
            f"""
            SELECT count(*) AS n FROM documents d
            WHERE {verified_where} AND d.status = 'verified'
            """,
            verified_params,
        )
        verified_count = cur.fetchone()

    if total_count is None or verified_count is None:
        raise RuntimeError("count не вернул строку")

    return DocumentListOut(
        items=documents,
        total_count=total_count["n"],
        verified_count=verified_count["n"],
    )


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
            SELECT type, type_source, source, file_format, status, version, fields,
                   recognition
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
                total = %s, vat_total = %s, version = version + 1, updated_at = now(),
                lines_edited = lines_edited OR %s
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
                bool(plan.delete_line_ids or plan.update_lines or plan.insert_lines),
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


def save_derived(
    conn: psycopg.Connection,
    document_id: int,
    fields: dict[str, Any],
    registry: dict[str, Any],
    line_updates: Sequence[tuple[int, int, LineRecord]],
) -> None:
    """Записывает вычисленные системой значения (итоги, ставки НДС). В отличие от
    apply_patch не поднимает версию и не пишет в журнал: это не правка пользователя.
    Вызывается под блокировкой lock_document."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE documents
            SET fields = %s, doc_number = %s, doc_date = %s, issued_at = %s,
                counterparty_name = %s, counterparty_bin = %s, fiscal_sign = %s,
                total = %s, vat_total = %s
            WHERE id = %s
            """,
            (
                Jsonb(fields),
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
                for line_id, position, record in line_updates
            ],
        )


@dataclass(frozen=True)
class ClaimedDocument:
    """Документ, который worker взял в работу. lease это метка захвата: результат
    записывается только с ней."""

    id: int
    user_id: int
    type: str
    type_source: str
    source: str
    file_format: str | None
    attempts: int
    lease: str
    run_number: int
    page_count: int | None


def claim_document(
    conn: psycopg.Connection, document_id: int
) -> ClaimedDocument | None:
    """Условный переход «загружен» → «распознаётся» (PRD §7.1). None, если документа нет
    или он уже в работе или обработан: сообщение тогда подтверждают без действий.

    attempts считает захваты: документ, который раз за разом убивает обработчик, не должен
    возвращаться в очередь бесконечно."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE documents
            SET status = 'processing', processing_lease = gen_random_uuid(),
                heartbeat_at = now(), processing_started_at = now(),
                attempts = attempts + 1, version = version + 1, updated_at = now(),
                confirmed_at = NULL, confirmed_by = NULL
            WHERE id = %s AND status = 'uploaded'
            RETURNING id, user_id, type, type_source, source, file_format, attempts,
                      processing_lease::text AS lease, run_number, page_count
            """,
            (document_id,),
        )
        row = cur.fetchone()

    return None if row is None else ClaimedDocument(**row)


def release_for_retry(
    conn: psycopg.Connection, document_id: int, lease: str, delay_seconds: float
) -> bool:
    """Возвращает документ в «загружен» с задержкой: задача возврата не тронет его, пока она
    не пройдёт. False, если документ уже не за этим обработчиком."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE documents
            SET status = 'uploaded', processing_lease = NULL, heartbeat_at = NULL,
                queued_at = now() + make_interval(secs => %s),
                version = version + 1, updated_at = now()
            WHERE id = %s AND processing_lease = %s::uuid AND status = 'processing'
            """,
            (delay_seconds, document_id, lease),
        )
        return cur.rowcount == 1


@dataclass(frozen=True)
class RecognizedDocument:
    """Результат распознавания, который записывается в документ целиком."""

    type: str
    fields: dict[str, Any]
    registry: dict[str, Any]
    lines: Sequence[LineRecord]
    ocr_engine: str | None
    parse_mode: str | None
    recognition: dict[str, Any]
    # Строки взяты из правок пользователя (при «Распознать заново»), а не из распознавания.
    lines_edited: bool = False


def finish_processing(
    conn: psycopg.Connection,
    document_id: int,
    lease: str,
    *,
    failure: str | None,
    pages: list[tuple[int, str]] | None = None,
    page_count: int | None = None,
    recognized: RecognizedDocument | None = None,
) -> bool:
    """Записывает итог обработки: «требует проверки» (с распознанными полями, если они есть)
    или «ошибка обработки» с причиной. Работает только с меткой захвата: если документ удалили
    или забрал другой обработчик, ничего не пишется и возвращается False.

    pages=None оставляет страницы как есть: конвейер записывает их по мере работы
    (save_page). Список страниц задаёт их целиком (заглушка этапа 3 и тесты)."""
    status = "failed" if failure else "needs_review"
    if pages is not None:
        page_count = len(pages)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE documents
            SET status = %s, last_error = %s, processing_lease = NULL, heartbeat_at = NULL,
                processed_at = now(), version = version + 1, updated_at = now(),
                page_count = CASE WHEN %s::int > 0 THEN %s::int ELSE page_count END
            WHERE id = %s AND processing_lease = %s::uuid AND status = 'processing'
            """,
            (status, failure, page_count, page_count, document_id, lease),
        )

        if cur.rowcount != 1:
            return False

        if recognized is not None:
            cur.execute(
                """
                UPDATE documents
                SET type = %s, fields = %s, doc_number = %s, doc_date = %s,
                    issued_at = %s, counterparty_name = %s, counterparty_bin = %s,
                    fiscal_sign = %s, total = %s, vat_total = %s, ocr_engine = %s,
                    parse_mode = %s, recognition = %s, lines_edited = %s
                WHERE id = %s
                """,
                (
                    recognized.type,
                    Jsonb(recognized.fields),
                    recognized.registry["doc_number"],
                    recognized.registry["doc_date"],
                    recognized.registry["issued_at"],
                    recognized.registry["counterparty_name"],
                    recognized.registry["counterparty_bin"],
                    recognized.registry["fiscal_sign"],
                    recognized.registry["total"],
                    recognized.registry["vat_total"],
                    recognized.ocr_engine,
                    recognized.parse_mode,
                    Jsonb(recognized.recognition),
                    recognized.lines_edited,
                    document_id,
                ),
            )
            cur.execute(
                "DELETE FROM document_lines WHERE document_id = %s", (document_id,)
            )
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
                    for position, line in enumerate(recognized.lines, start=1)
                ],
            )

        if pages is not None:
            cur.execute(
                "DELETE FROM document_pages WHERE document_id = %s AND page_number > %s",
                (document_id, len(pages)),
            )
            cur.executemany(
                """
                INSERT INTO document_pages (document_id, page_number, original_key)
                VALUES (%s, %s, %s)
                ON CONFLICT (document_id, page_number)
                DO UPDATE SET original_key = EXCLUDED.original_key
                """,
                [(document_id, number, key) for number, key in pages],
            )

    return True


# --- промежуточные результаты конвейера (PRD §7.1): все записи только с меткой захвата ---


@dataclass(frozen=True)
class PageState:
    number: int
    original_key: str | None
    processed_key: str | None
    ocr_text: str | None
    ocr_engine: str | None
    warnings: list[str]


def fetch_page_states(conn: psycopg.Connection, document_id: int) -> list[PageState]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT page_number AS number, original_key, processed_key, ocr_text,
                   ocr_engine, warnings
            FROM document_pages WHERE document_id = %s ORDER BY page_number
            """,
            (document_id,),
        )
        return [PageState(**row) for row in cur.fetchall()]


def save_page(
    conn: psycopg.Connection,
    document_id: int,
    lease: str,
    *,
    number: int,
    original_key: str,
    processed_key: str,
    warnings: list[str],
) -> bool:
    """Страница записана в хранилище: сохраняет ключи и предупреждения о качестве. Уже
    распознанный текст страницы не трогает. False, если документ уже не за этим обработчиком."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_pages
                (document_id, page_number, original_key, processed_key, warnings)
            SELECT id, %s, %s, %s, %s FROM documents
            WHERE id = %s AND processing_lease = %s::uuid AND status = 'processing'
            ON CONFLICT (document_id, page_number) DO UPDATE
            SET original_key = EXCLUDED.original_key,
                processed_key = EXCLUDED.processed_key,
                warnings = EXCLUDED.warnings
            """,
            (number, original_key, processed_key, Jsonb(warnings), document_id, lease),
        )
        return cur.rowcount == 1


def save_page_text(
    conn: psycopg.Connection,
    document_id: int,
    lease: str,
    *,
    number: int,
    text: str,
    engine: str,
) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE document_pages AS page
            SET ocr_text = %s, ocr_engine = %s
            FROM documents AS doc
            WHERE page.document_id = doc.id AND page.page_number = %s
              AND doc.id = %s AND doc.processing_lease = %s::uuid
              AND doc.status = 'processing'
            """,
            (text, engine, number, document_id, lease),
        )
        return cur.rowcount == 1


def fetch_stage_results(
    conn: psycopg.Connection, document_id: int, run_number: int
) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT stage, result FROM document_stage_results "
            "WHERE document_id = %s AND run_number = %s",
            (document_id, run_number),
        )
        return {stage: result for stage, result in cur.fetchall()}


def save_stage_result(
    conn: psycopg.Connection,
    document_id: int,
    lease: str,
    *,
    run_number: int,
    stage: str,
    result: Any,
) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_stage_results (document_id, run_number, stage, result)
            SELECT id, %s, %s, %s FROM documents
            WHERE id = %s AND processing_lease = %s::uuid AND status = 'processing'
            ON CONFLICT (document_id, run_number, stage)
            DO UPDATE SET result = EXCLUDED.result, created_at = now()
            """,
            (run_number, stage, Jsonb(result), document_id, lease),
        )
        return cur.rowcount == 1


def touch_documents(conn: psycopg.Connection, leases: list[str]) -> None:
    """Отметка активности: документы в работе не считаются зависшими (PRD §7.1)."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE documents SET heartbeat_at = now() "
            "WHERE processing_lease = ANY(%s::uuid[])",
            (leases,),
        )


# Документ без полей: так он выглядит после смены типа и перед повторным распознаванием.
_CLEARED = """
    fields = '{}'::jsonb, doc_number = NULL, doc_date = NULL, issued_at = NULL,
    counterparty_name = NULL, counterparty_bin = NULL, fiscal_sign = NULL,
    total = NULL, vat_total = NULL, warnings_count = 0, last_error = NULL,
    confirmed_at = NULL, confirmed_by = NULL, version = version + 1, updated_at = now()
"""


def _clear_content(
    cur: psycopg.Cursor[Any], document_id: int, with_pages: bool = False
) -> None:
    cur.execute("DELETE FROM document_lines WHERE document_id = %s", (document_id,))
    cur.execute("DELETE FROM document_checks WHERE document_id = %s", (document_id,))
    if with_pages:
        cur.execute("DELETE FROM document_pages WHERE document_id = %s", (document_id,))


def change_type(conn: psycopg.Connection, document_id: int, new_type: str) -> bool:
    """Тип выбран человеком: поля, строки и проверки прежнего типа заменяются пустыми
    (PRD §6.6). Если у документа есть распознанный текст, он снова уходит в очередь («загружен»):
    worker извлечёт поля нового типа из сохранённого текста без нового OCR. Иначе полей
    не из чего извлекать, и документ остаётся «требует проверки» с пустыми полями.
    Возвращает True, если документ поставлен в очередь (после коммита нужно поставить задание).
    Вызывается под lock_document."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM document_pages
                WHERE document_id = %s AND ocr_text IS NOT NULL AND btrim(ocr_text) <> ''
            )
            """,
            (document_id,),
        )
        row = cur.fetchone()
        has_text = bool(row and row[0])

        if has_text:
            cur.execute(
                f"""
                UPDATE documents
                SET type = %s, type_source = 'user', status = 'uploaded', queued_at = now(),
                    attempts = 0, processing_lease = NULL, heartbeat_at = NULL,
                    processing_started_at = NULL, processed_at = NULL,
                    recognition = NULL, parse_mode = NULL, lines_edited = false,
                    {_CLEARED}
                WHERE id = %s
                """,
                (new_type, document_id),
            )
            cur.execute(
                "DELETE FROM document_stage_results "
                "WHERE document_id = %s AND stage IN ('extract', 'kept')",
                (document_id,),
            )
        else:
            cur.execute(
                f"""
                UPDATE documents
                SET type = %s, type_source = 'user', status = 'needs_review', {_CLEARED}
                WHERE id = %s
                """,
                (new_type, document_id),
            )
        _clear_content(cur, document_id)

    return has_text


def _json_safe(value: Any) -> Any:
    """Значения строк (Decimal, даты) в виде, который принимает JSONB."""
    return json.loads(json.dumps(value, default=str))


@dataclass(frozen=True)
class Restart:
    run_number: int
    kept_fields: int
    kept_lines: bool


def restart_recognition(conn: psycopg.Connection, document_id: int) -> Restart:
    """«Распознать заново» (PRD §6.10): документ снова «загружен», номер прогона растёт, всё
    извлечённое удаляется. Исправленное человеком сохраняется: поля с источником user и, если
    он менял строки, строки (этап `kept`, их вернёт worker, когда тип совпадёт). Тип, который
    выбрал человек, остаётся, определённый системой сбрасывается. Вызывается под lock_document."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT type, fields, lines_edited FROM documents WHERE id = %s",
            (document_id,),
        )
        before = cur.fetchone()
        if before is None:
            raise RuntimeError("документ исчез под блокировкой")

        kept_fields = {
            code: item
            for code, item in before["fields"].items()
            if item.get("source") == "user"
        }
        kept_lines: list[dict[str, Any]] | None = None
        if before["lines_edited"]:
            cur.execute(
                f"""
                SELECT confidence, sources, {", ".join(LINE_COLUMNS)}
                FROM document_lines WHERE document_id = %s ORDER BY position
                """,
                (document_id,),
            )
            kept_lines = [
                {
                    "columns": _json_safe(
                        {column: row[column] for column in LINE_COLUMNS}
                    ),
                    "confidence": row["confidence"],
                    "sources": row["sources"],
                }
                for row in cur.fetchall()
            ]

        cur.execute(
            f"""
            UPDATE documents
            SET status = 'uploaded',
                type = CASE WHEN type_source = 'user' THEN type ELSE 'unknown' END,
                run_number = run_number + 1, attempts = 0, queued_at = now(),
                processing_lease = NULL, heartbeat_at = NULL,
                processing_started_at = NULL, processed_at = NULL,
                ocr_engine = NULL, parse_mode = NULL, recognition = NULL,
                lines_edited = false, {_CLEARED}
            WHERE id = %s
            RETURNING run_number
            """,
            (document_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise RuntimeError("документ исчез под блокировкой")
        run_number = int(row["run_number"])

        _clear_content(cur, document_id, with_pages=True)
        cur.execute(
            "DELETE FROM document_stage_results WHERE document_id = %s", (document_id,)
        )

        if before["type"] != "unknown" and (kept_fields or kept_lines):
            cur.execute(
                """
                INSERT INTO document_stage_results (document_id, run_number, stage, result)
                VALUES (%s, %s, 'kept', %s)
                """,
                (
                    document_id,
                    run_number,
                    Jsonb(
                        {
                            "type": before["type"],
                            "fields": kept_fields,
                            "lines": kept_lines,
                        }
                    ),
                ),
            )
        else:
            kept_fields, kept_lines = {}, None

    return Restart(run_number, len(kept_fields), kept_lines is not None)


# Документ «на проверке», распознанный в резервном режиме (резервный OCR или резервный разбор):
# его можно отправить на повторное распознавание одним действием. Одно условие для списка
# документов и для счётчика в сводке, чтобы они не разошлись.
_DEGRADED = (
    "source <> 'manual' AND file_format IS NOT NULL AND status = 'needs_review' "
    "AND (ocr_engine IN ('tesseract', 'mixed') OR parse_mode = 'rules')"
)


def fetch_degraded_document_ids(conn: psycopg.Connection, user_id: int) -> list[int]:
    """Документы пользователя «на проверке», распознанные в резервном режиме."""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT id FROM documents WHERE user_id = %s AND {_DEGRADED} ORDER BY id",
            (user_id,),
        )
        return [row[0] for row in cur.fetchall()]


def count_documents_in_progress(
    conn: psycopg.Connection, user_id: int, excluding: int | None = None
) -> int:
    """Сколько документов пользователя ждут распознавания или распознаются. excluding это
    документ, которого считать не нужно."""
    row = conn.execute(
        "SELECT count(*) FROM documents WHERE user_id = %s "
        "AND status IN ('uploaded', 'processing') AND id IS DISTINCT FROM %s",
        (user_id, excluding),
    ).fetchone()
    return row[0] if row else 0


def fetch_summary(
    conn: psycopg.Connection,
    user_id: int,
    month_start: datetime,
    month_end: datetime,
) -> SummaryOut:
    """Сводка реестра одним проходом по документам пользователя. Месяц это
    [month_start, month_end) по времени подтверждения."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT
                count(*) AS total,
                COALESCE(max(id), 0) AS latest_id,
                count(*) FILTER (WHERE status = 'uploaded') AS uploaded,
                count(*) FILTER (WHERE status = 'processing') AS processing,
                count(*) FILTER (WHERE status = 'needs_review') AS needs_review,
                count(*) FILTER (WHERE status = 'verified') AS verified,
                count(*) FILTER (WHERE status = 'failed') AS failed,
                count(*) FILTER (
                    WHERE status = 'needs_review' AND warnings_count > 0
                ) AS needs_review_with_warnings,
                count(*) FILTER (
                    WHERE status = 'verified' AND confirmed_at >= %s AND confirmed_at < %s
                ) AS verified_month_count,
                COALESCE(sum(total) FILTER (
                    WHERE status = 'verified' AND confirmed_at >= %s AND confirmed_at < %s
                ), 0) AS verified_month_total,
                count(*) FILTER (WHERE {_DEGRADED}) AS degraded_count
            FROM documents
            WHERE user_id = %s
            """,
            (month_start, month_end, month_start, month_end, user_id),
        )
        row = cur.fetchone()

    if row is None:
        raise RuntimeError("count не вернул строку")

    return SummaryOut(
        total=row["total"],
        latest_id=row["latest_id"],
        by_status={
            status: row[status]
            for status in (
                "uploaded",
                "processing",
                "needs_review",
                "verified",
                "failed",
            )
        },
        needs_review_with_warnings=row["needs_review_with_warnings"],
        verified_month=month_start.strftime("%Y-%m"),
        verified_month_count=row["verified_month_count"],
        verified_month_total=row["verified_month_total"],
        degraded_count=row["degraded_count"],
    )


def reopen_failed(conn: psycopg.Connection, document_id: int) -> None:
    """«Заполнить вручную»: документ в «ошибке обработки» становится «требует проверки» с
    пустыми полями, причина ошибки снимается. Вызывается под lock_document."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE documents
            SET status = 'needs_review', last_error = NULL, processing_lease = NULL,
                version = version + 1, updated_at = now()
            WHERE id = %s
            """,
            (document_id,),
        )


def try_task_lock(conn: psycopg.Connection, key: int) -> bool:
    """Блокировка периодической задачи до конца транзакции. False, если задачу сейчас
    выполняет другой экземпляр worker: тогда её пропускают."""
    row = conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,)).fetchone()
    return row is not None and bool(row[0])


# Первое число ключа advisory-блокировки завершения распознавания; второе это пользователь.
# Ключи из двух чисел не пересекаются с ключами задач обслуживания (одно число 730_00x).
_FINISH_LOCK = 730_100


def lock_user_recognition_results(conn: psycopg.Connection, user_id: int) -> None:
    """Результаты распознавания документов одного пользователя записываются по очереди, до
    конца транзакции. Иначе два документа, законченные одновременно, не видят друг друга, и
    дубликат остаётся без замечания. Брать первым действием транзакции: позже она уже держит
    строку документа, и можно повиснуть на блокировке строки другого обработчика."""
    conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (_FINISH_LOCK, user_id))


def reset_stale_processing(conn: psycopg.Connection, silent_minutes: int) -> list[int]:
    """Документы в «распознаётся», от которых давно нет отметки активности (обработчик упал),
    возвращаются в «загружен» (PRD §6.10). Возвращает их номера."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE documents
            SET status = 'uploaded', processing_lease = NULL, heartbeat_at = NULL,
                queued_at = now(), version = version + 1, updated_at = now()
            WHERE status = 'processing'
            AND coalesce(heartbeat_at, processing_started_at, updated_at)
                < now() - make_interval(mins => %s)
            RETURNING id
            """,
            (silent_minutes,),
        )
        return [row[0] for row in cur.fetchall()]


def bump_stale_uploaded(conn: psycopg.Connection, waiting_minutes: int) -> list[int]:
    """Документы «загружен», которые ждут в очереди дольше положенного (Redis потерял задание
    или не был доступен при приёме). Время ожидания начинается заново, чтобы документ не
    ставили в очередь каждую минуту. Возвращает их номера."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE documents
            SET queued_at = now()
            WHERE status = 'uploaded'
            AND (queued_at IS NULL OR queued_at < now() - make_interval(mins => %s))
            RETURNING id
            """,
            (waiting_minutes,),
        )
        return [row[0] for row in cur.fetchall()]


def delete_expired_refresh_tokens(conn: psycopg.Connection) -> int:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM refresh_tokens WHERE expires_at < now()")
        return cur.rowcount


def fetch_existing_document_ids(
    conn: psycopg.Connection, document_ids: list[int]
) -> set[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM documents WHERE id = ANY(%s)", (document_ids,))
        return {row[0] for row in cur.fetchall()}


@dataclass(frozen=True)
class DocumentFile:
    """Что известно об исходном файле документа. У документов ручного ввода file_format пуст."""

    source: str
    file_name: str | None
    file_format: str | None


def fetch_document_file(
    conn: psycopg.Connection, document_id: int, user_id: int
) -> DocumentFile | None:
    """Исходный файл документа. None, если документа нет или он чужой."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT source, file_name, file_format FROM documents "
            "WHERE id = %s AND user_id = %s",
            (document_id, user_id),
        )
        row = cur.fetchone()

    return None if row is None else DocumentFile(**row)


def fetch_page_key(
    conn: psycopg.Connection,
    document_id: int,
    user_id: int,
    page_number: int,
    variant: str,
) -> str | None:
    """Ключ изображения страницы в хранилище: original (как загружена) или processed (после
    предобработки). None, если документа, страницы или такого варианта нет."""
    column = {"original": "original_key", "processed": "processed_key"}[variant]

    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT p.{column}
            FROM document_pages p
            JOIN documents d ON d.id = p.document_id
            WHERE d.id = %s AND d.user_id = %s AND p.page_number = %s
            """,
            (document_id, user_id, page_number),
        )
        row = cur.fetchone()

    return None if row is None else row[0]


def fetch_ocr_text(
    conn: psycopg.Connection, document_id: int, user_id: int
) -> OcrTextOut | None:
    """Распознанный текст страниц документа владельца. None, если документа нет."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT ocr_engine FROM documents WHERE id = %s AND user_id = %s",
            (document_id, user_id),
        )
        document = cur.fetchone()
        if document is None:
            return None

        cur.execute(
            """
            SELECT page_number, ocr_engine, ocr_text FROM document_pages
            WHERE document_id = %s AND ocr_text IS NOT NULL ORDER BY page_number
            """,
            (document_id,),
        )
        pages = [
            OcrPageOut(page_number=number, ocr_engine=engine, text=plain_text(text))
            for number, engine, text in cur.fetchall()
        ]

    return OcrTextOut(ocr_engine=document[0], pages=pages)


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
    в сумме строки, скидка на весь чек раскладывается по позициям, а чек без позиций идёт
    в «Без категории» итогом (см. stats.py)."""
    statuses = [Status.VERIFIED.value]
    if include_unverified:
        statuses.append(Status.NEEDS_REVIEW.value)

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT d.id AS document_id, d.total,
                   (d.fields #>> '{discount,value}')::numeric AS discount,
                   l.amount, c.name AS category_name
            FROM documents d
            LEFT JOIN document_lines l
                ON l.document_id = d.id AND l.amount IS NOT NULL
            LEFT JOIN categories c ON l.category_id = c.id
            WHERE d.user_id = %s
            AND d.type = 'receipt'
            AND d.status = ANY(%s)
            AND (%s::timestamptz IS NULL OR d.issued_at >= %s)
            AND (%s::timestamptz IS NULL OR d.issued_at < %s)
            ORDER BY d.id, l.position
            """,
            (user_id, statuses, period_start, period_start, period_end, period_end),
        )

        rows = cur.fetchall()

    return aggregate_expenses(rows)


# Telegram: привязка, коды и отмена уведомлений (этап 6)


@dataclass(frozen=True)
class TelegramLink:
    user_id: int
    telegram_user_id: int
    chat_id: int
    username: str | None
    linked_at: datetime


_LINK_COLUMNS = "user_id, telegram_user_id, chat_id, username, linked_at"


def _link_of(row: tuple | None) -> TelegramLink | None:
    return None if row is None else TelegramLink(*row)


def save_link_code(
    conn: psycopg.Connection, user_id: int, code_hash: str, lifetime_minutes: int
) -> datetime:
    """Новый код привязки пользователя заменяет прежний. Возвращает срок действия."""
    row = conn.execute(
        """
        INSERT INTO telegram_link_codes (code_hash, user_id, expires_at)
        VALUES (%s, %s, now() + make_interval(mins => %s))
        ON CONFLICT (user_id) DO UPDATE
        SET code_hash = EXCLUDED.code_hash, expires_at = EXCLUDED.expires_at
        RETURNING expires_at
        """,
        (code_hash, user_id, lifetime_minutes),
    ).fetchone()
    if row is None:
        raise RuntimeError("код привязки не сохранён")
    return row[0]


def fetch_telegram_link(conn: psycopg.Connection, user_id: int) -> TelegramLink | None:
    row = conn.execute(
        f"SELECT {_LINK_COLUMNS} FROM telegram_links WHERE user_id = %s", (user_id,)
    ).fetchone()
    return _link_of(row)


def delete_telegram_link(conn: psycopg.Connection, user_id: int) -> TelegramLink | None:
    row = conn.execute(
        f"DELETE FROM telegram_links WHERE user_id = %s RETURNING {_LINK_COLUMNS}",
        (user_id,),
    ).fetchone()
    return _link_of(row)


def cancel_chat_notifications(
    conn: psycopg.Connection, user_id: int, chat_id: int
) -> int:
    """Отменяет неотправленные уведомления пользователя и ответы в его чат."""
    cur = conn.execute(
        """
        UPDATE notifications_outbox SET status = 'cancelled', finished_at = now()
        WHERE status = 'pending' AND (user_id = %s OR chat_id = %s)
        """,
        (user_id, chat_id),
    )
    return cur.rowcount


def fetch_telegram_link_by_telegram_id(
    conn: psycopg.Connection, telegram_user_id: int
) -> TelegramLink | None:
    row = conn.execute(
        f"SELECT {_LINK_COLUMNS} FROM telegram_links WHERE telegram_user_id = %s",
        (telegram_user_id,),
    ).fetchone()
    return _link_of(row)


def fetch_link_code_owner(conn: psycopg.Connection, code_hash: str) -> int | None:
    """Чей действующий код. None, если кода нет или он просрочен."""
    row = conn.execute(
        "SELECT user_id FROM telegram_link_codes "
        "WHERE code_hash = %s AND expires_at > now()",
        (code_hash,),
    ).fetchone()
    return None if row is None else row[0]


def pop_link_code(conn: psycopg.Connection, code_hash: str) -> int | None:
    """Гасит действующий код: он срабатывает один раз. None, если его уже нет."""
    row = conn.execute(
        "DELETE FROM telegram_link_codes "
        "WHERE code_hash = %s AND expires_at > now() RETURNING user_id",
        (code_hash,),
    ).fetchone()
    return None if row is None else row[0]


def save_telegram_link(
    conn: psycopg.Connection,
    *,
    user_id: int,
    telegram_user_id: int,
    chat_id: int,
    username: str | None,
) -> None:
    """Привязывает Telegram к аккаунту, заменяя прежнюю привязку аккаунта. Telegram,
    занятый другим аккаунтом, нарушает уникальный индекс."""
    conn.execute(
        """
        INSERT INTO telegram_links (user_id, telegram_user_id, chat_id, username)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE
        SET telegram_user_id = EXCLUDED.telegram_user_id,
            chat_id = EXCLUDED.chat_id,
            username = EXCLUDED.username,
            linked_at = now()
        """,
        (user_id, telegram_user_id, chat_id, username),
    )


# Telegram: обновления бота и смещение long polling


def is_update_processed(conn: psycopg.Connection, update_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM telegram_updates WHERE update_id = %s", (update_id,)
    ).fetchone()
    return row is not None


def save_telegram_update(
    conn: psycopg.Connection,
    update_id: int,
    chat_id: int,
    media_group_id: str | None = None,
) -> bool:
    """Отмечает обновление обработанным. False, если оно уже отмечено: тогда вызывающий
    код ничего не делает."""
    cur = conn.execute(
        """
        INSERT INTO telegram_updates (update_id, chat_id, media_group_id)
        VALUES (%s, %s, %s)
        ON CONFLICT (update_id) DO NOTHING
        """,
        (update_id, chat_id, media_group_id),
    )
    return cur.rowcount == 1


def fetch_bot_offset(conn: psycopg.Connection) -> int | None:
    """Последний update_id, после которого все обновления обработаны."""
    row = conn.execute(
        "SELECT last_update_id FROM telegram_state WHERE id = 1"
    ).fetchone()
    return None if row is None else row[0]


def save_bot_offset(conn: psycopg.Connection, last_update_id: int) -> None:
    conn.execute(
        """
        INSERT INTO telegram_state (id, last_update_id) VALUES (1, %s)
        ON CONFLICT (id) DO UPDATE
        SET last_update_id = greatest(telegram_state.last_update_id,
                                      EXCLUDED.last_update_id)
        """,
        (last_update_id,),
    )


# Outbox: исходящие сообщения Telegram


@dataclass(frozen=True)
class Notification:
    id: int
    user_id: int | None
    document_id: int | None
    kind: str
    chat_id: int | None
    reply_to_message_id: int | None
    text: str | None
    button_url: str | None
    status: str
    attempts: int
    age_seconds: float


_NOTIFICATION_NAMES = (
    "id",
    "user_id",
    "document_id",
    "kind",
    "chat_id",
    "reply_to_message_id",
    "text",
    "button_url",
    "status",
    "attempts",
)
# Возраст в секундах по часам базы: последнее поле Notification.
_AGE = "extract(epoch FROM now() - {prefix}created_at)::float"
_NOTIFICATION_COLUMNS = f"{', '.join(_NOTIFICATION_NAMES)}, {_AGE.format(prefix='')}"


def save_reply(
    conn: psycopg.Connection,
    *,
    event_key: str,
    user_id: int | None,
    chat_id: int,
    reply_to: int | None,
    text: str,
    link: str | None,
    lease_seconds: int,
) -> int | None:
    """Ответ бота в outbox. Пока идёт аренда, отправитель worker его не берёт: бот
    отправляет ответ сам. None, если такой ответ уже записан."""
    row = conn.execute(
        """
        INSERT INTO notifications_outbox (
            user_id, event_key, kind, chat_id, reply_to_message_id, text,
            button_url, next_attempt_at
        )
        VALUES (%s, %s, 'reply', %s, %s, %s, %s, now() + make_interval(secs => %s))
        ON CONFLICT (document_id, event_key) DO NOTHING
        RETURNING id
        """,
        (user_id, event_key, chat_id, reply_to, text, link, lease_seconds),
    ).fetchone()
    return None if row is None else row[0]


def fetch_notification(
    conn: psycopg.Connection, notification_id: int
) -> Notification | None:
    row = conn.execute(
        f"SELECT {_NOTIFICATION_COLUMNS} FROM notifications_outbox WHERE id = %s",
        (notification_id,),
    ).fetchone()
    return None if row is None else Notification(*row)


def mark_notification_sent(
    conn: psycopg.Connection, notification_id: int, message_id: int | None = None
) -> None:
    """Сообщение ушло. Записывается и тогда, когда его тем временем отменили: в чат оно
    уже доставлено. message_id это номер сообщения в чате: на сводку документа отвечает
    вопрос о его втором листе."""
    conn.execute(
        """
        UPDATE notifications_outbox
        SET status = 'sent', attempts = attempts + 1, finished_at = now(),
            last_error = NULL, sent_message_id = %s
        WHERE id = %s
        """,
        (message_id, notification_id),
    )


def close_notification(
    conn: psycopg.Connection,
    notification_id: int,
    status: str,
    error: str | None = None,
    *,
    count_attempt: bool = False,
) -> bool:
    """Закрывает ожидающее уведомление: недоставляемо, просрочено или отменено."""
    cur = conn.execute(
        """
        UPDATE notifications_outbox
        SET status = %s, last_error = %s, finished_at = now(),
            attempts = attempts + %s
        WHERE id = %s AND status = 'pending'
        """,
        (status, error, int(count_attempt), notification_id),
    )
    return cur.rowcount == 1


def delay_notification(
    conn: psycopg.Connection,
    notification_id: int,
    delay_seconds: float,
    error: str | None = None,
    *,
    count_attempt: bool,
) -> None:
    """Переносит следующую попытку. Отменённое тем временем не оживляет."""
    conn.execute(
        """
        UPDATE notifications_outbox
        SET next_attempt_at = now() + make_interval(secs => %s),
            attempts = attempts + %s,
            last_error = %s
        WHERE id = %s AND status = 'pending'
        """,
        (delay_seconds, int(count_attempt), error, notification_id),
    )


def save_update_result(
    conn: psycopg.Connection, update_id: int, result: dict[str, Any]
) -> None:
    """Итог приёма файла из альбома: по нему собирается общий ответ, даже после
    перезапуска бота."""
    conn.execute(
        "UPDATE telegram_updates SET result = %s WHERE update_id = %s",
        (Jsonb(result), update_id),
    )


def fetch_album_results(
    conn: psycopg.Connection, chat_id: int, media_group_id: str
) -> list[tuple[int, dict[str, Any]]]:
    """Итоги файлов альбома, о которых ещё не ответили, по порядку сообщений."""
    rows = conn.execute(
        """
        SELECT update_id, result FROM telegram_updates
        WHERE chat_id = %s AND media_group_id = %s AND result IS NOT NULL
          AND NOT coalesce((result ->> 'replied')::boolean, false)
        ORDER BY update_id
        """,
        (chat_id, media_group_id),
    ).fetchall()
    return [(row[0], row[1]) for row in rows]


def mark_album_replied(conn: psycopg.Connection, update_ids: list[int]) -> None:
    conn.execute(
        """
        UPDATE telegram_updates SET result = result || '{"replied": true}'
        WHERE update_id = ANY(%s)
        """,
        (update_ids,),
    )


def save_result_notification(
    conn: psycopg.Connection, document_id: int, kind: str
) -> None:
    """Сводка о результате распознавания в той же транзакции, что и смена статуса
    (PRD §7.2). После первого распознавания (после «Распознать заново» и смены типа в вебе
    сводки нет) и после распознавания, которое запустил сам бот (лист присоединён кнопкой в
    Telegram: запись «распознан заново» с via = telegram для этого прогона). Только для
    документа из Telegram, пока у владельца есть привязка. Ключ первой сводки result,
    следующих result:<прогон>. Чат не записывается: он берётся из привязки в момент
    отправки."""
    conn.execute(
        """
        INSERT INTO notifications_outbox (user_id, document_id, event_key, kind)
        SELECT d.user_id, d.id,
               CASE WHEN d.run_number = 1 THEN 'result'
                    ELSE 'result:' || d.run_number END,
               %s
        FROM documents d
        JOIN telegram_links l ON l.user_id = d.user_id
        WHERE d.id = %s AND d.source = 'telegram'
          AND (
              (d.run_number = 1 AND NOT EXISTS (
                  SELECT 1 FROM document_audit a
                  WHERE a.document_id = d.id AND a.action = 'type_changed'
              ))
              OR EXISTS (
                  SELECT 1 FROM document_audit a
                  WHERE a.document_id = d.id AND a.action = 'reprocessed'
                    AND a.details ->> 'via' = 'telegram'
                    AND (a.details ->> 'run_number')::int = d.run_number
              )
          )
        ON CONFLICT (document_id, event_key) DO NOTHING
        """,
        (kind, document_id),
    )


def cancel_document_notifications(conn: psycopg.Connection, document_id: int) -> None:
    """Неотправленные уведомления удалённого документа отменяются."""
    conn.execute(
        """
        UPDATE notifications_outbox SET status = 'cancelled', finished_at = now()
        WHERE document_id = %s AND status = 'pending'
        """,
        (document_id,),
    )


def claim_due_notifications(
    conn: psycopg.Connection, limit: int, lease_seconds: int
) -> list[Notification]:
    """Берёт уведомления, время которых пришло: сдвигает следующую попытку на срок аренды,
    и пока он идёт, другой отправитель их не видит. Захваченные другой транзакцией строки
    пропускаются (SKIP LOCKED)."""
    # CTE с MATERIALIZED выбирает строки один раз: подзапрос в WHERE с LIMIT и SKIP
    # LOCKED планировщик может выполнить повторно и захватить больше строк.
    columns = ", ".join(f"n.{name}" for name in _NOTIFICATION_NAMES)
    rows = conn.execute(
        f"""
        WITH due AS MATERIALIZED (
            SELECT id FROM notifications_outbox
            WHERE status = 'pending' AND next_attempt_at <= now()
            ORDER BY next_attempt_at, id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE notifications_outbox AS n
        SET next_attempt_at = now() + make_interval(secs => %s)
        FROM due
        WHERE n.id = due.id
        RETURNING {columns}, {_AGE.format(prefix="n.")}
        """,
        (limit, lease_seconds),
    ).fetchall()
    return sorted((Notification(*row) for row in rows), key=lambda item: item.id)


def delete_expired_telegram_codes(conn: psycopg.Connection) -> int:
    return conn.execute(
        "DELETE FROM telegram_link_codes WHERE expires_at < now()"
    ).rowcount


def delete_old_updates(conn: psycopg.Connection, days: int) -> int:
    return conn.execute(
        "DELETE FROM telegram_updates "
        "WHERE processed_at < now() - make_interval(days => %s)",
        (days,),
    ).rowcount
