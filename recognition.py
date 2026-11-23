"""Сборка распознанного документа из ответа модели или правил (PRD §6.7-§6.9).

Чистая логика без SQL и HTTP. Каждое значение проходит схему поля своего типа (то, что схема
не принимает, отбрасывается, остальное сохраняется), получает источник (`ocr_llm`,
`ocr_rules`, `qr`) и уверенность (confidence.py). QR-код оператора фискальных данных побеждает
распознанное значение: он записан кассой, а не прочитан с фото. Читалось ли значение с фото,
остаётся в `recognition.qr.replaced` для показа рядом с полем.

Кроме полей собираются признаки документа: «чек возврата» и «несколько документов».
"""

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ValidationError

import fallback_parse
import qr as qr_module
from amounts import normalize_money
from classify import Detected
from confidence import Page, field_confidence, header_kind, line_kind
from config import APP_TZ
from documents import (
    CODE_TO_COLUMN,
    HEADER_MODELS,
    LINE_MODELS,
    QR_CONFIDENCE,
    SOURCE_OCR_LLM,
    SOURCE_OCR_RULES,
    SOURCE_QR,
    LineRecord,
    recognized_line_record,
    registry_columns,
)
from handwriting import plain_text
from llm import Extraction

PARSE_MODE_LLM = "llm"
PARSE_MODE_RULES = "rules"

# Допуск сверки суммы с QR (PRD §6.8).
QR_TOTAL_TOLERANCE = Decimal("0.01")

# Статусы QR в `recognition.qr.status`.
QR_READ = "read"
QR_ABSENT = "absent"
QR_UNREADABLE = "unreadable"
QR_MULTIPLE = "multiple"

# Строки, которые не итог документа: скидка, налог, сдача, способ оплаты.
_NOT_A_TOTAL = ("скидк", "ндс", "ққс", "сдач", "налич", "карт", "к оплате")
_MONEY = re.compile(r"\d{1,3}(?:[\s ]\d{3})+[.,]\d{2}(?!\d)|\d+[.,]\d{2}(?!\d)")
_FISCAL_SIGN = re.compile(
    r"(?:(?<!\w)фп(?!\w)|фискальный признак)\D{0,15}(\d{6,})", re.IGNORECASE
)


@dataclass(frozen=True)
class Assembled:
    fields: dict[str, dict[str, Any]]
    lines: list[LineRecord]
    registry: dict[str, Any]
    recognition: dict[str, Any]


def _cap(*values: float) -> float:
    return min(values)


_ISO = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?")


def _normalized(kind: str | None, raw: str) -> str:
    """Приводит запись значения к виду, который понимает схема: деньги без пробелов, валюты и
    с точкой (PRD §6.7), даты в ISO."""
    raw = raw.strip()
    if kind in ("money", "quantity"):
        try:
            return str(normalize_money(raw))
        except ValueError:
            return raw
    if kind in ("date", "datetime") and not _ISO.fullmatch(raw):
        parsed = fallback_parse.moment_of(raw)
        if parsed is not None:
            return parsed[:10] if kind == "date" else parsed
    return raw


def _single(model: type[BaseModel], code: str, raw: Any) -> Any | None:
    """Значение одного поля по схеме типа; None, если схема его не принимает."""
    try:
        parsed = model.model_validate({code: raw})
    except ValidationError:
        return None
    return getattr(parsed, code)


def _stored(model: type[BaseModel], code: str, raw: Any) -> Any | None:
    """Значение в виде для documents.fields (JSON)."""
    try:
        parsed = model.model_validate({code: raw})
    except ValidationError:
        return None
    return parsed.model_dump(mode="json")[code]


