"""Замер предобработки страницы 12 Мп (PRD §6.4: не больше 3 секунд).

Запуск из корня репозитория: python scripts/bench_preprocess.py
Нужен Tesseract (определение ориентации): без него поворот пропускается, и замер занижен.
Страница строится из тестового шрифта: лист на тёмном столе, чуть повёрнутый.
"""

import io
import os
import sys
import time

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

# Переменные окружения нужны config, который импортирует tesseract; замеру они не важны.
for name, value in {
    "DATABASE_URL": "postgresql://x:x@localhost/x",
    "REDIS_URL": "redis://localhost",
    "JWT_SECRET": "x" * 32,
    "S3_ENDPOINT_URL": "http://localhost:9000",
    "S3_ACCESS_KEY": "x",
    "S3_SECRET_KEY": "x",
    "S3_BUCKET": "bench-bucket",
}.items():
    os.environ.setdefault(name, value)

import make_scans as scans
from PIL import Image

import preprocess
import tesseract

TARGET_SECONDS = 3.0


def main() -> int:
    sheet = scans.page(
        scans.RECEIPT_LINES * 2, size=(2200, 2900), font_size=64, margin=120
    )
    photo = scans.on_dark_table(sheet, margin=400, angle=3)
    photo = photo.resize((4000, 3000))
    print(
        f"страница {photo.width}x{photo.height} = {photo.width * photo.height / 1e6:.1f} Мп"
    )
    print(
        f"Tesseract: {'есть' if tesseract.is_available() else 'НЕТ, поворот пропускается'}"
    )

    # Как на входе предобработки: страница, уже декодированная worker (длинная сторона 3000).
    photo.thumbnail((3000, 3000))
    buffer = io.BytesIO()
    photo.save(buffer, format="PNG", compress_level=3)
    data = buffer.getvalue()

    timings = []
    for _ in range(3):
        started = time.perf_counter()
        result = preprocess.preprocess_page(data)
        timings.append(time.perf_counter() - started)

    out = Image.open(io.BytesIO(result.png))
    print(
        f"результат {out.width}x{out.height}, предупреждения: {result.warnings or 'нет'}"
    )
    print("время, с: " + ", ".join(f"{t:.2f}" for t in timings))

    best = min(timings)
    ok = best <= TARGET_SECONDS
    print(
        f"лучший прогон {best:.2f} с, цель {TARGET_SECONDS:g} с: {'достигнута' if ok else 'НЕ достигнута'}"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
