"""trigram index on counterparty bin

Revision ID: 9c2e4a7b1d35
Revises: 3f6b9a1d8c47
Create Date: 2026-11-23 13:10:00.000000

Поиск по реестру (q) ищет подстроку и в БИН/ИИН контрагента. Без триграммного индекса эта
ветка поиска читала бы все документы пользователя, и страница реестра не укладывалась бы
в 300 мс на 100 000 документов (PRD §6.15). Индексы по номеру и наименованию уже есть.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9c2e4a7b1d35"
down_revision: str | Sequence[str] | None = "3f6b9a1d8c47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX idx_documents_counterparty_bin_trgm
            ON documents USING gin (counterparty_bin gin_trgm_ops)
    """)


def downgrade() -> None:
    op.execute("DROP INDEX idx_documents_counterparty_bin_trgm")