def _header(
    doc_type: str,
    extraction: Extraction,
    source: str,
    detected: Detected | None,
    pages: Sequence[Page],
) -> dict[str, dict[str, Any]]:
    model = HEADER_MODELS[doc_type]
    ceiling = detected.confidence if detected else 1.0
    fields: dict[str, dict[str, Any]] = {}

    for code, (raw, model_confidence) in extraction.header.items():
        if raw is None or code not in model.model_fields:
            continue
        kind = header_kind(doc_type, code)
        value = _stored(model, code, _normalized(kind, raw))
        if value is None:
            continue

        fields[code] = {
            "value": value,
            "confidence": field_confidence(
                value=str(value),
                kind=kind,
                model=_cap(model_confidence, ceiling),
                pages=pages,
            ),
            "source": source,
        }

    return fields


def _lines(
    doc_type: str,
    extraction: Extraction,
    source: str,
    detected: Detected | None,
    pages: Sequence[Page],
    categories: Mapping[str, int],
    vat_codes: Collection[str],
) -> list[LineRecord]:
    model = LINE_MODELS[doc_type]
    ceiling = detected.confidence if detected else 1.0
    records: list[LineRecord] = []

    for raw_line in extraction.lines:
        values: dict[str, Any] = {}
        confidence: dict[str, float] = {}
        sources: dict[str, str] = {}

        for code, (raw, model_confidence) in raw_line.items():
            if raw is None:
                continue

            candidate: Any = raw
            if code == "category":
                # Модель называет категорию по имени, в документе хранится её номер.
                code = "category_id"
                candidate = categories.get(raw.strip().lower())
                if candidate is None:
                    continue
            elif code == "vat_rate" and raw not in vat_codes:
                continue

            kind = line_kind(doc_type, code)
            if isinstance(candidate, str):
                candidate = _normalized(kind, candidate)
            value = _single(model, code, candidate)
            if value is None:
                continue

            values[code] = value
            sources[code] = source
            confidence[code] = field_confidence(
                value=str(value),
                kind=kind,
                model=_cap(model_confidence, ceiling),
                pages=pages,
            )

        if values:
            records.append(
                recognized_line_record(
                    doc_type, values, confidence, sources, position=len(records) + 1
                )
            )

    return records


# --- QR ---


def _same_digits(a: str, b: str) -> bool:
    def norm(value: str) -> str:
        return value.replace(" ", "").lstrip("0")

    return norm(a) == norm(b)


def _qr_candidates(fiscal: qr_module.FiscalQr) -> dict[str, Any]:
    values = {
        "fiscal_sign": fiscal.fiscal_sign,
        "rnm": fiscal.rnm,
        "total": fiscal.total,
        "issued_at": fiscal.issued_at,
    }
    return {code: value for code, value in values.items() if value is not None}


def _agrees(code: str, recognized: Any, from_qr: Any) -> bool:
    """Совпадает ли распознанное значение со значением из QR (PRD §6.8)."""
    if code in ("fiscal_sign", "rnm"):
        return _same_digits(str(recognized), str(from_qr))
    if code == "total":
        return abs(Decimal(recognized) - from_qr) <= QR_TOTAL_TOLERANCE
    if code == "issued_at":

        def minute(moment: Any) -> Any:
            return moment.astimezone(APP_TZ).replace(second=0, microsecond=0)

        return minute(recognized) == minute(from_qr)
    return recognized == from_qr


def _merge_qr(
    fields: dict[str, dict[str, Any]], fiscal: qr_module.FiscalQr
) -> tuple[dict[str, Any], dict[str, str]]:
    """Значения из QR заменяют или дополняют поля чека. Возвращает данные QR для показа и
    то, что было прочитано с фото вместо них."""
    model = HEADER_MODELS["receipt"]
    replaced: dict[str, str] = {}
    shown: dict[str, Any] = {}

    for code, from_qr in _qr_candidates(fiscal).items():
        stored = _stored(model, code, from_qr)
        if stored is None:
            continue
        shown[code] = str(stored)

        current = fields.get(code)
        if current is not None:
            recognized = _single(model, code, current["value"])
            if recognized is not None and not _agrees(code, recognized, from_qr):
                replaced[code] = str(current["value"])

        fields[code] = {
            "value": stored,
            "confidence": QR_CONFIDENCE,
            "source": SOURCE_QR,
        }

    return shown, replaced


