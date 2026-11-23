"""Извлечение полей: LLM с кэшем, при любом её отказе резервный разбор правилами (PRD §6.7)."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import cache as parse_cache
import fallback_parse
from llm import PROMPT_VERSION, Extraction, LLMError
from recognition import PARSE_MODE_LLM, PARSE_MODE_RULES
from resilience import Deadline

logger = logging.getLogger(__name__)


class _Llm(Protocol):
    model: str

    @property
    def enabled(self) -> bool: ...

    def extract(
        self,
        doc_type: str,
        text: str,
        *,
        categories: Sequence[str] = (),
        vat_rates: Sequence[tuple[str, str]] = (),
        deadline: Deadline | None = None,
    ) -> Extraction: ...


@dataclass(frozen=True)
class Extracted:
    """Режим разбора (`llm` или `rules`) и его результат."""

    mode: str
    extraction: Extraction


def extract(
    doc_type: str,
    text: str,
    *,
    llm: _Llm | None,
    cache: parse_cache.ParseCache | None,
    categories: Sequence[str],
    vat_rates: Sequence[tuple[str, str]],
    deadline: Deadline | None = None,
) -> Extracted:
    """Поля документа типа `doc_type` по тексту. Разбор модели берётся из кэша на 24 часа, а
    если модели нет или она не ответила, правила извлекают ключевые реквизиты."""
    if llm is not None and llm.enabled:
        key = parse_cache.parse_key(
            doc_type=doc_type,
            text=text,
            categories=categories,
            vat_codes=[code for code, _ in vat_rates],
            prompt_version=PROMPT_VERSION,
            model=llm.model,
        )

        cached = cache.get(key) if cache is not None else None
        if cached is not None:
            return Extracted(PARSE_MODE_LLM, cached)

        try:
            extraction = llm.extract(
                doc_type,
                text,
                categories=categories,
                vat_rates=vat_rates,
                deadline=deadline,
            )
        except LLMError as error:
            logger.warning(
                "LLM не разобрала документ, берём резервный разбор: %s",
                error,
                extra={"external_service": "llm", "stage": "extract"},
            )
        else:
            if cache is not None:
                cache.set(key, extraction)
            return Extracted(PARSE_MODE_LLM, extraction)

    return Extracted(PARSE_MODE_RULES, fallback_parse.parse(doc_type, text))
