"""QR-код кассового чека (PRD §6.8): поиск на страницах и разбор ссылки оператора фискальных
данных. Ссылка никогда не открывается."""

import socket
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import cv2
import make_scans as scans
import numpy as np
import pytest
from PIL import Image

import qr

FISCAL = (
    "https://consumer.oofd.kz/?i=9876543210&f=600400123456&s=1050.00&t=20251215T143210"
)
PROMO = "https://pay.kaspi.kz/pay/abc123"

ALMATY = ZoneInfo("Asia/Almaty")


def page_with(*payloads: str) -> Image.Image:
    image = scans.page(scans.RECEIPT_LINES, size=(1000, 1500))
    for index, payload in enumerate(payloads):
        encoder = cv2.QRCodeEncoder.create()
        code = cv2.resize(
            encoder.encode(payload), (220, 220), interpolation=cv2.INTER_NEAREST
        )
        image.paste(
            Image.fromarray(code).convert("RGB"),
            (60 + index * 300, image.height - 260),
        )
    return image


def png(image: Image.Image) -> bytes:
    return scans.as_png(image)


# --- разбор ссылки ---


def test_a_fiscal_operator_link_gives_its_values():
    parsed = qr.parse_fiscal_link(FISCAL)

    assert parsed == qr.FiscalQr(
        fiscal_sign="9876543210",
        rnm="600400123456",
        total=Decimal("1050.00"),
        issued_at=datetime(2025, 12, 15, 14, 32, 10, tzinfo=ALMATY),
    )


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("20251215T143210", datetime(2025, 12, 15, 14, 32, 10, tzinfo=ALMATY)),
        ("20251215T1432", datetime(2025, 12, 15, 14, 32, tzinfo=ALMATY)),
        ("2025-12-15T14:32:10", datetime(2025, 12, 15, 14, 32, 10, tzinfo=ALMATY)),
    ],
    ids=["seconds", "minutes", "iso"],
)
def test_the_time_in_the_link_is_read_in_the_local_zone(stamp, expected):
    parsed = qr.parse_fiscal_link(f"https://consumer.oofd.kz/?i=1&f=2&s=3&t={stamp}")

    assert parsed is not None
    assert parsed.issued_at == expected


def test_a_comma_in_the_amount_is_accepted():
    parsed = qr.parse_fiscal_link(
        "https://consumer.oofd.kz/?i=1&f=2&s=1050,50&t=20251215T1432"
    )

    assert parsed is not None
    assert parsed.total == Decimal("1050.50")


@pytest.mark.parametrize(
    "link",
    [
        pytest.param(PROMO, id="payment promo"),
        pytest.param(
            "https://example.com/?i=1&f=2&s=3&t=20251215T1432", id="unknown host"
        ),
        pytest.param("https://consumer.oofd.kz/about", id="no parameters"),
        pytest.param("https://consumer.oofd.kz/?x=1", id="foreign parameters"),
        pytest.param("not a link at all", id="not a link"),
        pytest.param(
            "https://evil-oofd.kz/?i=1&f=2&s=3&t=20251215T1432", id="lookalike host"
        ),
    ],
)
def test_anything_but_a_fiscal_operator_link_is_ignored(link):
    assert qr.parse_fiscal_link(link) is None


def test_a_bad_value_is_dropped_but_the_rest_is_kept():
    parsed = qr.parse_fiscal_link(
        "https://consumer.oofd.kz/?i=123&f=456&s=abc&t=garbage"
    )

    assert parsed is not None
    assert parsed.fiscal_sign == "123"
    assert parsed.total is None
    assert parsed.issued_at is None


# --- поиск на странице ---


def test_a_readable_fiscal_qr_is_found_on_the_page():
    result = qr.scan([png(page_with(FISCAL))])

    assert result.found and not result.unreadable
    assert [item.fiscal_sign for item in result.fiscal] == ["9876543210"]
    assert result.ignored == 0


def test_a_promo_qr_next_to_the_fiscal_one_is_ignored():
    result = qr.scan([png(page_with(PROMO, FISCAL))])

    assert [item.fiscal_sign for item in result.fiscal] == ["9876543210"]
    assert result.ignored == 1


def test_the_same_code_on_the_processed_and_the_original_page_counts_once():
    image = png(page_with(FISCAL))

    result = qr.scan([image, image])

    assert len(result.fiscal) == 1


def test_a_page_without_a_code_is_just_empty():
    result = qr.scan([png(scans.page(scans.RECEIPT_LINES, size=(1000, 1500)))])

    assert result == qr.QrScan(found=False, unreadable=False, fiscal=[], ignored=0)


def test_a_code_that_is_seen_but_not_decoded_is_reported(monkeypatch):
    class Detector:
        def detectAndDecodeMulti(self, image):
            return True, ("",), np.zeros((1, 4, 2), dtype=np.float32), None

    monkeypatch.setattr(cv2, "QRCodeDetector", lambda: Detector())

    result = qr.scan([png(page_with())])

    assert result.found
    assert result.unreadable
    assert result.fiscal == []


def test_an_opencv_crash_on_a_page_means_no_code_not_a_failed_document(monkeypatch):
    class Detector:
        def detectAndDecodeMulti(self, image):
            raise cv2.error("boom")

    monkeypatch.setattr(cv2, "QRCodeDetector", lambda: Detector())

    result = qr.scan([png(page_with(FISCAL))])

    assert not result.found


def test_the_link_is_never_opened(monkeypatch):
    attempts: list[object] = []

    def forbidden(*args, **kwargs):
        attempts.append(args)
        raise AssertionError("сетевое обращение при разборе QR")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)

    result = qr.scan([png(page_with(FISCAL))])

    assert result.fiscal
    assert attempts == []


# --- запись результата этапа ---


def test_the_result_survives_a_round_trip_through_json():
    result = qr.scan([png(page_with(PROMO, FISCAL))])

    restored = qr.QrScan.from_json(result.to_json())

    assert restored == result
