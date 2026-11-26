"""Клиент Telegram Bot API (PRD §6.2, §7.3, §8). Сервер подменён транспортом httpx,
настоящих запросов нет."""

import json
import logging

import httpx
import pytest

from resilience import CircuitBreaker, CircuitOpenError
from telegram import FileTooLargeError, TelegramClient, TelegramError

TOKEN = "123456:test-token-for-pytest-abcdefgh"
API = "https://telegram.example"


class Server:
    """Подменённый Bot API: отвечает по заготовленному списку и запоминает запросы.
    Последний ответ повторяется."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def body(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


def ok(result: object = None) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


def refusal(status: int, description: str, **parameters: int) -> httpx.Response:
    body: dict = {"ok": False, "error_code": status, "description": description}
    if parameters:
        body["parameters"] = parameters
    return httpx.Response(status, json=body)


def client_for(server: Server, **overrides) -> TelegramClient:
    options: dict = {
        "token": TOKEN,
        "base_url": API,
        "transport": httpx.MockTransport(server),
        "sleep": lambda seconds: None,
    }
    options.update(overrides)
    return TelegramClient(**options)


def test_send_message_replies_with_html_and_a_button():
    server = Server(ok({"message_id": 7}))

    client_for(server).send_message(
        42,
        "<b>Принято</b>",
        reply_to=5,
        link="https://receipts.example/ui/#/documents/1",
        link_as_button=True,
    )

    (request,) = server.requests
    assert str(request.url) == f"{API}/bot{TOKEN}/sendMessage"
    body = server.body()
    assert body["chat_id"] == 42
    assert body["text"] == "<b>Принято</b>"
    assert body["parse_mode"] == "HTML"
    assert body["reply_parameters"] == {
        "message_id": 5,
        "allow_sending_without_reply": True,
    }
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [
                {
                    "text": "Открыть в веб-приложении",
                    "url": "https://receipts.example/ui/#/documents/1",
                }
            ]
        ]
    }


def test_a_link_that_is_not_a_button_goes_into_the_text():
    server = Server(ok({"message_id": 1}))

    client_for(server).send_message(
        42, "Принято", link="http://localhost:8000/ui/#/documents/1"
    )

    body = server.body()
    assert "reply_markup" not in body
    assert body["text"] == (
        "Принято\n\nОткрыть в веб-приложении:\nhttp://localhost:8000/ui/#/documents/1"
    )


ATTACH = ("Присоединить к № 12", "attach:13:12")
ACTION_ROW = [{"text": "Присоединить к № 12", "callback_data": "attach:13:12"}]


def test_action_buttons_go_first_and_the_link_button_second():
    server = Server(ok({"message_id": 1}))

    client_for(server).send_message(
        42,
        "Лист?",
        link="https://receipts.example/ui/#/documents/12",
        link_as_button=True,
        actions=[ATTACH],
    )

    assert server.body()["reply_markup"]["inline_keyboard"] == [
        ACTION_ROW,
        [
            {
                "text": "Открыть в веб-приложении",
                "url": "https://receipts.example/ui/#/documents/12",
            }
        ],
    ]


def test_action_buttons_stay_when_the_link_goes_into_the_text():
    server = Server(
        refusal(400, "Bad Request: BUTTON_URL_INVALID"), ok({"message_id": 1})
    )

    client_for(server).send_message(
        42,
        "Лист?",
        link="http://box.example/ui/",
        link_as_button=True,
        actions=[ATTACH],
    )

    resent = server.body(1)
    assert resent["reply_markup"] == {"inline_keyboard": [ACTION_ROW]}
    assert resent["text"].endswith("http://box.example/ui/")


def test_a_button_press_is_answered_once_without_retries():
    server = Server(refusal(502, "Bad Gateway"))

    with pytest.raises(TelegramError):
        client_for(server).answer_callback("cb1", "Готово")

    assert len(server.requests) == 1
    assert server.body() == {"callback_query_id": "cb1", "text": "Готово"}


@pytest.mark.parametrize(
    "description",
    [
        "Bad Request: inline keyboard button URL 'http://box' is invalid: Wrong HTTP URL",
        "Bad Request: BUTTON_URL_INVALID",
    ],
)
def test_a_rejected_button_is_resent_as_a_link_in_the_text(description):
    server = Server(refusal(400, description), ok({"message_id": 1}))

    client_for(server).send_message(
        42, "Принято", link="http://box.example/ui/", link_as_button=True
    )

    assert len(server.requests) == 2
    assert "reply_markup" not in server.body(1)
    assert "http://box.example/ui/" in server.body(1)["text"]


def test_a_429_waits_at_least_the_retry_after_and_succeeds():
    server = Server(
        refusal(429, "Too Many Requests: retry after 7", retry_after=7),
        ok({"message_id": 1}),
    )
    pauses: list[float] = []

    client_for(server, sleep=pauses.append).send_message(42, "Принято")

    assert len(server.requests) == 2
    assert pauses == [pytest.approx(7, abs=0.001)]


@pytest.mark.parametrize(
    ("status", "description", "undeliverable"),
    [
        (403, "Forbidden: bot was blocked by the user", True),
        (400, "Bad Request: chat not found", True),
        (400, "Bad Request: message text is empty", False),
    ],
    ids=["blocked", "chat not found", "other"],
)
def test_a_4xx_is_not_retried_and_tells_whether_delivery_is_possible(
    status, description, undeliverable
):
    server = Server(refusal(status, description))

    with pytest.raises(TelegramError) as caught:
        client_for(server).send_message(42, "Принято")

    assert caught.value.status == status
    assert caught.value.is_undeliverable is undeliverable
    assert len(server.requests) == 1


def test_temporary_errors_are_retried_three_times_and_then_raised():
    server = Server(httpx.Response(502, text="Bad Gateway"))

    with pytest.raises(TelegramError) as caught:
        client_for(server).send_message(42, "Принято")

    assert caught.value.status == 502
    assert len(server.requests) == 3


def test_without_retries_there_is_one_attempt():
    server = Server(httpx.ConnectError("нет сети"))

    with pytest.raises(httpx.ConnectError):
        client_for(server).send_message(42, "Принято", retry=False)

    assert len(server.requests) == 1


def test_five_failures_open_the_circuit_breaker():
    server = Server(httpx.Response(500))
    client = client_for(server, breaker=CircuitBreaker("telegram"))

    for _ in range(5):
        with pytest.raises(TelegramError):
            client.send_message(42, "Принято", retry=False)
    with pytest.raises(CircuitOpenError):
        client.send_message(42, "Принято", retry=False)

    assert len(server.requests) == 5


def test_get_updates_asks_for_messages_and_button_presses_without_retries():
    update = {"update_id": 11, "message": {}}
    server = Server(ok([update]))

    assert client_for(server).get_updates(11, timeout=30) == [update]
    assert server.body() == {
        "offset": 11,
        "timeout": 30,
        "allowed_updates": ["message", "callback_query"],
    }

    broken = Server(httpx.Response(500))
    with pytest.raises(TelegramError):
        client_for(broken).get_updates(None, timeout=30)
    assert len(broken.requests) == 1
    assert "offset" not in broken.body()


def file_server(content: bytes, *, size: int | None = None) -> Server:
    info: dict[str, object] = {"file_id": "abc", "file_path": "photos/file_1.jpg"}
    info["file_size"] = len(content) if size is None else size
    return Server(ok(info), httpx.Response(200, content=content))


def test_a_file_is_found_and_downloaded():
    server = file_server(b"jpeg bytes")

    assert client_for(server).fetch_file("abc", limit=1000) == b"jpeg bytes"
    assert server.body(0) == {"file_id": "abc"}
    assert str(server.requests[1].url) == f"{API}/file/bot{TOKEN}/photos/file_1.jpg"


def test_a_broken_download_is_repeated():
    info = {"file_id": "abc", "file_path": "photos/file_1.jpg", "file_size": 3}
    server = Server(
        ok(info),
        httpx.ReadError("обрыв"),
        ok(info),
        httpx.Response(200, content=b"abc"),
    )

    assert client_for(server).fetch_file("abc", limit=10) == b"abc"
    assert len(server.requests) == 4


@pytest.mark.parametrize("size", [2000, 1], ids=["reported", "actual"])
def test_a_file_over_the_limit_is_refused_without_retries(size):
    server = file_server(b"x" * 2000, size=size)

    with pytest.raises(FileTooLargeError):
        client_for(server).fetch_file("abc", limit=1000)

    # По заявленному размеру скачивания нет вовсе, по настоящему одно.
    assert len(server.requests) == (1 if size == 2000 else 2)


def test_the_token_stays_out_of_logs_and_error_texts(caplog):
    server = Server(httpx.ConnectError("нет сети"))
    client = client_for(server, breaker=CircuitBreaker("telegram"))

    with caplog.at_level(logging.DEBUG, logger="telegram"):
        for _ in range(5):
            with pytest.raises(httpx.ConnectError) as caught:
                client.send_message(42, "Принято", retry=False)
    assert TOKEN not in str(caught.value)

    with pytest.raises(TelegramError) as refused:
        client_for(Server(refusal(400, "Bad Request"))).send_message(42, "Принято")
    assert TOKEN not in str(refused.value)
    assert TOKEN not in caplog.text
