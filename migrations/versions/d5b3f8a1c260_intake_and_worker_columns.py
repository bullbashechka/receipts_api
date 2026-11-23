"""intake and worker columns

Revision ID: d5b3f8a1c260
Revises: 9c2e4a7b1d35
Create Date: 2026-11-24 09:00:00.000000

Этап 3: приём файлов и фоновая обработка.

- type_source: кто выбрал тип документа. «Распознать заново» сохраняет тип, который выбрал
  человек, и заново определяет тот, что определила система. У документов ручного ввода тип
  всегда выбран человеком.
- queued_at: с какого момента документ в статусе «загружен» можно ставить в очередь. Задача
  возврата берёт документы, у которых он старше 2 минут; при повторе после сбоя он стоит
  в будущем и держит документ до конца задержки.
- processing_lease: метка захвата документа обработчиком. Результат записывается только
  с той же меткой: если документ тем временем вернули в очередь или удалили, запоздавший
  обработчик ничего не испортит.
- Два новых действия журнала: ошибка обработки и «Заполнить вручную».
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d5b3f8a1c260"
down_revision: str | Sequence[str] | None = "9c2e4a7b1d35"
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
)
NEW_ACTIONS = ("processing_failed", "filled_manually")


def _actions_check(actions: Sequence[str]) -> str:
    listed = ", ".join(f"'{action}'" for action in actions)
    return (
        "ALTER TABLE document_audit ADD CONSTRAINT document_audit_action_check "
        f"CHECK (action IN ({listed}))"
    )


def upgrade() -> None:
    op.execute("""
        ALTER TABLE documents
            ADD COLUMN type_source TEXT NOT NULL DEFAULT 'system'
                CHECK (type_source IN ('system', 'user')),
            ADD COLUMN queued_at TIMESTAMPTZ,
            ADD COLUMN processing_lease UUID
    """)
    op.execute("UPDATE documents SET type_source = 'user' WHERE source = 'manual'")

    # Задача возврата ищет по этим индексам, а не по всей таблице документов.
    op.execute("""
        CREATE INDEX idx_documents_uploaded_queue
            ON documents (queued_at) WHERE status = 'uploaded'
    """)
    op.execute("""
        CREATE INDEX idx_documents_processing_heartbeat
            ON documents (heartbeat_at) WHERE status = 'processing'
    """)

    op.execute("ALTER TABLE document_audit DROP CONSTRAINT document_audit_action_check")
    op.execute(_actions_check((*OLD_ACTIONS, *NEW_ACTIONS)))


def downgrade() -> None:
    # Записи с новыми действиями в прежний набор не помещаются, журнал их теряет.
    actions = ", ".join(f"'{action}'" for action in NEW_ACTIONS)
    op.execute(f"DELETE FROM document_audit WHERE action IN ({actions})")
    op.execute("ALTER TABLE document_audit DROP CONSTRAINT document_audit_action_check")
    op.execute(_actions_check(OLD_ACTIONS))

    op.execute("DROP INDEX idx_documents_processing_heartbeat")
    op.execute("DROP INDEX idx_documents_uploaded_queue")
    op.execute("""
        ALTER TABLE documents
            DROP COLUMN processing_lease,
            DROP COLUMN queued_at,
            DROP COLUMN type_source
    """)
