"""Извлечение полей: LLM с кэшем и резервный разбор (PRD §6.7)."""

import extraction as ex
import llm
from cache import ParseCache
from deps import job_queue
from llm import Extraction, LLMError

TEXT = "ИТОГО: 1 050,00\nДата 15.12.2025\nБИН 000740001307"
VAT = [("vat16", "16%")]


def answer(total: str = "1050.00") -> Extraction:
    header: dict[str, llm.Raw] = {
        code: (None, 0.0) for code in llm.header_codes("receipt")
    }
    header["total"] = (total, 0.9)
    return Extraction(header=header, lines=[])


class FakeLLM:
    model = "gpt-test"
    enabled = True

    def __init__(self, result: Extraction | Exception) -> None:
        self.result = result
        self.calls = 0

    def extract(self, doc_type, text, *, categories=(), vat_rates=(), deadline=None):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def run(fake, cache=None, text=TEXT) -> ex.Extracted:
    return ex.extract(
        "receipt",
        text,
        llm=fake,
        cache=cache,
        categories=["Продукты"],
        vat_rates=VAT,
    )


def test_the_llm_answer_is_used_in_llm_mode():
    result = run(FakeLLM(answer("999.00")))

    assert result.mode == "llm"
    assert result.extraction.header["total"] == ("999.00", 0.9)


def test_the_second_identical_document_is_served_from_the_cache():
    fake = FakeLLM(answer())
    cache = ParseCache(job_queue.client)

    first = run(fake, cache)
    second = run(fake, cache)

    assert fake.calls == 1
    assert second == first


def test_a_different_text_is_not_a_cache_hit():
    fake = FakeLLM(answer())
    cache = ParseCache(job_queue.client)

    run(fake, cache)
    run(fake, cache, text=TEXT + "\nещё строка")

    assert fake.calls == 2


def test_when_the_llm_fails_the_rules_parse_the_key_fields():
    result = run(FakeLLM(LLMError("down")))

    assert result.mode == "rules"
    assert result.extraction.header["total"] == ("1050.00", 0.5)
    assert result.extraction.lines == []


def test_a_failed_answer_is_not_cached():
    cache = ParseCache(job_queue.client)
    run(FakeLLM(LLMError("down")), cache)
    fake = FakeLLM(answer())

    result = run(fake, cache)

    assert result.mode == "llm"
    assert fake.calls == 1


def test_without_an_llm_the_rules_work():
    assert run(None).mode == "rules"


def test_a_disabled_llm_is_not_called():
    fake = FakeLLM(answer())
    fake.enabled = False

    assert run(fake).mode == "rules"
    assert fake.calls == 0


def test_a_broken_cache_does_not_stop_the_parse():
    import redis

    class Broken:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise redis.ConnectionError("down")

            return fail

    fake = FakeLLM(answer())

    assert run(fake, ParseCache(Broken())).mode == "llm"
    assert fake.calls == 1
