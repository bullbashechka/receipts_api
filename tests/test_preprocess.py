"""Предобработка страницы (PRD §6.4): поворот, обрезка, выравнивание, контраст, предупреждения
о качестве. Изображения рисуются в tests/make_scans.py."""

import io
import logging

import make_scans as scans
import numpy as np
import pytest
from PIL import Image

import preprocess
import tesseract

needs_tesseract = pytest.mark.skipif(
    not tesseract.is_available(), reason="Tesseract не установлен"
)

LOW_RESOLUTION = "Низкое разрешение, точность распознавания снижена"
BLURRY = "Фото нечёткое, по возможности переснимите"


@pytest.fixture(scope="module")
def receipt() -> Image.Image:
    return scans.page(scans.RECEIPT_LINES + scans.KAZAKH_LINES, size=(1000, 1500))


def run(image: Image.Image) -> tuple[Image.Image, list[str]]:
    result = preprocess.preprocess_page(scans.as_png(image))
    return Image.open(io.BytesIO(result.png)), result.warnings


@needs_tesseract
@pytest.mark.parametrize("turn", [90, 180, 270], ids=["90", "180", "270"])
def test_a_page_turned_on_its_side_stands_upright(receipt, turn):
    result, _ = run(scans.rotate(receipt, turn))

    orientation = tesseract.detect_orientation(scans.as_png(result))
    assert orientation is not None
    assert orientation.rotate == 0
    assert "1 050,00" in tesseract.recognize(scans.as_png(result))


@pytest.mark.parametrize("tilt", [7, -7, 3], ids=["ccw7", "cw7", "ccw3"])
def test_a_tilt_is_straightened_to_within_one_degree(receipt, tilt):
    tilted = scans.rotate(receipt, tilt)

    result, _ = run(tilted)

    assert abs(scans.skew_angle(tilted)) > 2
    assert abs(scans.skew_angle(result)) <= 1.0


def test_a_tiny_tilt_is_left_alone(receipt):
    nearly_straight = scans.rotate(receipt, 0.3)

    result, _ = run(nearly_straight)

    assert result.size == nearly_straight.size


def test_a_sheet_on_a_dark_table_is_cropped_to_the_sheet(receipt):
    photo = scans.on_dark_table(receipt, margin=200)

    result, _ = run(photo)

    gray = np.array(result.convert("L"))
    dark_share = float((gray < 90).mean())
    # На исходном снимке стол занимал около 40% кадра, после обрезки его почти нет.
    assert dark_share < 0.2
    assert abs(result.width - receipt.width) < 0.1 * receipt.width
    assert abs(result.height - receipt.height) < 0.1 * receipt.height


def test_a_tilted_sheet_on_a_dark_table_is_cropped_and_straight(receipt):
    photo = scans.on_dark_table(receipt, margin=200, angle=8)

    result, _ = run(photo)

    assert result.width < photo.width * 0.8
    assert abs(scans.skew_angle(result)) <= 1.0


def test_a_page_without_a_background_is_not_cropped(receipt):
    result, _ = run(receipt)

    assert result.size == receipt.size


def test_the_long_side_is_limited_to_three_thousand(receipt):
    big = receipt.resize((3600, 5400))

    result, _ = run(big)

    assert max(result.size) <= 3000


@pytest.mark.parametrize(
    "page",
    [
        pytest.param(Image.new("RGB", (1000, 1000), (255, 255, 255)), id="blank"),
        pytest.param(Image.new("RGB", (64, 48), (200, 30, 30)), id="tiny"),
    ],
)
def test_a_blank_or_tiny_page_does_not_wake_tesseract_for_its_orientation(
    page, monkeypatch
):
    def forbidden(png):
        raise AssertionError("ориентацию пустой страницы определять незачем")

    monkeypatch.setattr(tesseract, "detect_orientation", forbidden)

    result, _ = run(page)

    assert result.size == page.size


def test_the_result_is_grayscale_with_more_contrast_than_the_source():
    pale = Image.new("RGB", (1000, 1000), (170, 170, 170))
    pale.paste(
        scans.page(["ИТОГО: 1 050,00"] * 8, size=(900, 600), font_size=40), (50, 50)
    )

    result, _ = run(pale)

    assert result.mode == "L"
    gray = np.array(result)
    assert gray.max() - gray.min() > 200


def test_a_failing_stage_is_skipped_and_the_rest_goes_on(receipt, monkeypatch, caplog):
    def broken(image):
        raise RuntimeError("stage crashed")

    monkeypatch.setattr(preprocess, "_crop_to_document", broken)
    photo = scans.on_dark_table(receipt, margin=100)

    with caplog.at_level(logging.WARNING, logger="preprocess"):
        result, _ = run(photo)

    assert result.size == photo.size
    assert any(
        "preprocess.crop" in str(r.__dict__.get("stage")) for r in caplog.records
    )


@pytest.mark.parametrize("width", [600, 950], ids=["600", "950"])
def test_a_small_page_gets_a_low_resolution_warning(width):
    small = scans.page(
        scans.RECEIPT_LINES, size=(width, int(width * 1.4)), font_size=22
    )

    _, warnings = run(small)

    assert LOW_RESOLUTION in warnings


def test_a_page_of_good_size_has_no_warnings(receipt):
    _, warnings = run(receipt)

    assert warnings == []


def test_resolution_is_measured_after_the_crop(receipt):
    # Кадр велик (1300 px), но сам лист мал: разрешение считается после обрезки.
    small_sheet = scans.page(scans.RECEIPT_LINES, size=(700, 900), font_size=26)
    photo = scans.on_dark_table(small_sheet, margin=300)

    _, warnings = run(photo)

    assert LOW_RESOLUTION in warnings


def test_a_blurred_photo_gets_a_blurry_warning(receipt):
    _, warnings = run(scans.blurred(receipt, 6))

    assert BLURRY in warnings


def test_a_dark_photo_gets_a_blurry_warning(receipt):
    _, warnings = run(scans.darkened(receipt, 0.25))

    assert BLURRY in warnings


def test_binarized_page_is_black_and_white(receipt):
    result = preprocess.preprocess_page(scans.as_png(receipt))

    binary = preprocess.binarize(result.png)

    values = np.unique(np.array(Image.open(io.BytesIO(binary))))
    assert set(values.tolist()) <= {0, 255}


def test_a_file_that_is_not_an_image_is_an_error():
    with pytest.raises(ValueError):
        preprocess.preprocess_page(b"not an image")