def _qr_meta(scan: qr_module.QrScan) -> dict[str, Any]:
    if len(scan.fiscal) > 1:
        return {"status": QR_MULTIPLE, "data": {}, "replaced": {}}
    if scan.fiscal:
        return {"status": QR_READ, "data": {}, "replaced": {}}
    if scan.unreadable:
        return {"status": QR_UNREADABLE, "data": {}, "replaced": {}}
    return {"status": QR_ABSENT, "data": {}, "replaced": {}}


# --- признаки документа ---


def _multiple_documents(
    doc_type: str, texts: Sequence[str], scan: qr_module.QrScan
) -> bool:
    """На страницах похоже несколько документов: больше одного фискального QR, фискального
    признака или (у чека) итога на одной странице."""
    if len(scan.fiscal) > 1:
        return True

    if doc_type != "receipt":
        return False

    signs = {match[1] for text in texts for match in _FISCAL_SIGN.finditer(text)}
    if len(signs) > 1:
        return True

    for text in texts:
        totals = set()
        for line in text.splitlines():
            lowered = line.strip().lower()
            if not lowered.startswith("итог") or any(
                w in lowered for w in _NOT_A_TOTAL
            ):
                continue
            found = _MONEY.search(line)
            if found:
                totals.add(re.sub(r"[\s ]", "", found.group()).replace(",", "."))
        if len(totals) > 1:
            return True

    return False


def assemble(
    *,
    doc_type: str,
    detected: Detected | None,
    extraction: Extraction,
    parse_mode: str,
    pages: Sequence[Page],
    qr: qr_module.QrScan,
    categories: Mapping[str, int],
    vat_codes: Collection[str],
) -> Assembled:
    """Поля, строки и признаки документа типа `doc_type`. `detected` это тип, найденный
    системой (его уверенность ограничивает уверенность полей), None, если тип выбрал человек."""
    source = SOURCE_OCR_LLM if parse_mode == PARSE_MODE_LLM else SOURCE_OCR_RULES

    fields = _header(doc_type, extraction, source, detected, pages)
    lines = _lines(doc_type, extraction, source, detected, pages, categories, vat_codes)

    texts = [plain_text(page.text) for page in pages]
    recognition: dict[str, Any] = {
        "is_return": False,
        "multiple_documents": _multiple_documents(doc_type, texts, qr),
    }

    if doc_type == "receipt":
        recognition["is_return"] = extraction.is_return or fallback_parse.is_return(
            "\n".join(texts)
        )

        meta = _qr_meta(qr)
        if meta["status"] == QR_READ:
            meta["data"], meta["replaced"] = _merge_qr(fields, qr.fiscal[0])
        recognition["qr"] = meta

    return Assembled(
        fields=fields,
        lines=lines,
        registry=registry_columns(doc_type, fields),
        recognition=recognition,
    )


def restore_kept_lines(
    doc_type: str, stored: Sequence[Mapping[str, Any]]
) -> list[LineRecord]:
    """Строки, которые человек менял до «Распознать заново», из этапа `kept`: значения,
    уверенность и источники остаются его. Значение, которое схема уже не принимает,
    отбрасывается."""
    model = LINE_MODELS[doc_type]
    records: list[LineRecord] = []

    for item in stored:
        columns = item["columns"]
        raw = {
            code: columns[column]
            for code, column in CODE_TO_COLUMN[doc_type].items()
            if columns.get(column) is not None
        }
        try:
            values = model.model_validate(raw).model_dump(exclude_none=True)
        except ValidationError:
            continue
        if not values:
            continue

        records.append(
            recognized_line_record(
                doc_type,
                values,
                {code: item["confidence"].get(code, 1.0) for code in values},
                {code: item["sources"].get(code, "user") for code in values},
                position=len(records) + 1,
            )
        )

    return records
