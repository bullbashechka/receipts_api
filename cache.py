"""Кэш разбора документа в Redis на 24 часа (PRD §6.7).

Ключ `parse:<тип>:<sha256(текст + категории + ставки НДС + версия промпта + модель)>`: ответ
модели зависит от всего этого. Кэш общий для пользователей: одинаковый текст при одинаковых
условиях даёт одинаковый разбор, а в ключе и в значении нет ни пользователя, ни документа.
Недоступный Redis или испорченная запись разбору не мешают: это просто промах кэша.
"""

import hashlib
import json
import logging
from collections.abc import Sequence
from typing import Any

import redis

from llm import Extraction

logger = logging.getLogger(__name__)

TTL_SECONDS = 24 * 60 * 60


def parse_key(
    *,
    doc_type: str,
    text: str,
    categories: Sequence[str],
    vat_codes: Sequence[str],
    prompt_version: str,
    model: str,
) -> str:
    material = json.dumps(
        [text, sorted(categories), sorted(vat_codes), prompt_version, model],
        ensure_ascii=False,
    )
    return f"parse:{doc_type}:{hashlib.sha256(material.encode()).hexdigest()}"


class ParseCache:
    def __init__(self, client: Any) -> None:
        self._client = client

    def get(self, key: str) -> Extraction | None:
        try:
            raw = self._client.get(key)
        except redis.RedisError:
            logger.warning("кэш разбора недоступен", extra={"stage": "parse_cache"})
            return None

        if raw is None:
            return None

        try:
            return Extraction.from_json(json.loads(raw))
        except (ValueError, KeyError, TypeError, IndexError):
            logger.warning(
                "запись кэша разбора испорчена", extra={"stage": "parse_cache"}
            )
            return None

    def set(self, key: str, extraction: Extraction) -> None:
        try:
            self._client.set(key, json.dumps(extraction.to_json()), ex=TTL_SECONDS)
        except redis.RedisError:
            logger.warning("кэш разбора недоступен", extra={"stage": "parse_cache"})
