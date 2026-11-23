"""Определение типа документа (PRD §6.6).

Порядок: правила по признакам в тексте, иначе LLM коротким запросом, иначе тип с большим числом
признаков. От типа зависит, какие поля извлекаются и какие проверки выполняются.
"""

import logging
import re
from dataclasses import dataclass
from typing import Protocol

from llm import Classification, LLMError
from resilience import Deadline

logger = logging.getLogger(__name__)

RULES_CONFIDENCE = 0.95
SIGNS_CONFIDENCE = 0.5

# Признаки после нормализации (регистр, пробелы, «ё» → «е»). Короткие признаки ищутся как
# целые слова, чтобы «фп» не нашлось в середине слова.
_Z2_SIGNS = (
    r"(?<!\w)з-2(?!\w)",
    r"накладная на отпуск запасов на сторону",
    r"подлежит отпуску",
    r"отпуск разрешил",
    r"запасы получил",
)
_RECEIPT_SIGNS = (
    r"(?<!\w)рнм(?!\w)",
    r"(?<!\w)знм(?!\w)",
    r"(?<!\w)фп(?!\w)|фискальный признак",
    r"(?<!\w)ккм(?!\w)",
)


@dataclass(frozen=True)
class Detected:
    """Тип документа, уверенность и чем он определён: `rules`, `llm`, `signs` или `none`."""

    type: str
    confidence: float
    method: str


class _Llm(Protocol):
    @property
    def enabled(self) -> bool: ...

    def classify(
        self, text: str, deadline: Deadline | None = None
    ) -> Classification: ...


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower().replace("ё", "е")).strip()


def _count(patterns: tuple[str, ...], normalized: str) -> int:
    return sum(1 for pattern in patterns if re.search(pattern, normalized))


def classify(
    text: str,
    *,
    fiscal_qr: bool,
    llm: _Llm | None,
    deadline: Deadline | None = None,
) -> Detected:
    """Тип по тексту страниц. `fiscal_qr`: на страницах найден QR-код оператора фискальных
    данных, это признак чека."""
    normalized = normalize(text)
    z2 = _count(_Z2_SIGNS, normalized)
    receipt = _count(_RECEIPT_SIGNS, normalized) + (1 if fiscal_qr else 0)

    if z2 >= 2 and receipt == 0:
        return Detected("z2", RULES_CONFIDENCE, "rules")
    if receipt >= 2 and z2 == 0:
        return Detected("receipt", RULES_CONFIDENCE, "rules")

    if llm is not None and llm.enabled:
        try:
            answer = llm.classify(text, deadline)
        except LLMError as error:
            logger.warning(
                "LLM не определила тип, считаем признаки: %s",
                error,
                extra={"external_service": "llm", "stage": "classify"},
            )
        else:
            return Detected(answer.type, answer.confidence, "llm")

    if z2 > receipt:
        return Detected("z2", SIGNS_CONFIDENCE, "signs")
    if receipt > z2:
        return Detected("receipt", SIGNS_CONFIDENCE, "signs")
    return Detected("unknown", 0.0, "none")
