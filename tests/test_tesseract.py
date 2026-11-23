"""Обёртка над консольным Tesseract. Тесты с настоящим Tesseract пропускаются, если его нет."""

import make_scans as scans
import pytest

import tesseract

needs_tesseract = pytest.mark.skipif(
    not tesseract.is_available(), reason="Tesseract не установлен"
)


@pytest.fixture(scope="module")
def receipt():
    return scans.page(scans.RECEIPT_LINES + scans.KAZAKH_LINES, size=(1000, 1500))


@needs_tesseract
def test_recognizes_russian_text_and_amounts(receipt):
    text = tesseract.recognize(scans.as_png(receipt))

    assert "ИТОГО" in text
    assert "1 050,00" in text
    assert "000740001307" in text


@needs_tesseract
def test_recognizes_kazakh_text(receipt):
    text = tesseract.recognize(scans.as_png(receipt), langs="kaz")

    assert "теңге" in text


@needs_tesseract
@pytest.mark.parametrize(
    ("turn", "expected"),
    [(0, 0), (90, 90), (180, 180), (270, 270)],
    ids=["upright", "ccw90", "upside-down", "ccw270"],
)
def test_orientation_tells_how_far_to_turn_the_page_back(receipt, turn, expected):
    page = scans.rotate(receipt, turn) if turn else receipt

    orientation = tesseract.detect_orientation(scans.as_png(page))

    assert orientation is not None
    assert orientation.confidence >= 2.0
    assert orientation.rotate == expected


@needs_tesseract
def test_orientation_of_a_blank_page_is_unknown():
    blank = scans.page([""], size=(600, 600))

    assert tesseract.detect_orientation(scans.as_png(blank)) is None


@needs_tesseract
def test_text_of_a_blank_page_is_empty():
    blank = scans.page([""], size=(600, 600))

    assert tesseract.recognize(scans.as_png(blank)).strip() == ""


def test_missing_program_is_reported_as_unavailable(monkeypatch):
    monkeypatch.setattr("config.TESSERACT_CMD", "no-such-tesseract-binary")
    monkeypatch.setattr(tesseract, "_WINDOWS_PLACES", ())
    monkeypatch.setattr("shutil.which", lambda name: None)

    assert not tesseract.is_available()
    with pytest.raises(tesseract.TesseractUnavailableError):
        tesseract.recognize(b"not an image")


@needs_tesseract
def test_an_unreadable_image_is_a_tesseract_error():
    with pytest.raises(tesseract.TesseractError):
        tesseract.recognize(b"this is not an image")
