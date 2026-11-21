"""lowercase user emails

Revision ID: 62c485ef5f79
Revises: 399c026bd8fb
Create Date: 2026-11-21 13:29:07.796770

Приводит email существующих пользователей к нижнему регистру и запрещает почту,
которая различается только регистром (уникальный индекс по lower(email)).

Если такие аккаунты уже есть (например, Ivan@mail.ru и ivan@mail.ru), миграция
останавливается и ничего не меняет: объединять их должен человек. В сообщении
только номера аккаунтов, без email.

Регистр приводится методом str.lower() в Python, так же, как это делает
приложение при регистрации и входе. Postgres lower() на редких символах ведёт
себя иначе, поэтому UPDATE ему не доверен.

downgrade удаляет индекс. Прежний регистр букв в email не восстанавливается.
"""

from collections import defaultdict
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "62c485ef5f79"
down_revision: str | Sequence[str] | None = "399c026bd8fb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "users_email_lower_key"


def upgrade() -> None:
    bind = op.get_bind()

    rows = bind.execute(sa.text("SELECT id, email FROM users ORDER BY id")).all()

    by_lowered: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for user_id, email in rows:
        by_lowered[email.lower()].append((user_id, email))

    conflicts = [users for users in by_lowered.values() if len(users) > 1]
    if conflicts:
        groups = "\n".join(
            "  - id " + ", ".join(str(user_id) for user_id, _ in users)
            for users in conflicts
        )
        all_ids = ", ".join(str(user_id) for users in conflicts for user_id, _ in users)
        raise RuntimeError(
            "Миграция остановлена, ничего не изменено: есть аккаунты, у которых "
            "email различается только регистром.\n"
            f"Группы дубликатов ({len(conflicts)}):\n{groups}\n"
            "Объедините или удалите дубликаты вручную и запустите миграцию снова. "
            "Посмотреть email этих аккаунтов:\n"
            f"  SELECT id, email, created_at FROM users WHERE id IN ({all_ids}) "
            "ORDER BY lower(email), id;"
        )

    to_update = [
        {"id": user_id, "email": lowered}
        for lowered, users in by_lowered.items()
        for user_id, email in users
        if email != lowered
    ]
    if to_update:
        bind.execute(
            sa.text("UPDATE users SET email = :email WHERE id = :id"), to_update
        )

    op.execute(f"CREATE UNIQUE INDEX {INDEX_NAME} ON users (lower(email))")


def downgrade() -> None:
    op.execute(f"DROP INDEX {INDEX_NAME}")
