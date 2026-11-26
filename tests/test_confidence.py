"""Уверенность поля (PRD §6.9): минимум из оценки модели, штрафа за резервный OCR, штрафа за
значение, которого нет в тексте, и штрафа за рукописный фрагмент."""

import pytest

import confidence as cf
from confidence import Page


def pages(*texts: str, engine: str = "luna6") -> list[Page]:
    return [Page(text=text, engine=engine) for text in texts]


def score(
    value: str, kind: str | None, page_list: list[Page], model: float = 0.95
) -> float:
    return cf.field_confidence(value=value, kind=kind, model=model, pages=page_list)


# --- поиск значения в тексте ---


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("1050.00", "ИТОГО: 1 050,00"),
        ("1050.00", "ИТОГО 1050.00"),
        ("1050.00", "ИТОГО 1 050,00 ₸"),
        ("1050.00", "ИТОГО 1050"),
        ("1050.50", "ИТОГО 1 050,50"),
        ("12.50", "НДС 12,5"),
    ],
    ids=["spaces", "dot", "nbsp", "whole", "kopecks", "short fraction"],
)
def test_an_amount_is_found_however_it_is_written(value, text):
    assert score(value, "money", pages(text)) == 0.95


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("1050.00", "ИТОГО 1060,00"),
        ("1050.00", "ИТОГО 10500,00"),
        ("1050.00", "ИТОГО 1050,50"),
        ("1050.00", "ИТОГО 21050,00"),
        ("1050.00", "ничего"),
    ],
    ids=["other amount", "longer number", "other kopecks", "prefixed", "no amount"],
)
def test_an_amount_that_is_not_in_the_text_is_doubtful(value, text):
    assert score(value, "money", pages(text)) == 0.6


# luna6 пишет таблицу по ячейке на строку: перенос строки разделяет числа, а не разряды.
TABLE_BY_CELLS = (
    "шт\n3\n3\n468 000,00\n1 404 000,00\n150 428,57\nИтого\n6\n1 741 500,00"
)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("money", "468000.00"),
        ("money", "1404000.00"),
        ("money", "150428.57"),
        ("money", "1741500.00"),
        ("quantity", "6"),
        ("quantity", "3"),
    ],
    ids=["price", "amount", "vat", "total", "total quantity", "quantity"],
)
def test_numbers_on_separate_lines_are_not_glued_together(kind, value):
    assert score(value, kind, pages(TABLE_BY_CELLS)) == 0.95


def test_spans_of_amounts_on_separate_lines_cover_each_cell():
    assert fragments("money", "1404000.00", TABLE_BY_CELLS) == ["1 404 000,00"]


# Так luna6 пишет таблицу по luna6.INSTRUCTION: строка таблицы на строке, ячейки через « | ».
TABLE_WITH_BARS = (
    "1 | Бумага офисная А4 | КТ-101 | пачка | 25 | 25 | 2 390,00 | 59 750,00 | Без НДС\n"
    " | Итого |  |  |  | 87 |  | 79 550,00 | Без НДС"
)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("quantity", "25"),
        ("quantity", "87"),
        ("money", "2390.00"),
        ("money", "59750.00"),
        ("money", "79550.00"),
    ],
    ids=["quantity", "total quantity", "price", "amount", "total"],
)
def test_numbers_in_cells_separated_by_a_bar_are_not_glued_together(kind, value):
    assert score(value, kind, pages(TABLE_WITH_BARS)) == 0.95


def test_spans_of_amounts_in_cells_separated_by_a_bar_cover_each_cell():
    assert fragments("money", "79550.00", TABLE_WITH_BARS) == ["79 550,00"]


@pytest.mark.parametrize(
    "text",
    [
        "Дата 15.12.2025 14:32",
        "15.12.25 14:32:10",
        "15-12-2025, 14:32",
        "2025-12-15 14:32",
    ],
)
def test_a_moment_needs_its_date_and_its_time_in_the_text(text):
    assert score("2025-12-15T14:32:10", "datetime", pages(text)) == 0.95


def test_a_moment_with_a_time_that_is_not_in_the_text_is_doubtful():
    assert score("2025-12-15T14:32:10", "datetime", pages("15.12.2025 09:00")) == 0.6


@pytest.mark.parametrize(
    "text", ["Дата 15.12.2025", "15.12.25", "15-12-2025", "2025-12-15", "15/12/2025"]
)
def test_a_date_is_found_in_the_usual_formats(text):
    assert score("2025-12-15", "date", pages(text)) == 0.95


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("2025-12-12", "По доверенности № 75 от «12» декабря 20 25 года выданной"),
        ("2026-11-03", "от «03» ноября 2026 года"),
        ("2026-11-03", "3 Ноября 2026"),
        ("2026-11-19", "от «19» ноября 26 года"),
    ],
    ids=["form-with-split-year", "quoted-day", "plain", "short-year"],
)
def test_a_date_with_the_month_in_words_is_found(value, text):
    assert score(value, "date", pages(text)) == 0.95


@pytest.mark.parametrize(
    "text",
    [
        "от «13» декабря 20 25 года",
        "от «12» ноября 20 25 года",
        "от «12» декабря 20 24",
    ],
    ids=["other-day", "other-month", "other-year"],
)
def test_a_date_in_words_with_other_values_is_doubtful(text):
    assert score("2025-12-12", "date", pages(text)) == 0.6


def test_a_date_that_is_not_in_the_text_is_doubtful():
    assert score("2025-12-15", "date", pages("16.12.2025")) == 0.6


