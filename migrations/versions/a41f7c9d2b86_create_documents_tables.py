"""create documents tables

Revision ID: a41f7c9d2b86
Revises: 62c485ef5f79
Create Date: 2026-11-21 15:40:12.318204

Таблицы документов (PRD §4): documents, document_pages, document_lines,
document_checks, document_audit и справочник ставок НДС vat_rates.

Решения:
- Строки чека и накладной З-2 лежат в одной таблице document_lines. Колонки общие
  (quantity, price, amount), а у З-2 графа 6 («отпущено») это quantity, графа 8
  («сумма с НДС») это amount. Названия граф сопоставляются в documents.py.
- Все поля документа лежат в documents.fields (JSONB) вместе с уверенностью и источником.
  Колонки doc_number, doc_date, issued_at, counterparty_*, fiscal_sign, total, vat_total
  дублируют часть полей ради фильтров и сортировки реестра. Приложение пересчитывает их
  из fields при каждой записи, отдельно они не меняются.
- document_audit не ссылается на documents: записи журнала должны пережить удаление
  документа (PRD §7.9). Журнал принадлежит пользователю (owner_id) и уходит вместе с ним.
- Уникальность position в строках проверяется в конце транзакции: так при правке
  документа строки можно переставлять местами.
- document_pages и document_checks заполняются на этапах 2-4, но создаются сейчас.

Расширение pg_trgm ускоряет поиск подстроки (ILIKE) по реестру. downgrade его не удаляет:
оно могло быть в базе до этой миграции, а на таблицы, которых уже нет, не влияет.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a41f7c9d2b86"
down_revision: str | Sequence[str] | None = "62c485ef5f79"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT_ACTIONS = (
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
)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.execute("""
        CREATE TABLE vat_rates (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            percent NUMERIC(5,2) CHECK (percent >= 0),
            valid_from DATE,
            valid_to DATE,
            CONSTRAINT vat_rates_period_check
                CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_to >= valid_from)
        )
    """)

    # valid_from и valid_to включительно, пустое значение означает «без ограничения».
    op.execute("""
        INSERT INTO vat_rates (code, name, percent, valid_from, valid_to) VALUES
            ('vat12', '12%', 12, NULL, '2025-12-31'),
            ('vat16', '16%', 16, '2026-01-01', NULL),
            ('vat5', '5% (медикаменты и медицинские услуги)', 5, '2026-01-01', NULL),
            ('vat0', '0%', 0, NULL, NULL),
            ('novat', 'Без НДС', NULL, NULL, NULL)
    """)

    op.execute("""
        CREATE TABLE documents (
            id BIGSERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL,
            type TEXT NOT NULL CHECK (type IN ('receipt', 'z2', 'unknown')),
            status TEXT NOT NULL CHECK (
                status IN ('uploaded', 'processing', 'needs_review', 'verified', 'failed')
            ),
            source TEXT NOT NULL CHECK (source IN ('web', 'telegram', 'manual')),
            sha256 TEXT CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            file_name TEXT,
            file_format TEXT,
            page_count INTEGER CHECK (page_count >= 0),
            run_number INTEGER NOT NULL DEFAULT 1 CHECK (run_number >= 1),
            ocr_engine TEXT CHECK (ocr_engine IN ('luna6', 'tesseract', 'mixed')),
            parse_mode TEXT CHECK (parse_mode IN ('llm', 'rules')),
            fields JSONB NOT NULL DEFAULT '{}',
            doc_number TEXT,
            doc_date DATE,
            issued_at TIMESTAMPTZ,
            counterparty_name TEXT,
            counterparty_bin TEXT CHECK (counterparty_bin ~ '^[0-9]{12}$'),
            fiscal_sign TEXT,
            total NUMERIC(15,2) CHECK (total >= 0),
            vat_total NUMERIC(15,2) CHECK (vat_total >= 0),
            warnings_count INTEGER NOT NULL DEFAULT 0 CHECK (warnings_count >= 0),
            version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            last_error TEXT,
            heartbeat_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            processing_started_at TIMESTAMPTZ,
            processed_at TIMESTAMPTZ,
            confirmed_at TIMESTAMPTZ,
            confirmed_by INTEGER,
            CONSTRAINT fk_documents_users
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
            CONSTRAINT fk_documents_confirmed_by
                FOREIGN KEY (confirmed_by) REFERENCES users (id) ON DELETE SET NULL
        )
    """)

    op.execute("""
        CREATE UNIQUE INDEX uq_documents_user_sha256
            ON documents (user_id, sha256) WHERE sha256 IS NOT NULL
    """)
    op.execute(
        "CREATE INDEX idx_documents_user_created ON documents (user_id, created_at DESC, id DESC)"
    )
    op.execute(
        "CREATE INDEX idx_documents_user_doc_date ON documents (user_id, doc_date)"
    )
    op.execute(
        "CREATE INDEX idx_documents_user_issued_at ON documents (user_id, issued_at)"
    )
    op.execute("CREATE INDEX idx_documents_user_status ON documents (user_id, status)")
    # Поиск похожих документов (проверка на дубликаты, этап 2).
    op.execute("""
        CREATE INDEX idx_documents_user_fiscal_sign
            ON documents (user_id, fiscal_sign) WHERE fiscal_sign IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX idx_documents_user_duplicate_key
            ON documents (user_id, counterparty_bin, doc_number, doc_date)
    """)
    # Поиск подстроки без учёта регистра (реестр, этап 2).
    op.execute("""
        CREATE INDEX idx_documents_counterparty_name_trgm
            ON documents USING gin (counterparty_name gin_trgm_ops)
    """)
    op.execute("""
        CREATE INDEX idx_documents_doc_number_trgm
            ON documents USING gin (doc_number gin_trgm_ops)
    """)

    op.execute("""
        CREATE TABLE document_pages (
            id BIGSERIAL PRIMARY KEY,
            document_id BIGINT NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
            page_number INTEGER NOT NULL CHECK (page_number >= 1),
            original_key TEXT,
            processed_key TEXT,
            ocr_text TEXT,
            ocr_engine TEXT CHECK (ocr_engine IN ('luna6', 'tesseract')),
            warnings JSONB NOT NULL DEFAULT '[]',
            CONSTRAINT uq_document_pages_number UNIQUE (document_id, page_number)
        )
    """)

    op.execute("""
        CREATE TABLE document_lines (
            id BIGSERIAL PRIMARY KEY,
            document_id BIGINT NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 1),
            line_no INTEGER,
            name TEXT,
            nomenclature_number TEXT,
            unit TEXT,
            qty_to_release NUMERIC(15,3) CHECK (qty_to_release > 0),
            quantity NUMERIC(15,3) CHECK (quantity > 0),
            price NUMERIC(15,2) CHECK (price >= 0),
            amount NUMERIC(15,2) CHECK (amount >= 0),
            discount NUMERIC(15,2) CHECK (discount >= 0),
            vat_rate TEXT,
            vat_amount NUMERIC(15,2) CHECK (vat_amount >= 0),
            category_id INTEGER,
            confidence JSONB NOT NULL DEFAULT '{}',
            sources JSONB NOT NULL DEFAULT '{}',
            CONSTRAINT fk_document_lines_vat_rates
                FOREIGN KEY (vat_rate) REFERENCES vat_rates (code),
            CONSTRAINT fk_document_lines_categories
                FOREIGN KEY (category_id) REFERENCES categories (id),
            CONSTRAINT uq_document_lines_position
                UNIQUE (document_id, position) DEFERRABLE INITIALLY DEFERRED
        )
    """)
    op.execute(
        "CREATE INDEX idx_document_lines_category ON document_lines (category_id)"
    )
    op.execute("""
        CREATE INDEX idx_document_lines_name_trgm
            ON document_lines USING gin (name gin_trgm_ops)
    """)

    op.execute("""
        CREATE TABLE document_checks (
            id BIGSERIAL PRIMARY KEY,
            document_id BIGINT NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
            code TEXT NOT NULL,
            result TEXT NOT NULL CHECK (result IN ('passed', 'failed', 'skipped')),
            message TEXT,
            fields JSONB NOT NULL DEFAULT '[]',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_document_checks_code UNIQUE (document_id, code)
        )
    """)

    actions = ", ".join(f"'{action}'" for action in AUDIT_ACTIONS)
    op.execute(f"""
        CREATE TABLE document_audit (
            id BIGSERIAL PRIMARY KEY,
            owner_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            document_id BIGINT,
            actor TEXT NOT NULL CHECK (actor IN ('user', 'system')),
            action TEXT NOT NULL CHECK (action IN ({actions})),
            field_path TEXT,
            old_value JSONB,
            new_value JSONB,
            details JSONB,
            request_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE INDEX idx_document_audit_document
            ON document_audit (document_id, id) WHERE document_id IS NOT NULL
    """)
    op.execute("CREATE INDEX idx_document_audit_owner ON document_audit (owner_id, id)")


def downgrade() -> None:
    op.execute("DROP TABLE document_audit")
    op.execute("DROP TABLE document_checks")
    op.execute("DROP TABLE document_lines")
    op.execute("DROP TABLE document_pages")
    op.execute("DROP TABLE documents")
    op.execute("DROP TABLE vat_rates")
