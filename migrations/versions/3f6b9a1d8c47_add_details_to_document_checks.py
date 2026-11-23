"""add details to document_checks

Revision ID: 3f6b9a1d8c47
Revises: 7be2d05c91fa
Create Date: 2026-11-23 11:30:00.000000

Колонка details хранит то, что нужно проверке сверх сообщения. Сейчас это номера похожих
документов у проверки DUPLICATE: по ним при удалении документа находятся те, у кого
замечание о дубликате устарело (задача 2.3).
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3f6b9a1d8c47"
down_revision: str | Sequence[str] | None = "7be2d05c91fa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE document_checks ADD COLUMN details JSONB")
    # Поиск документов, у которых замечание о дубликате ссылается на удаляемый.
    op.execute("""
        CREATE INDEX idx_document_checks_duplicate
            ON document_checks USING gin (details jsonb_path_ops)
            WHERE code = 'DUPLICATE'
    """)


def downgrade() -> None:
    op.execute("DROP INDEX idx_document_checks_duplicate")
    op.execute("ALTER TABLE document_checks DROP COLUMN details")
