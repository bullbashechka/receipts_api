"""notifications_outbox.sent_message_id

Revision ID: d2a7e5c1f904
Revises: c8e4f2a9d317
Create Date: 2026-11-26 13:00:00.000000

Номер отправленного сообщения в чате. Вопрос о втором листе документа приходит ответом на
сводку этого документа: тогда в Telegram над вопросом видно, к какой накладной он относится.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d2a7e5c1f904"
down_revision: str | Sequence[str] | None = "c8e4f2a9d317"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE notifications_outbox ADD COLUMN sent_message_id BIGINT")


def downgrade() -> None:
    op.execute("ALTER TABLE notifications_outbox DROP COLUMN sent_message_id")
