"""telegram bot tables and notifications outbox

Revision ID: b3d9f1a7c602
Revises: e7a2c4d91b53
Create Date: 2026-11-25 12:00:00.000000

Этап 6: Telegram-бот и доставка уведомлений (PRD §6.2, §7.2).

- telegram_links: привязка аккаунта веб-приложения к Telegram. Один к одному в обе стороны.
- telegram_link_codes: SHA-256 одноразового кода привязки. У пользователя не больше одного:
  новый код заменяет прежний.
- telegram_updates: обработанные update_id. Запись идёт в одной транзакции с документом,
  поэтому после перезапуска бот не принимает файл дважды. result хранит итог приёма файла:
  по нему ответ на альбом собирается заново.
- telegram_state: смещение long polling (последний обработанный update_id).
- notifications_outbox: исходящие сообщения. Ответы бота (kind = reply) хранят чат и готовый
  текст, сводки о документах (recognized, failed) строятся в момент отправки, а чат берётся из
  привязки. Уникальность (document_id, event_key) делает уведомление идемпотентным;
  document_id без внешнего ключа: уведомление удалённого документа отменяется, а не исчезает.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3d9f1a7c602"
down_revision: str | Sequence[str] | None = "e7a2c4d91b53"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE telegram_links (
            user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
            telegram_user_id BIGINT NOT NULL UNIQUE,
            chat_id BIGINT NOT NULL,
            username TEXT,
            linked_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE telegram_link_codes (
            code_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL UNIQUE REFERENCES users (id) ON DELETE CASCADE,
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE telegram_updates (
            update_id BIGINT PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            media_group_id TEXT,
            result JSONB,
            processed_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE INDEX idx_telegram_updates_media_group
            ON telegram_updates (chat_id, media_group_id)
            WHERE media_group_id IS NOT NULL
    """)
    op.execute(
        "CREATE INDEX idx_telegram_updates_processed_at "
        "ON telegram_updates (processed_at)"
    )
    op.execute("""
        CREATE TABLE telegram_state (
            id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            last_update_id BIGINT NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE notifications_outbox (
            id BIGSERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users (id) ON DELETE CASCADE,
            document_id BIGINT,
            event_key TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('reply', 'recognized', 'failed')),
            chat_id BIGINT,
            reply_to_message_id BIGINT,
            text TEXT,
            button_url TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending', 'sent', 'undeliverable', 'expired', 'cancelled'
                )),
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at TIMESTAMPTZ,
            last_error TEXT,
            CONSTRAINT notifications_outbox_reply_is_complete
                CHECK (kind <> 'reply' OR (chat_id IS NOT NULL AND text IS NOT NULL)),
            CONSTRAINT notifications_outbox_summary_has_document
                CHECK (kind = 'reply' OR (document_id IS NOT NULL AND user_id IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX notifications_outbox_event_key
            ON notifications_outbox (document_id, event_key) NULLS NOT DISTINCT
    """)
    op.execute("""
        CREATE INDEX idx_notifications_outbox_pending
            ON notifications_outbox (next_attempt_at) WHERE status = 'pending'
    """)


def downgrade() -> None:
    op.execute("DROP TABLE notifications_outbox")
    op.execute("DROP TABLE telegram_state")
    op.execute("DROP TABLE telegram_updates")
    op.execute("DROP TABLE telegram_link_codes")
    op.execute("DROP TABLE telegram_links")
