"""Кэш разбора в Redis на 24 часа (PRD §6.7). Недоступный Redis разбору не мешает."""

from typing import Any

import pytest
import redis

import cache
from deps import job_queue
from llm import Extraction

EXTRACTION = Extraction(
    header={"total": ("1050.00", 0.9), "rnm": (None, 0.0)},
    lines=[{"name": ("Молоко", 0.8)}],
    is_return=False,
)


def key(**changes) -> str:
    arguments: dict[str, Any] = {
        "doc_type": "receipt",
        "text": "ИТОГО 1050,00",
        "categories": ["Продукты", "Транспорт"],
        "vat_codes": ["vat16", "novat"],
        "prompt_version": "1",
        "model": "gpt-4o-mini",
    }
    arguments.update(changes)
    return cache.parse_key(**arguments)


def test_the_key_names_the_type_and_is_stable():
    assert key().startswith("parse:receipt:")
    assert key() == key()


@pytest.mark.parametrize(
    "change",
    [
        {"doc_type": "z2"},
        {"text": "ИТОГО 1050,01"},
        {"categories": ["Продукты"]},
        {"vat_codes": ["vat12"]},
        {"prompt_version": "2"},
        {"model": "gpt-other"},
    ],
    ids=["type", "text", "categories", "vat rates", "prompt version", "model"],
)
def test_anything_that_changes_the_answer_changes_the_key(change):
    assert key(**change) != key()


def test_the_order_of_categories_does_not_matter():
    assert key(categories=["Транспорт", "Продукты"]) == key()


def test_an_extraction_is_stored_for_a_day_and_read_back():
    store = cache.ParseCache(job_queue.client)

    store.set(key(), EXTRACTION)

    assert store.get(key()) == EXTRACTION
    assert 86000 < job_queue.client.ttl(key()) <= 86400


def test_a_missing_key_is_a_miss():
    assert cache.ParseCache(job_queue.client).get(key()) is None


def test_a_damaged_entry_is_a_miss_not_an_error():
    job_queue.client.set(key(), "{not json")

    assert cache.ParseCache(job_queue.client).get(key()) is None


class BrokenRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("down")

        return fail


def test_unavailable_redis_does_not_break_the_parse():
    store = cache.ParseCache(BrokenRedis())

    store.set(key(), EXTRACTION)

    assert store.get(key()) is None
