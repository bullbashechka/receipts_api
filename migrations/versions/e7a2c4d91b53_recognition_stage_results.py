"""recognition stage results

Revision ID: e7a2c4d91b53
Revises: d5b3f8a1c260
Create Date: 2026-11-24 12:00:00.000000

Этап 4: конвейер распознавания.

- document_stage_results: результат каждого этапа конвейера (QR, тип, извлечение полей) с
  номером прогона. Повторная обработка (после сбоя worker, после смены типа) пропускает этапы,
  у которых уже есть результат, и не вызывает luna6 и LLM повторно (PRD §7.1). Тексты страниц
  и обработанные изображения лежат в document_pages.
- documents.recognition: что распознавание узнало о документе, кроме полей: данные QR,
  признаки «несколько документов» и «чек возврата», режимы разбора.
- documents.lines_edited: пользователь менял строки. «Распознать заново» сохраняет такие
  строки вместе с исправленными полями.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7a2c4d91b53"
down_revision: str | Sequence[str] | None = "d5b3f8a1c260"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE document_stage_results (
            document_id BIGINT NOT NULL
                REFERENCES documents (id) ON DELETE CASCADE,
            run_number INTEGER NOT NULL,
            stage TEXT NOT NULL CHECK (stage IN ('qr', 'type', 'extract', 'kept')),
            result JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (document_id, run_number, stage)
        )
    """)
    op.execute("""
        ALTER TABLE documents
            ADD COLUMN recognition JSONB,
            ADD COLUMN lines_edited BOOLEAN NOT NULL DEFAULT false
    """)


def downgrade() -> None:
    op.execute(
        "ALTER TABLE documents DROP COLUMN lines_edited, DROP COLUMN recognition"
    )
    op.execute("DROP TABLE document_stage_results")
