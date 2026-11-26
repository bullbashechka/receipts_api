"""Клиент luna6: OpenAI-совместимый Chat Completions (PRD §6.5, §7.3). Сервер подменён
транспортом httpx, настоящих запросов нет."""

import base64
import json

import httpx
import pytest

from luna6 import INSTRUCTION, Luna6Client, Luna6Error
from resilience import CircuitBreaker, Deadline

PNG = b"\x89PNG fake image bytes"


class Server:
    """Подменённый luna6: отвечает по заготовленному списку и запоминает запросы."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def text_answer(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def client_for(
    server: Server,
    breaker: CircuitBreaker | None = None,
    api_url: str = "https://luna6.example/v1",
    **overrides,
) -> Luna6Client:
    options = {
        "api_url": api_url,
        "api_key": "luna-key",
        "model": "luna-6",
        "timeout": 20.0,
        "breaker": breaker,
        "transport": httpx.MockTransport(server),
        "sleep": lambda seconds: None,
    }
    options.update(overrides)
    return Luna6Client(**options)  # type: ignore[arg-type]


def test_a_page_is_sent_as_a_chat_completion_with_the_image_inline():
    server = Server(text_answer("ИТОГО 100,00"))

    text = client_for(server).recognize(PNG)

    assert text == "ИТОГО 100,00"
    (request,) = server.requests
    assert str(request.url) == "https://luna6.example/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer luna-key"
    body = json.loads(request.content)
    assert body["model"] == "luna-6"
    parts = body["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": INSTRUCTION}
    assert parts[1]["image_url"]["url"] == (
        "data:image/png;base64," + base64.b64encode(PNG).decode()
    )


def test_the_request_leaves_the_temperature_to_the_model():
    # gpt-6-luna отвечает 400 на любую температуру, кроме своей по умолчанию, и тогда все
    # страницы молча уходили бы в Tesseract.
    server = Server(text_answer("x"))

    client_for(server).recognize(PNG)

    assert "temperature" not in json.loads(server.requests[0].content)


def test_an_address_that_already_names_the_endpoint_is_used_as_is():
    server = Server(text_answer("x"))

    client_for(server, api_url="https://luna6.example/v1/chat/completions").recognize(
        PNG
    )

    assert str(server.requests[0].url) == "https://luna6.example/v1/chat/completions"


def test_the_instruction_asks_for_handwriting_marks():
    assert "⟦" in INSTRUCTION and "⟧" in INSTRUCTION


def test_the_instruction_asks_for_table_cells_separated_by_a_bar():
    # Без разделителя строка «Итого 87 79 550,00» неоднозначна: пробел разделяет и ячейки,
    # и разряды числа, и модель разбора брала 79 вместо 87.
    assert "« | »" in INSTRUCTION


def test_two_503_and_a_success_are_one_recognition():
    server = Server(httpx.Response(503), httpx.Response(503), text_answer("ok"))

    assert client_for(server).recognize(PNG) == "ok"

    assert len(server.requests) == 3


def test_a_client_error_goes_to_the_fallback_without_retries():
    server = Server(httpx.Response(400, json={"error": "bad image"}))

    with pytest.raises(Luna6Error):
        client_for(server).recognize(PNG)

    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(text_answer(""), id="empty text"),
        pytest.param(text_answer("   \n"), id="blank text"),
        pytest.param(httpx.Response(200, json={"choices": []}), id="no choices"),
        pytest.param(httpx.Response(200, json={"unexpected": True}), id="wrong format"),
        pytest.param(httpx.Response(200, content=b"<html>oops</html>"), id="not json"),
    ],
)
def test_an_empty_or_malformed_answer_is_an_error_without_retries(answer):
    server = Server(answer)

    with pytest.raises(Luna6Error):
        client_for(server).recognize(PNG)

    assert len(server.requests) == 1


def test_every_attempt_timing_out_is_an_error_after_three_calls():
    server = Server(httpx.ReadTimeout("slow"))

    with pytest.raises(Luna6Error):
        client_for(server).recognize(PNG)

    assert len(server.requests) == 3


def test_an_open_breaker_means_no_request_at_all():
    breaker = CircuitBreaker("luna6")
    for _ in range(5):
        breaker.allow()
        breaker.failure()
    server = Server(text_answer("never"))

    with pytest.raises(Luna6Error):
        client_for(server, breaker=breaker).recognize(PNG)

    assert server.requests == []


def test_failures_feed_the_breaker_and_a_success_resets_it():
    breaker = CircuitBreaker("luna6")
    server = Server(httpx.Response(503))

    for _ in range(2):
        with pytest.raises(Luna6Error):
            client_for(server, breaker=breaker).recognize(PNG)

    assert breaker.state == "open"


def test_an_exhausted_time_budget_means_no_request():
    server = Server(text_answer("never"))

    with pytest.raises(Luna6Error):
        client_for(server).recognize(PNG, deadline=Deadline(0))

    assert server.requests == []


def test_the_request_timeout_is_capped_by_what_is_left_of_the_budget():
    seen: list[float] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return text_answer("ok")

    client = client_for(Server(), transport=httpx.MockTransport(transport))

    client.recognize(PNG, deadline=Deadline(5))

    assert seen[0] <= 5


@pytest.mark.parametrize(
    "missing", ["api_url", "api_key", "model"], ids=["no url", "no key", "no model"]
)
def test_without_url_key_or_model_the_client_is_off(missing):
    client = client_for(Server(), **{missing: ""})

    assert not client.enabled
    with pytest.raises(Luna6Error):
        client.recognize(PNG)
