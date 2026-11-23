"""QR-код кассового чека (PRD §6.8).

QR-код оператора фискальных данных (ОФД) содержит ссылку с параметрами, которые записала
касса: фискальный признак, РНМ, сумма и время. Это не результат распознавания, поэтому такие
значения служат независимым источником для сверки.

Ссылка только разбирается, но не открывается: ни запросов к ОФД, ни к любому адресу из QR
(PRD §8). QR-коды, ссылки которых ведут не на оператора фискальных данных (оплата Kaspi,
программы лояльности), игнорируются: иначе верное значение «исправилось» бы на чужое.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlsplit

import cv2
import numpy as np

from config import APP_TZ

logger = logging.getLogger(__name__)

# Домены операторов фискальных данных Казахстана; поддомены тоже подходят. Список составлен по
# публичным данным и подлежит сверке по QR-кодам реальных чеков тестового набора (PRD §10.1):
# чек с неизвестным оператором просто не участвует в сверке (проверка QR_MATCH «пропущена»).
FISCAL_OPERATOR_DOMAINS = ("oofd.kz", "ofd1.kz", "kofd.kz", "ofd.kz")

# Параметры ссылки: i фискальный признак, f РНМ, s сумма, t дата и время.
PARAM_FISCAL_SIGN = "i"
PARAM_RNM = "f"
PARAM_TOTAL = "s"
PARAM_TIME = "t"

# Формат времени выбирается по виду строки: «%H%M%S» разобрал бы «1432» как 14:03:02.
_TIME_FORMATS = (
    (re.compile(r"\d{8}T\d{6}"), "%Y%m%dT%H%M%S"),
    (re.compile(r"\d{8}T\d{4}"), "%Y%m%dT%H%M"),
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"), "%Y-%m-%dT%H:%M:%S"),
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"), "%Y-%m-%dT%H:%M"),
)


@dataclass(frozen=True)
class FiscalQr:
    """Значения из QR-кода ОФД; чего нет в ссылке или не разобралось, то None."""

    fiscal_sign: str | None
    rnm: str | None
    total: Decimal | None
    issued_at: datetime | None

    def to_json(self) -> dict[str, Any]:
        return {
            "fiscal_sign": self.fiscal_sign,
            "rnm": self.rnm,
            "total": None if self.total is None else str(self.total),
            "issued_at": None if self.issued_at is None else self.issued_at.isoformat(),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "FiscalQr":
        return cls(
            fiscal_sign=data["fiscal_sign"],
            rnm=data["rnm"],
            total=None if data["total"] is None else Decimal(data["total"]),
            issued_at=(
                None
                if data["issued_at"] is None
                else datetime.fromisoformat(data["issued_at"])
            ),
        )


@dataclass(frozen=True)
class QrScan:
    """Что нашлось на страницах документа."""

    found: bool
    unreadable: bool
    fiscal: list[FiscalQr] = field(default_factory=list)
    # Сколько прочитанных QR-кодов не от оператора фискальных данных (они игнорируются).
    ignored: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "unreadable": self.unreadable,
            "fiscal": [item.to_json() for item in self.fiscal],
            "ignored": self.ignored,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "QrScan":
        return cls(
            found=data["found"],
            unreadable=data["unreadable"],
            fiscal=[FiscalQr.from_json(item) for item in data["fiscal"]],
            ignored=data["ignored"],
        )


def _is_operator_host(host: str) -> bool:
    return any(
        host == domain or host.endswith("." + domain)
        for domain in FISCAL_OPERATOR_DOMAINS
    )


def _moment(value: str) -> datetime | None:
    value = value.strip()
    for shape, pattern in _TIME_FORMATS:
        if shape.fullmatch(value):
            try:
                return datetime.strptime(value, pattern).replace(tzinfo=APP_TZ)
            except ValueError:
                return None
    return None


def _amount(value: str) -> Decimal | None:
    try:
        amount = Decimal(value.replace(",", ".").replace(" ", ""))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def parse_fiscal_link(payload: str) -> FiscalQr | None:
    """Значения из ссылки оператора фискальных данных. None, если это не она: чужой адрес или
    нет ни одного из ожидаемых параметров."""
    try:
        parts = urlsplit(payload.strip())
    except ValueError:
        return None

    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if not _is_operator_host(parts.hostname.lower()):
        return None

    params = {key: values[0] for key, values in parse_qs(parts.query).items() if values}
    if not any(
        name in params
        for name in (PARAM_FISCAL_SIGN, PARAM_RNM, PARAM_TOTAL, PARAM_TIME)
    ):
        return None

    return FiscalQr(
        fiscal_sign=params.get(PARAM_FISCAL_SIGN) or None,
        rnm=params.get(PARAM_RNM) or None,
        total=_amount(params[PARAM_TOTAL]) if PARAM_TOTAL in params else None,
        issued_at=_moment(params[PARAM_TIME]) if PARAM_TIME in params else None,
    )


def _decode(png: bytes) -> tuple[list[str], bool]:
    """Прочитанные строки QR-кодов на изображении и признак «код виден, но не прочитан»."""
    image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return [], False

    try:
        _, decoded, points, _ = cv2.QRCodeDetector().detectAndDecodeMulti(image)
    except cv2.error:
        logger.warning("поиск QR-кода не удался", extra={"stage": "qr"}, exc_info=True)
        return [], False

    if points is None or len(points) == 0:
        return [], False

    texts = [text for text in decoded if text]
    return texts, len(texts) < len(points)


def scan(pages: list[bytes]) -> QrScan:
    """Ищет QR-коды на изображениях страниц (обработанных и исходных) и разбирает ссылки ОФД."""
    payloads: list[str] = []
    seen_any = False
    unreadable = False

    for png in pages:
        texts, partly_unreadable = _decode(png)
        seen_any = seen_any or bool(texts) or partly_unreadable
        unreadable = unreadable or partly_unreadable
        for text in texts:
            if text not in payloads:
                payloads.append(text)

    fiscal: list[FiscalQr] = []
    ignored = 0
    for payload in payloads:
        parsed = parse_fiscal_link(payload)
        if parsed is None:
            ignored += 1
        elif parsed not in fiscal:
            fiscal.append(parsed)

    # «Не прочитан» только если ни один код так и не прочитался: тогда пользователю нужно
    # сообщение, что QR на фото есть, а сверка невозможна.
    return QrScan(
        found=seen_any,
        unreadable=unreadable and not payloads,
        fiscal=fiscal,
        ignored=ignored,
    )