def test_a_bin_is_found_even_when_the_digits_are_spaced():
    assert score("000740001307", "bin", pages("БИН 000740 001307")) == 0.95
    assert score("000740001307", "bin", pages("БИН 000740001308")) == 0.6


def test_a_number_is_compared_without_case_and_spaces():
    assert score("AB-77/1", "number", pages("Чек № ab-77/1")) == 0.95
    assert score("1234567", "number", pages("Чек № 7654321")) == 0.6


def test_a_quantity_is_found_like_an_amount():
    assert score("2.000", "quantity", pages("2 x 450,00")) == 0.95
    assert score("0.347", "quantity", pages("0,347 кг")) == 0.95
    assert score("3.000", "quantity", pages("2 x 450,00")) == 0.6


def test_a_name_or_a_category_is_not_looked_up_in_the_text():
    assert score("Молоко", None, pages("совсем другой текст")) == 0.95


# --- сочетание правил ---


def test_the_model_estimate_is_a_ceiling():
    assert score("1050.00", "money", pages("1050,00"), model=0.7) == 0.7


def test_a_tesseract_page_caps_the_confidence_at_seventy_percent():
    assert score("1050.00", "money", pages("1050,00", engine="tesseract")) == 0.7


def test_a_value_missing_from_a_tesseract_page_gets_the_lower_cap():
    assert score("1050.00", "money", pages("нет", engine="tesseract")) == 0.6


def test_in_a_mixed_document_the_engine_that_has_the_value_counts():
    on_luna = [Page("ИТОГО 1050,00", "luna6"), Page("шум", "tesseract")]
    on_tesseract = [Page("шум", "luna6"), Page("ИТОГО 1050,00", "tesseract")]

    assert score("1050.00", "money", on_luna) == 0.95
    assert score("1050.00", "money", on_tesseract) == 0.7


def test_a_name_on_a_tesseract_document_is_capped_too():
    assert score("Молоко", None, pages("Молоко", engine="tesseract")) == 0.7


def test_the_lowest_of_the_rules_wins():
    assert score("1050.00", "money", pages("нет", engine="tesseract"), model=0.5) == 0.5


# --- рукописный текст ---


def test_a_value_found_only_inside_handwriting_marks_is_capped_at_sixty_percent():
    assert score("45", "number", pages("Номер документа ⟦45⟧")) == 0.6


def test_a_value_that_is_also_printed_is_not_penalised():
    assert score("45", "number", pages("Номер 45 копия ⟦45⟧")) == 0.95


def test_marks_do_not_hide_the_value_from_the_search():
    assert score("12000.00", "money", pages("Итого ⟦12 000,00⟧")) == 0.6
    assert score("12000.00", "money", pages("Итого 12 000,00")) == 0.95


def test_handwriting_on_one_page_and_print_on_another_is_print():
    assert score("45", "number", pages("№ ⟦45⟧", "№ 45")) == 0.95


# --- какое поле какого вида ---


@pytest.mark.parametrize(
    ("doc_type", "code", "kind"),
    [
        ("receipt", "total", "money"),
        ("receipt", "issued_at", "datetime"),
        ("receipt", "seller_bin", "bin"),
        ("receipt", "fiscal_sign", "number"),
        ("receipt", "seller_name", None),
        ("z2", "doc_date", "date"),
        ("z2", "total_qty_released", "quantity"),
        ("z2", "total_amount_with_vat", "money"),
        ("z2", "doc_number", "number"),
        ("z2", "released_by_name", None),
    ],
)
def test_header_fields_have_a_kind(doc_type, code, kind):
    assert cf.header_kind(doc_type, code) == kind


@pytest.mark.parametrize(
    ("doc_type", "code", "kind"),
    [
        ("receipt", "quantity", "quantity"),
        ("receipt", "amount", "money"),
        ("receipt", "name", None),
        ("receipt", "category_id", None),
        ("z2", "qty_released", "quantity"),
        ("z2", "amount_with_vat", "money"),
        ("z2", "line_no", None),
        ("z2", "nomenclature_number", "number"),
    ],
)
def test_line_fields_have_a_kind(doc_type, code, kind):
    assert cf.line_kind(doc_type, code) == kind


# --- где значение лежит в тексте (подсветка во вкладке «Текст OCR») ---


def fragments(kind, value, text):
    return [text[start:end] for start, end in cf.find_spans(kind, value, text)]


def test_spans_of_an_amount_point_into_the_original_text_across_digit_gaps():
    text = "ИТОГО 1 050,00 тг\nНДС 144,83"

    assert fragments("money", "1050.00", text) == ["1 050,00"]


def test_spans_of_a_moment_cover_its_date_and_its_time():
    text = "Дата 14.11.2026 18:32:15"

    found = fragments("datetime", "2026-11-14T18:32:00+05:00", text)

    assert sorted(found) == ["14.11.2026", "18:32"]


def test_spans_of_a_name_ignore_spacing_and_case():
    text = "ТОО  «ӘЛЕМ\n  МАРКЕТ»\nБИН 180940012345"

    assert fragments("text", "ТОО «Әлем Маркет»", text) == ["ТОО  «ӘЛЕМ\n  МАРКЕТ»"]


def test_spans_are_empty_for_a_value_that_is_not_in_the_text():
    assert cf.find_spans("money", "999.00", "ИТОГО 100,00") == []


def test_spans_are_counted_in_the_text_without_handwriting_marks():
    # Вкладка «Текст OCR» показывает текст без меток ⟦⟧, позиции даются в нём.
    text = "Номер ⟦45⟧"
    plain = text.replace("⟦", "").replace("⟧", "")

    ((start, end),) = cf.find_spans("number", "45", text)

    assert plain[start:end] == "45"
