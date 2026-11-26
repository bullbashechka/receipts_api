"""document sheets: files attached to a document as its next pages

Revision ID: c8e4f2a9d317
Revises: b3d9f1a7c602
Create Date: 2026-11-26 10:00:00.000000

Лист, сфотографированный отдельно (второй лист накладной), присоединяется к документу как
его следующие страницы. Присоединённый документ удаляется, а его файл переезжает под префикс
документа и описывается строкой document_sheets.

- from_document_id: номер присоединённого документа. По нему идут листы (порядок загрузки) и
  строится ключ объекта; внешнего ключа нет, документа уже нет.
- UNIQUE (user_id, sha256): повторная загрузка того же файла это дубликат документа, к
  которому лист присоединён.
- Действия журнала: sheet_attached у документа, к которому присоединили лист, и attached у
  присоединённого (со снимком, как при удалении).
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e4f2a9d317"
down_revision: str | Sequence[str] | None = "b3d9f1a7c602"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_ACTIONS = (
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
    "processing_failed",
    "filled_manually",
)
NEW_ACTIONS = ("sheet_attached", "attached")


def _actions_check(actions: Sequence[str]) -> str:
    listed = ", ".join(f"'{action}'" for action in actions)
    return (
        "ALTER TABLE document_audit ADD CONSTRAINT document_audit_action_check "
        f"CHECK (action IN ({listed}))"
    )


def upgrade() -> None:
    op.execute("""
        CREATE TABLE document_sheets (
            id BIGSERIAL PRIMARY KEY,
            document_id BIGINT NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            from_document_id BIGINT NOT NULL,
            object_key TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            file_name TEXT,
            file_format TEXT NOT NULL
                CHECK (file_format IN ('jpg', 'png', 'heic', 'pdf')),
            page_count INTEGER CHECK (page_count >= 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_document_sheets_user_sha256 UNIQUE (user_id, sha256),
            CONSTRAINT uq_document_sheets_document_from UNIQUE (document_id, from_document_id)
        )
    """)

    op.execute("ALTER TABLE document_audit DROP CONSTRAINT document_audit_action_check")
    op.execute(_actions_check((*OLD_ACTIONS, *NEW_ACTIONS)))


def downgrade() -> None:
    actions = ", ".join(f"'{action}'" for action in NEW_ACTIONS)
    op.execute(f"DELETE FROM document_audit WHERE action IN ({actions})")
    op.execute("ALTER TABLE document_audit DROP CONSTRAINT document_audit_action_check")
    op.execute(_actions_check(OLD_ACTIONS))

    op.execute("DROP TABLE document_sheets")
