"""Сборка распознанного документа из ответа модели (PRD §6.7-§6.9): значения проходят схему
типа, получают уверенность и источник, QR побеждает распознанное, выставляются признаки
«чек возврата» и «несколько документов»."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import llm
import qr
import recognition
from classify import Detected
from confidence import Page
from llm import Extraction

ALMATY = ZoneInfo("Asia/Almaty")
CATEGORIES = {"продукты": 1, "транспорт": 2}
VAT = {"vat12", "vat16", "novat"}
RULES_DETECTED = Detected("receipt", 0.95, "rules")
GOOD_TEXT = "ИТОГО: 1 050,00 Дата 15.12.2025 14:32:10 БИН 000740001307 Чек № 1234567"


def extraction(
    doc_type="receipt", header=None, lines=None, is_return=False
) -> Extraction:
    full: dict[str, llm.Raw] = {
        code: (None, 0.0) for code in llm.header_codes(doc_type)
    }
    full.update(header or {})
    built = []
    for line in lines or []:
        row: dict[str, llm.Raw] = {
            code: (None, 0.0) for code in llm.line_codes(doc_type)
        }
        row.update(line)
        built.append(row)
    return Extraction(header=full, lines=built, is_return=is_return)


def assemble(
    *,
    doc_type="receipt",
    ext: Extraction | None = None,
    mode="llm",
    text=GOOD_TEXT,
    engine="luna6",
    detected: Detected | None = RULES_DETECTED,
    scan: qr.QrScan | None = None,
    pages: list[Page] | None = None,
):
    return recognition.assemble(
        doc_type=doc_type,
        detected=detected,
        extraction=ext if ext is not None else extraction(doc_type),
        parse_mode=mode,
        pages=pages if pages is not None else [Page(text, engine)],
        qr=scan or qr.QrScan(found=False, unreadable=False),
        categories=CATEGORIES,
        vat_codes=VAT,
    )


def fiscal_qr(**overrides) -> qr.FiscalQr:
    values: dict[str, Any] = {
        "fiscal_sign": "9876543210",
        "rnm": "600400123456",
        "total": Decimal("1050.00"),
        "issued_at": datetime(2025, 12, 15, 14, 32, 10, tzinfo=ALMATY),
    }
    values.update(overrides)
    return qr.FiscalQr(**values)


def scan_of(*fiscal: qr.FiscalQr, ignored: int = 0) -> qr.QrScan:
    return qr.QrScan(found=True, unreadable=False, fiscal=list(fiscal), ignored=ignored)


# --- шапка ---


def test_values_are_typed_and_marked_with_their_source_and_confidence():
    ext = extraction(
        header={
            "total": ("1 050,00 ₸", 0.97),
            "issued_at": ("2025-12-15T14:32:10", 0.9),
            "seller_bin": ("000740001307", 0.9),
            "receipt_number": ("1234567", 0.8),
        }
    )

    result = assemble(ext=ext)

    assert result.fields["total"] == {
        "value": "1050.00",
        "confidence": 0.95,
        "source": "ocr_llm",
    }
    assert result.fields["issued_at"]["value"] == "2025-12-15T14:32:10+05:00"
    assert result.fields["seller_bin"]["confidence"] == 0.9
    assert result.fields["receipt_number"]["confidence"] == 0.8


def test_empty_fields_are_not_stored():
    result = assemble(ext=extraction(header={"total": ("1050.00", 0.9)}))

    assert set(result.fields) == {"total"}


@pytest.mark.parametrize(
    ("code", "value"),
    [
        ("seller_bin", "12345"),
        ("total", "много"),
        ("total", "-5"),
        ("payment_method", "gold"),
        ("issued_at", "вчера"),
    ],
)
def test_a_value_the_schema_rejects_is_dropped_and_the_rest_is_kept(code, value):
    ext = extraction(header={code: (value, 0.9), "receipt_number": ("1234567", 0.9)})

    result = assemble(ext=ext)

    assert code not in result.fields
    assert "receipt_number" in result.fields


def test_the_rules_parser_marks_values_with_its_own_source():
    result = assemble(ext=extraction(header={"total": ("1050.00", 0.5)}), mode="rules")

    assert result.fields["total"]["source"] == "ocr_rules"
    assert result.fields["total"]["confidence"] == 0.5


def test_a_type_found_by_the_system_caps_every_field_at_the_type_confidence():
    ext = extraction(header={"total": ("1050.00", 0.99)})

    capped = assemble(ext=ext, detected=Detected("receipt", 0.5, "signs"))
    chosen = assemble(ext=ext, detected=None)

    assert capped.fields["total"]["confidence"] == 0.5
    assert chosen.fields["total"]["confidence"] == 0.99


def test_a_value_missing_from_the_text_is_doubtful():
    ext = extraction(header={"total": ("2222.00", 0.99)})

    assert assemble(ext=ext).fields["total"]["confidence"] == 0.6


def test_a_page_read_by_tesseract_caps_the_confidence():
    ext = extraction(header={"total": ("1050.00", 0.99)})

    result = assemble(ext=ext, engine="tesseract", detected=None)

    assert result.fields["total"]["confidence"] == 0.7


def test_a_number_written_by_hand_is_doubtful():
    ext = extraction("z2", header={"doc_number": ("45", 0.95)})

    result = assemble(
        doc_type="z2",
        ext=ext,
        text="Номер документа ⟦45⟧",
        detected=Detected("z2", 0.95, "rules"),
    )

    assert result.fields["doc_number"]["confidence"] == 0.6


# --- строки ---


def test_lines_get_typed_values_a_default_quantity_and_a_category_by_name():
    ext = extraction(
        lines=[
            {
                "name": ("Молоко", 0.9),
                "price": ("450.00", 0.9),
                "amount": ("900.00", 0.9),
                "category": ("  ПРОДУКТЫ ", 0.7),
                "vat_rate": ("vat12", 0.8),
            }
        ]
    )

    (line,) = assemble(ext=ext).lines

    assert line.columns["name"] == "Молоко"
    assert line.columns["price"] == Decimal("450.00")
    assert line.columns["category_id"] == 1
    assert line.columns["vat_rate"] == "vat12"
    assert line.columns["quantity"] == Decimal("1.000")
    assert line.sources["quantity"] == "computed"
    assert line.sources["name"] == "ocr_llm"
    assert line.confidence["category_id"] == 0.7


def test_a_category_that_is_not_in_the_catalogue_is_dropped():
    ext = extraction(lines=[{"name": ("Хлеб", 0.9), "category": ("Космос", 0.9)}])

    (line,) = assemble(ext=ext).lines

    assert line.columns["category_id"] is None
    assert "category_id" not in line.confidence


def test_a_vat_rate_that_is_not_in_the_catalogue_is_dropped():
    ext = extraction(lines=[{"name": ("Хлеб", 0.9), "vat_rate": ("vat99", 0.9)}])

    (line,) = assemble(ext=ext).lines

    assert line.columns["vat_rate"] is None


def test_a_line_with_nothing_in_it_is_skipped():
    ext = extraction(lines=[{}, {"name": ("Хлеб", 0.9)}])

    assert len(assemble(ext=ext).lines) == 1


def test_z2_lines_use_the_form_codes_and_get_their_number():
    ext = extraction(
        "z2",
        lines=[
            {
                "name": ("Цемент", 0.9),
                "qty_released": ("10", 0.9),
                "amount_with_vat": ("12000.00", 0.9),
            }
        ],
    )

    (line,) = assemble(doc_type="z2", ext=ext, detected=None).lines

    assert line.columns["quantity"] == Decimal("10.000")
    assert line.columns["amount"] == Decimal("12000.00")
    assert line.columns["line_no"] == 1
    assert line.sources["line_no"] == "computed"


def test_a_category_is_never_checked_against_the_text():
    ext = extraction(lines=[{"name": ("Хлеб", 0.9), "category": ("Продукты", 0.9)}])

    (line,) = assemble(ext=ext, text="совсем другой текст", detected=None).lines

    assert line.confidence["category_id"] == 0.9


# --- QR (решение: QR побеждает распознанное) ---


def test_a_matching_qr_confirms_the_field_with_full_confidence():
    ext = extraction(
        header={"total": ("1050.00", 0.8), "fiscal_sign": ("9876543210", 0.8)}
    )

    result = assemble(ext=ext, scan=scan_of(fiscal_qr()))

    assert result.fields["total"] == {
        "value": "1050.00",
        "confidence": 1.0,
        "source": "qr",
    }
    assert result.fields["fiscal_sign"]["source"] == "qr"
    assert result.recognition["qr"]["status"] == "read"
    assert result.recognition["qr"]["replaced"] == {}


def test_a_differing_qr_wins_and_the_recognised_value_is_kept_for_display():
    ext = extraction(header={"total": ("1060.00", 0.9)})

    result = assemble(ext=ext, scan=scan_of(fiscal_qr()))

    assert result.fields["total"] == {
        "value": "1050.00",
        "confidence": 1.0,
        "source": "qr",
    }
    assert result.recognition["qr"]["replaced"] == {"total": "1060.00"}


def test_an_empty_field_is_filled_from_the_qr():
    result = assemble(ext=extraction(), scan=scan_of(fiscal_qr()))

    assert result.fields["total"]["source"] == "qr"
    assert result.fields["rnm"] == {
        "value": "600400123456",
        "confidence": 1.0,
        "source": "qr",
    }
    assert result.fields["issued_at"]["value"] == "2025-12-15T14:32:10+05:00"
    assert result.recognition["qr"]["replaced"] == {}


def test_the_time_in_the_qr_matches_to_the_minute():
    ext = extraction(header={"issued_at": ("2025-12-15T14:32:50", 0.8)})

    result = assemble(ext=ext, scan=scan_of(fiscal_qr()))

    assert result.recognition["qr"]["replaced"] == {}


def test_leading_zeros_and_spaces_do_not_make_a_fiscal_sign_differ():
    ext = extraction(header={"fiscal_sign": ("0009876543210", 0.8)})

    result = assemble(ext=ext, scan=scan_of(fiscal_qr()))

    assert result.recognition["qr"]["replaced"] == {}


def test_a_qr_does_not_touch_a_z2():
    ext = extraction("z2", header={"doc_number": ("45", 0.9)})

    result = assemble(doc_type="z2", ext=ext, scan=scan_of(fiscal_qr()), detected=None)

    assert result.fields["doc_number"]["source"] == "ocr_llm"
    assert "qr" not in result.recognition


def test_two_fiscal_qr_codes_are_not_merged():
    ext = extraction(header={"total": ("1060.00", 0.9)})

    result = assemble(ext=ext, scan=scan_of(fiscal_qr(), fiscal_qr(total=Decimal(20))))

    assert result.fields["total"]["source"] == "ocr_llm"
    assert result.recognition["qr"]["status"] == "multiple"


@pytest.mark.parametrize(
    ("scan", "status"),
    [
        (qr.QrScan(found=False, unreadable=False), "absent"),
        (qr.QrScan(found=True, unreadable=True), "unreadable"),
        (qr.QrScan(found=True, unreadable=False, ignored=1), "absent"),
    ],
    ids=["no code", "unreadable", "only promo"],
)
def test_the_state_of_the_qr_is_recorded(scan, status):
    result = assemble(ext=extraction(header={"total": ("1050.00", 0.9)}), scan=scan)

    assert result.recognition["qr"]["status"] == status
    assert result.fields["total"]["source"] == "ocr_llm"


# --- признаки ---


def test_the_return_flag_comes_from_the_model():
    assert assemble(ext=extraction(is_return=True)).recognition["is_return"] is True
    assert assemble(ext=extraction()).recognition["is_return"] is False


def test_the_return_flag_also_comes_from_the_heading_of_the_text():
    result = assemble(ext=extraction(), text="ВОЗВРАТ ПРОДАЖИ\nИТОГО 100,00")

    assert result.recognition["is_return"] is True


def test_the_rules_parser_flag_is_used_too():
    result = assemble(ext=extraction(is_return=True), mode="rules")

    assert result.recognition["is_return"] is True


def test_two_fiscal_qr_codes_mean_several_documents():
    result = assemble(scan=scan_of(fiscal_qr(), fiscal_qr(fiscal_sign="1111111111")))

    assert result.recognition["multiple_documents"] is True


def test_two_fiscal_signs_in_the_text_mean_several_documents():
    text = "ФП 9876543210\nИТОГО 100,00\n----\nФП 1234567890\nИТОГО 200,00"

    assert assemble(text=text).recognition["multiple_documents"] is True


def test_one_fiscal_sign_repeated_is_one_document():
    text = "ФП 9876543210\nИТОГО 100,00\nФП 9876543210"

    assert assemble(text=text).recognition["multiple_documents"] is False


def test_two_different_totals_on_one_page_mean_several_documents():
    text = "ИТОГО: 100,00\nоплата\nИТОГО: 250,00"

    assert assemble(text=text).recognition["multiple_documents"] is True


def test_a_total_next_to_a_discounted_total_is_still_one_document():
    text = "ИТОГО: 1 050,00\nИТОГО СО СКИДКОЙ: 1 000,00\nНДС 12%: 107,14"

    assert assemble(text=text).recognition["multiple_documents"] is False


def test_the_same_total_twice_is_one_document():
    assert (
        assemble(text="ИТОГО 100,00\nИТОГО 100,00").recognition["multiple_documents"]
        is False
    )


def test_the_registry_columns_come_from_the_assembled_fields():
    ext = extraction(
        header={"total": ("1050.00", 0.9), "seller_name": ("ТОО Магнум", 0.9)}
    )

    result = assemble(ext=ext)

    assert result.registry["total"] == Decimal("1050.00")
    assert result.registry["counterparty_name"] == "ТОО Магнум"
