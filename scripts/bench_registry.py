"""Замер скорости реестра (PRD §6.15, задача 2.5): страница из 100 документов не дольше
300 мс при 100 000 документов в базе.

Скрипт создаёт под отдельным пользователем 100 000 документов и по 3 строки к каждому,
замеряет типичные запросы реестра и удаляет всё созданное. Запускать только на тестовой
или локальной базе: он пишет и удаляет данные.

    python scripts/bench_registry.py --confirm
    python scripts/bench_registry.py --confirm --database-url postgresql://...

Код выхода 1, если какой-то запрос не уложился в предел.
"""

import argparse
import os
import secrets
import statistics
import sys
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

LIMIT_MS = 300
# Справочные случаи: в отчёте есть, но критерий PRD на них не распространяется.
INFORMATIONAL = {"глубокая страница (offset 50 000)"}
DOCUMENTS = 100_000
BENCH_EMAIL = "bench-registry@example.invalid"
REPEATS = 5


def populate(conn: psycopg.Connection, user_id: int) -> None:
    conn.execute(
        """
        INSERT INTO documents (
            user_id, type, status, source, fields, doc_number, doc_date,
            counterparty_name, counterparty_bin, total, warnings_count, created_at
        )
        SELECT %s,
               CASE WHEN g %% 5 = 0 THEN 'z2' ELSE 'receipt' END,
               (ARRAY['needs_review','verified','verified','verified','failed'])[g %% 5 + 1],
               (ARRAY['web','telegram','manual'])[g %% 3 + 1],
               '{}'::jsonb,
               'N-' || g,
               DATE '2025-01-01' + (g %% 700),
               'ТОО Контрагент ' || (g %% 500),
               lpad((g %% 500)::text, 12, '0'),
               (g %% 10000) / 10.0,
               g %% 3,
               now() - (g || ' minutes')::interval
        FROM generate_series(1, %s) g
        """,
        (user_id, DOCUMENTS),
    )
    conn.execute(
        """
        INSERT INTO document_lines (document_id, position, name, quantity, price, amount)
        SELECT d.id, p, 'Товар ' || ((d.id * p) %% 1000), 1, 10, 10
        FROM documents d, generate_series(1, 3) p
        WHERE d.user_id = %s
        """,
        (user_id,),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--confirm", action="store_true", help="разрешить запись в базу"
    )
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    args = parser.parse_args()

    if not args.confirm:
        print(
            "Скрипт пишет и удаляет данные. Добавьте --confirm и проверьте адрес базы."
        )
        return 2
    if not args.database_url:
        print("Задайте --database-url или DATABASE_URL.")
        return 2

    # config проверяет окружение при импорте: этому скрипту нужны только базы.
    os.environ["DATABASE_URL"] = args.database_url
    os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
    os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

    from db import RegistryFilter, fetch_documents

    with psycopg.connect(args.database_url) as conn:
        created = conn.execute(
            "INSERT INTO users (email, password_hash) VALUES (%s, 'x') RETURNING id",
            (BENCH_EMAIL,),
        ).fetchone()
        if created is None:
            raise RuntimeError("INSERT не вернул id")
        user_id = created[0]
        print(f"Создаю {DOCUMENTS} документов...", flush=True)
        populate(conn, user_id)

    try:
        with psycopg.connect(args.database_url, autocommit=True) as conn:
            conn.execute("VACUUM ANALYZE documents")
            conn.execute("VACUUM ANALYZE document_lines")

            cases = {
                "первая страница": (RegistryFilter(), "-uploaded_at", 0),
                "глубокая страница (offset 50 000)": (
                    RegistryFilter(),
                    "-uploaded_at",
                    50_000,
                ),
                "статус и период": (
                    RegistryFilter(statuses=["verified"], date_from=None, date_to=None),
                    "-date",
                    0,
                ),
                "контрагент по БИН": (
                    RegistryFilter(counterparty="000000000042"),
                    "-uploaded_at",
                    0,
                ),
                "контрагент по названию": (
                    RegistryFilter(counterparty="контрагент 42"),
                    "-uploaded_at",
                    0,
                ),
                "поиск по названию строки": (
                    RegistryFilter(q="товар 77"),
                    "-uploaded_at",
                    0,
                ),
                "есть замечания, сортировка по сумме": (
                    RegistryFilter(has_warnings=True),
                    "-total",
                    0,
                ),
            }

            failed = False
            for name, (filters, sort, offset) in cases.items():
                timings = []
                for _ in range(REPEATS):
                    started = time.perf_counter()
                    page = fetch_documents(
                        conn=conn,
                        user_id=user_id,
                        filters=filters,
                        sort=sort,
                        limit=100,
                        offset=offset,
                    )
                    timings.append((time.perf_counter() - started) * 1000)
                median, worst = statistics.median(timings), max(timings)
                slow = median > LIMIT_MS
                verdict = "ок" if not slow else "МЕДЛЕННО"
                if name in INFORMATIONAL:
                    verdict += " (справочно)"
                else:
                    failed |= slow
                print(
                    f"{name:<40} медиана {median:7.0f} мс, худший {worst:7.0f} мс, "
                    f"найдено {page.total_count:>6}  {verdict}"
                )
    finally:
        with psycopg.connect(args.database_url) as conn:
            conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
        print("Данные замера удалены.")

    print(
        f"Предел {LIMIT_MS} мс на страницу из 100 документов: {'не выполнен' if failed else 'выполнен'}"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
