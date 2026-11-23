"""Замер веб-загрузки (PRD §6.1, задача 3.4): пакет из 20 файлов по 10 МБ принимается, и сервер
отвечает не позднее чем через 2 секунды после получения тела запроса.

Скрипт регистрирует отдельного пользователя, загружает пакет через приложение в этом же
процессе (TestClient: настоящие Postgres, Redis и S3 из переменных окружения), замеряет время
запроса и удаляет всё созданное. Время включает разбор тела запроса: оно ближе к худшему
случаю, чем замер «после получения тела». Запускать только на тестовых сервисах.

    python scripts/bench_upload.py --confirm

Код выхода 1, если пакет не уложился в предел или не принят целиком.
"""

import argparse
import io
import secrets
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

LIMIT_SECONDS = 2.0
FILES = 20
FILE_BYTES = 10 * 1024 * 1024
REPEATS = 3
BENCH_EMAIL = "bench-upload@example.com"


def make_file(index: int) -> bytes:
    """Настоящий JPEG, дополненный нулями до предела размера. Цвет делает файлы разными."""
    from PIL import Image

    buffer = io.BytesIO()
    # Размер картинки разный у каждого файла: так меняется и сам файл (SHA-256).
    Image.new("RGB", (64 + index, 48), (200, 30, 30)).save(buffer, format="JPEG")
    body = buffer.getvalue()
    return body + b"\x00" * (FILE_BYTES - len(body))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--confirm", action="store_true", help="подтверждаю: сервисы тестовые"
    )
    parser.add_argument(
        "--no-storage",
        action="store_true",
        help="не писать в хранилище: стоимость самого приёма без записи объектов",
    )
    args = parser.parse_args()

    if not args.confirm:
        print("Скрипт пишет в базу и хранилище и удаляет данные. Добавьте --confirm.")
        return 2

    import psycopg
    from fastapi.testclient import TestClient

    from api import app
    from config import DATABASE_URL
    from deps import storage

    if args.no_storage:
        storage.put = lambda *a, **k: None  # type: ignore[method-assign]

    password = secrets.token_urlsafe(16)
    timings: list[float] = []
    ok = True

    with TestClient(app) as client:
        client.post("/auth/register", json={"email": BENCH_EMAIL, "password": password})
        token = client.post(
            "/auth/login", json={"email": BENCH_EMAIL, "password": password}
        ).json()["access_token"]
        user_id = client.get(
            "/me", headers={"Authorization": f"Bearer {token}"}
        ).json()["id"]

        try:
            for repeat in range(REPEATS):
                # Новые файлы на каждый прогон: иначе второй прогон был бы одними дубликатами.
                files = [
                    (
                        "files",
                        (
                            f"{repeat}-{n}.jpg",
                            make_file(n + repeat * FILES),
                            "image/jpeg",
                        ),
                    )
                    for n in range(FILES)
                ]
                started = time.perf_counter()
                response = client.post(
                    "/documents/upload",
                    files=files,
                    headers={"Authorization": f"Bearer {token}"},
                )
                elapsed = time.perf_counter() - started
                created = [r for r in response.json() if r["result"] == "created"]
                print(
                    f"прогон {repeat + 1}: {elapsed:.2f} с, код {response.status_code}, "
                    f"принято {len(created)} из {FILES}"
                )
                timings.append(elapsed)
                ok = ok and response.status_code == 202 and len(created) == FILES
        finally:
            with psycopg.connect(DATABASE_URL) as conn:
                conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
            storage.delete_prefix(f"{user_id}/")

    median = statistics.median(timings)
    print(f"медиана {median:.2f} с, предел {LIMIT_SECONDS:.1f} с")
    return 0 if ok and median <= LIMIT_SECONDS else 1


if __name__ == "__main__":
    sys.exit(main())
