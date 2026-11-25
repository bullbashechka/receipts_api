"""Автомат защиты (PRD §7.4) и идемпотентность (§7.6) на настоящих процессах."""

import time

import httpx
import pytest
import redis
from make_files import jpeg

import tesseract
from config import REDIS_URL
from failures.stand import Stand, receipt_scan, wait_until

pytestmark = pytest.mark.failures


@pytest.mark.skipif(not tesseract.is_available(), reason="Tesseract не установлен")
@pytest.mark.scenario(
    "luna6 отказывает пять раз подряд",
    "Автомат защиты открывается: следующий документ читается без обращений к luna6, "
    "через 30 секунд пробный запрос возвращает её в работу",
    prd="7.4",
)
def test_five_failures_open_the_breaker_and_a_probe_closes_it(stand: Stand):
    stand.start_api()
    stand.start_worker()

    def engine_of(number: int) -> str:
        document = stand.wait_status(stand.upload(receipt_scan(number)))
        return document["ocr_engine"]

    stand.luna6.fail_next(5)
    assert [engine_of(number) for number in (1, 2, 3)] == ["tesseract"] * 3
    # Три попытки по первому документу, две по второму, третий luna6 не тронул.
    assert len(stand.luna6.requests) == 5

    state = redis.Redis.from_url(REDIS_URL)
    # Вместо ожидания 30 секунд.
    state.hset("cb:luna6", "opened_until", time.time() - 1)

    assert engine_of(4) == "luna6"
    assert len(stand.luna6.requests) == 6
    assert not state.exists("cb:luna6")


@pytest.mark.scenario(
    "Ответ на загрузку потерялся по дороге",
    "Повторная отправка того же файла возвращает тот же документ, второй не создаётся",
    prd="7.6",
)
def test_a_lost_upload_answer_gives_no_second_document(stand: Stand, sql):
    stand.start_api()
    content = jpeg(120, 80)
    stand.api_net.drop_responses = True
    with pytest.raises(httpx.TransportError):
        stand.upload(content, name="lost.jpg")
    wait_until(
        lambda: sql("SELECT count(*) FROM documents") == [(1,)], "документ создан"
    )

    stand.api_net.drop_responses = False
    response = stand.api.post(
        "/documents/upload", files=[("files", ("lost.jpg", content, "image/jpeg"))]
    )

    ((document_id,),) = sql("SELECT id FROM documents")
    (item,) = response.json()
    assert (item["result"], item["document_id"]) == ("duplicate", document_id)
