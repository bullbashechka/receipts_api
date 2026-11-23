"""Прогон конвейера распознавания на одном файле, в процессе, без базы, очереди и хранилища.

    python scripts/recognize_file.py путь/к/чеку.jpg [--no-llm] [--no-luna6]

Что нужно: Tesseract (резервный OCR и ориентация). Ключи из .env или окружения:
OPENAI_API_KEY (разбор LLM; без него работает резервный разбор правилами) и LUNA6_API_URL,
LUNA6_API_KEY, LUNA6_MODEL (основной OCR; без них текст читает Tesseract). Категорий и
справочника ставок НДС из базы здесь нет: берутся заготовленные.

Изображение уходит во внешние сервисы (luna6 и OpenAI), как и в самой системе. Не запускайте
скрипт на документах, которые нельзя передавать наружу.
"""

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# config проверяет окружение при импорте; для прогона без базы подставляем заглушки.
for name, value in {
    "DATABASE_URL": "postgresql://x:x@localhost/x",
    "REDIS_URL": "redis://localhost",
    "JWT_SECRET": "x" * 32,
    "S3_ENDPOINT_URL": "http://localhost:9000",
    "S3_ACCESS_KEY": "x",
    "S3_SECRET_KEY": "x",
    "S3_BUCKET": "recognize-script",
}.items():
    os.environ.setdefault(name, value)

import classify
import config
import extraction
import ocr
import pipeline
import preprocess
import qr
import recognition
import tesseract
from confidence import Page
from handwriting import plain_text
from llm import LLMClient
from luna6 import Luna6Client
from resilience import CircuitBreaker, Deadline

CATEGORIES = [
    "Продукты",
    "Транспорт",
    "Хозтовары",
    "Одежда",
    "Здоровье",
    "Рестораны",
    "Связь",
    "Прочее",
]
VAT_RATES = [
    ("vat12", "12%"),
    ("vat16", "16%"),
    ("vat5", "5%"),
    ("vat0", "0%"),
    ("novat", "Без НДС"),
]

FORMATS = {b"\xff\xd8\xff": "jpg", b"\x89PNG": "png", b"%PDF": "pdf"}


def detect_format(data: bytes) -> str:
    for signature, name in FORMATS.items():
        if data.startswith(signature):
            return name
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return "heic"
    raise SystemExit("Формат файла не поддерживается: нужны JPG, PNG, HEIC или PDF")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--no-llm", action="store_true", help="разбор правилами")
    parser.add_argument("--no-luna6", action="store_true", help="OCR только Tesseract")
    args = parser.parse_args()

    data = args.file.read_bytes()
    file_format = detect_format(data)

    print(
        f"Файл {args.file.name}, формат {file_format}, Tesseract: "
        f"{'есть' if tesseract.is_available() else 'НЕТ'}"
    )

    luna6 = None
    if not args.no_luna6:
        luna6 = Luna6Client(
            config.LUNA6_API_URL,
            config.LUNA6_API_KEY,
            config.LUNA6_MODEL,
            config.LUNA6_TIMEOUT_SECONDS,
            breaker=CircuitBreaker("luna6"),
        )
    llm = None
    if not args.no_llm:
        llm = LLMClient(
            config.API_KEY,
            config.OPENAI_BASE_URL,
            config.LLM_MODEL,
            config.LLM_TIMEOUT_SECONDS,
            breaker=CircuitBreaker("llm"),
        )

    print(
        f"OCR: {'luna6' if luna6 and luna6.enabled else 'Tesseract'}, "
        f"разбор: {'LLM' if llm and llm.enabled else 'правила'}"
    )

    started = time.perf_counter()
    rendered = pipeline.render_pages(data, file_format)
    pages: list[Page] = []
    page_images: list[bytes] = []
    deadline = Deadline(config.OCR_BUDGET_SECONDS)

    for number, original in enumerate(rendered, start=1):
        processed = preprocess.preprocess_page(original)
        page_images += [processed.png, original]
        result = ocr.read_page(processed.png, luna6=luna6, deadline=deadline)
        pages.append(Page(text=result.text, engine=result.engine))
        notes = f", предупреждения: {processed.warnings}" if processed.warnings else ""
        print(
            f"  страница {number}: {result.engine}, {len(result.text)} символов{notes}"
        )

    text = "\f".join(plain_text(page.text) for page in pages)
    print(f"Прочитано за {time.perf_counter() - started:.1f} с\n")
    if not text.strip():
        print("На изображении не найден текст")
        return 1

    scan = qr.scan(page_images)
    detected = classify.classify(
        text,
        fiscal_qr=bool(scan.fiscal),
        llm=llm,
        deadline=Deadline(config.PARSE_BUDGET_SECONDS),
    )
    print(
        f"Тип: {detected.type} (уверенность {detected.confidence}, способ {detected.method})"
    )
    print(
        f"QR: найден={scan.found}, фискальных={len(scan.fiscal)}, "
        f"нечитаемый={scan.unreadable}, чужих={scan.ignored}"
    )
    if detected.type not in ("receipt", "z2"):
        print("Тип не определён: полей нет")
        return 0

    extracted = extraction.extract(
        detected.type,
        text,
        llm=llm,
        cache=None,
        categories=CATEGORIES,
        vat_rates=VAT_RATES,
        deadline=Deadline(config.PARSE_BUDGET_SECONDS),
    )
    assembled = recognition.assemble(
        doc_type=detected.type,
        detected=detected,
        extraction=extracted.extraction,
        parse_mode=extracted.mode,
        pages=pages,
        qr=scan,
        categories={
            name.lower(): index for index, name in enumerate(CATEGORIES, start=1)
        },
        vat_codes={code for code, _ in VAT_RATES},
    )

    print(f"Разбор: {extracted.mode}\n\nПоля:")
    for code, item in assembled.fields.items():
        print(
            f"  {code:24} {item['value']!s:32} {item['confidence']:.2f}  {item['source']}"
        )

    if assembled.lines:
        print("\nСтроки:")
        for index, line in enumerate(assembled.lines, start=1):
            shown = {c: v for c, v in line.columns.items() if v is not None}
            print(f"  {index}. {shown}")
            print(f"     уверенность: {line.confidence}")

    print(f"\nПризнаки: {assembled.recognition}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
