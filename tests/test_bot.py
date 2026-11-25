"""Бот: long polling, привязка и команды (PRD §6.2, §7.2). Bot API подменён."""

import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest
from fakes import FakeTelegram
from fastapi.testclient import TestClient

import bot
import linking
import telegram_texts
from deps import pool

LINKED_TEXT = (
    "Telegram подключён к аккаунту e***@mail.com. Отправляйте фото или файлы документов"
)
INVALID_LINK_TEXT = (
    "Ссылка недействительна или устарела. Получите новую в веб-приложении: "
    "раздел «Telegram» → «Подключить Telegram»"
)
TAKEN_TEXT = (
    "Этот Telegram уже подключён к другому аккаунту. Отправьте /unlink и перейдите "
    "по ссылке ещё раз"
)
NO_FILE_TEXT = (
    "Отправьте фото или файл документа: JPG, PNG, HEIC или PDF до 10 МБ. Справка: /help"
)
UNLINKED_TEXT = (
    "Чтобы отправлять документы, подключите Telegram в веб-приложении: "
    "http://localhost:8000/ui/#/telegram → «Подключить Telegram»"
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def telegram_bot(clock: Clock) -> bot.Bot:
    return bot.Bot(clock=clock, sleep=lambda seconds: None)


def new_code(client: TestClient, headers: dict | None = None) -> str:
    response = client.post("/telegram/link-code", headers=headers)
    assert response.status_code == 200
    return parse_qs(urlsplit(response.json()["deep_link"]).query)["start"][0]


def link(client, fake: FakeTelegram, telegram_bot, user_id: int = 500) -> None:
    """Привязывает Telegram-пользователя к текущему аккаунту клиента и забывает ответ."""
    fake.message(f"/start {new_code(client)}", user_id=user_id)
    telegram_bot.poll_once()
    fake.sent.clear()


def test_start_with_a_code_links_the_account_and_replies(
    client: TestClient, fake_telegram, telegram_bot, sql
):
    code = new_code(client)
    update = fake_telegram.message(f"/start {code}", username="nurlan_k")

    telegram_bot.poll_once()

    (message,) = fake_telegram.sent
    assert message.chat_id == 500
    assert message.text == LINKED_TEXT
    assert message.reply_to == update["message"]["message_id"]
    state = client.get("/telegram/link").json()
    assert state["linked"] is True
    assert state["telegram_username"] == "nurlan_k"
    assert sql("SELECT count(*) FROM telegram_link_codes") == [(0,)]
    assert sql("SELECT action, actor FROM document_audit") == [
        ("telegram_linked", "user")
    ]


@pytest.mark.parametrize("case", ["used", "expired", "unknown"])
def test_a_code_that_no_longer_works_is_refused(
    client: TestClient, fake_telegram, telegram_bot, sql, case
):
    code = new_code(client)
    if case == "used":
        link(client, fake_telegram, telegram_bot, user_id=500)
        code = new_code(client)
        fake_telegram.message(f"/start {code}", user_id=500)
        telegram_bot.poll_once()
        fake_telegram.sent.clear()
    elif case == "expired":
        sql("UPDATE telegram_link_codes SET expires_at = now() - interval '1 second'")
    else:
        code = "unknown-code"

    fake_telegram.message(f"/start {code}", user_id=500)
    telegram_bot.poll_once()

    assert fake_telegram.texts() == [INVALID_LINK_TEXT]


@pytest.mark.scenario(
    "Подбор кода привязки в боте",
    "После 10 неверных кодов за час не принимается и верный",
    prd="7.10",
)
def test_ten_bad_codes_an_hour_block_even_a_good_one(
    client: TestClient, fake_telegram, telegram_bot, clock, sql
):
    code = new_code(client)
    for number in range(10):
        fake_telegram.message(f"/start wrong-{number}", user_id=500)
    telegram_bot.poll_once()
    fake_telegram.sent.clear()

    fake_telegram.message(f"/start {code}", user_id=500)
    telegram_bot.poll_once()
    # Отказ не повторяется чаще раза в минуту.
    fake_telegram.message(f"/start {code}", user_id=500)
    telegram_bot.poll_once()

    assert fake_telegram.texts() == ["Слишком много запросов, повторите через 60 минут"]
    assert client.get("/telegram/link").json()["linked"] is False
    assert sql("SELECT count(*) FROM telegram_link_codes") == [(1,)]


@pytest.mark.scenario(
    "Подбор кода привязки в боте",
    "После 10 неверных кодов за час не принимается и верный",
    prd="7.10",
)
def test_good_codes_do_not_count_as_bad_ones(
    client: TestClient, fake_telegram, telegram_bot
):
    for number in range(9):
        fake_telegram.message(f"/start wrong-{number}", user_id=500)
    for _ in range(3):
        link(client, fake_telegram, telegram_bot)

    fake_telegram.message("/start wrong-last", user_id=500)
    telegram_bot.poll_once()

    assert fake_telegram.texts() == [INVALID_LINK_TEXT]


def test_a_telegram_linked_elsewhere_is_refused_and_the_code_survives(
    client: TestClient,
    fake_telegram,
    telegram_bot,
    create_user_and_return_auth,
    sql,
):
    link(client, fake_telegram, telegram_bot, user_id=500)
    stranger = create_user_and_return_auth(email="other@mail.com")
    code = new_code(client, headers=stranger)

    fake_telegram.message(f"/start {code}", user_id=500)
    telegram_bot.poll_once()

    assert fake_telegram.texts() == [TAKEN_TEXT]
    assert client.get("/telegram/link", headers=stranger).json()["linked"] is False
    assert sql("SELECT count(*) FROM telegram_link_codes") == [(1,)]

    fake_telegram.message("/unlink", user_id=500)
    fake_telegram.message(f"/start {code}", user_id=500)
    telegram_bot.poll_once()
    assert client.get("/telegram/link", headers=stranger).json()["linked"] is True


def test_linking_another_telegram_replaces_the_old_one_and_tells_the_old_chat(
    client: TestClient, fake_telegram, telegram_bot
):
    link(client, fake_telegram, telegram_bot, user_id=500)

    fake_telegram.message(f"/start {new_code(client)}", user_id=600)
    telegram_bot.poll_once()

    assert fake_telegram.texts(600) == [LINKED_TEXT]
    assert fake_telegram.texts(500) == [
        "Аккаунт подключён к другому Telegram, этот чат отключён"
    ]


@pytest.mark.scenario(
    "Код привязки использован дважды одновременно",
    "Привязка происходит один раз",
    prd="7.6",
)
def test_one_code_links_only_once_even_at_the_same_moment(
    client: TestClient, fake_telegram, sql
):
    code = new_code(client)

    def redeem(telegram_user_id: int) -> str:
        with pool.connection() as conn:
            return linking.redeem_code(
                conn,
                code=code,
                telegram_user_id=telegram_user_id,
                chat_id=telegram_user_id,
                username=None,
            ).outcome

    with ThreadPoolExecutor(2) as executor:
        outcomes = sorted(executor.map(redeem, [500, 600]))

    assert outcomes == ["invalid", "linked"]
    assert sql("SELECT count(*) FROM telegram_links") == [(1,)]


@pytest.mark.parametrize(
    ("linked", "expected"),
    [
        (False, UNLINKED_TEXT),
        (True, "Telegram подключён"),
    ],
    ids=["unlinked", "linked"],
)
def test_start_without_a_code_greets_and_explains(
    client: TestClient, fake_telegram, telegram_bot, linked, expected
):
    if linked:
        link(client, fake_telegram, telegram_bot)

    fake_telegram.message("/start")
    telegram_bot.poll_once()

    (text,) = fake_telegram.texts()
    assert expected in text
    # Приветствие рассказывает, что делает бот.
    assert "накладн" in text


def test_help_lists_formats_limits_commands_and_advises_sending_files(
    client: TestClient, fake_telegram, telegram_bot
):
    link(client, fake_telegram, telegram_bot)

    fake_telegram.message("/help")
    telegram_bot.poll_once()

    (text,) = fake_telegram.texts()
    for part in ["JPG", "PNG", "HEIC", "PDF", "10 МБ", "файлом", "/status", "/unlink"]:
        assert part in text
    assert "http://localhost:8000/ui/" in text


def test_status_shows_the_last_five_documents_from_any_channel(
    client: TestClient, fake_telegram, telegram_bot, make_document, insert_document, sql
):
    link(client, fake_telegram, telegram_bot)
    ids = []
    for number in range(5):
        ids.append(
            make_document(
                "receipt",
                {"receipt_number": f"WEB-{number}", "issued_at": "2026-11-20T10:00"},
                [],
            )["id"]
        )
    from_telegram = insert_document(status="failed", source="telegram")
    sql(
        "UPDATE documents SET created_at = now() + interval '1 minute' WHERE id = %s",
        (from_telegram,),
    )

    fake_telegram.message("/status")
    telegram_bot.poll_once()

    (text,) = fake_telegram.texts()
    assert f"/ui/#/documents/{from_telegram}" in text
    assert "ошибка обработки" in text
    assert "Тип не определён" in text
    # Пять самых новых: старый документ не попал, остальные на месте.
    assert f"/ui/#/documents/{ids[0]}\n" not in text + "\n"
    assert "WEB-4" in text and "20.11.2026" in text and "требует проверки" in text
    assert text.index(f"documents/{from_telegram}") < text.index("WEB-4")


def test_status_without_documents_says_so(
    client: TestClient, fake_telegram, telegram_bot
):
    link(client, fake_telegram, telegram_bot)

    fake_telegram.message("/status")
    telegram_bot.poll_once()

    assert fake_telegram.texts() == [
        "Пока нет документов. Отправьте фото или файл чека или накладной."
    ]


def test_unlink_removes_the_link_and_the_next_photo_gets_the_instruction(
    client: TestClient, fake_telegram, telegram_bot
):
    link(client, fake_telegram, telegram_bot)

    fake_telegram.message("/unlink")
    telegram_bot.poll_once()
    fake_telegram.photo(b"jpeg")
    telegram_bot.poll_once()

    first, second = fake_telegram.texts()
    assert "e***@mail.com" in first and "отключ" in first.lower()
    assert second == UNLINKED_TEXT
    assert client.get("/telegram/link").json()["linked"] is False
    assert fake_telegram.count("getFile") == 0


def test_an_unlinked_chat_gets_one_instruction_a_minute_and_no_downloads(
    fake_telegram, telegram_bot, clock, sql
):
    for _ in range(3):
        fake_telegram.photo(b"jpeg")
    fake_telegram.message("привет")
    fake_telegram.message("привет", user_id=600)
    telegram_bot.poll_once()

    assert fake_telegram.texts(500) == [UNLINKED_TEXT]
    assert fake_telegram.texts(600) == [UNLINKED_TEXT]
    assert fake_telegram.count("getFile") == 0
    assert sql("SELECT count(*) FROM documents") == [(0,)]
    assert sql("SELECT count(*) FROM telegram_updates") == [(5,)]


def test_a_group_chat_is_answered_that_the_bot_is_private_only(
    client: TestClient, fake_telegram, telegram_bot, sql
):
    link(client, fake_telegram, telegram_bot)

    fake_telegram.photo(b"jpeg", chat_id=-100, chat_type="group")
    telegram_bot.poll_once()

    assert fake_telegram.texts(-100) == ["Бот работает только в личных сообщениях"]
    assert fake_telegram.count("getFile") == 0


@pytest.mark.parametrize(
    "content",
    [{"text": "привет"}, {"sticker": {"file_id": "s"}}, {"text": "/unknown"}],
    ids=["text", "sticker", "unknown command"],
)
def test_a_message_without_a_file_gets_a_hint(
    client: TestClient, fake_telegram, telegram_bot, content
):
    link(client, fake_telegram, telegram_bot)

    fake_telegram.message(**content)
    telegram_bot.poll_once()

    assert fake_telegram.texts() == [NO_FILE_TEXT]


def test_the_offset_is_stored_and_an_update_is_handled_once(
    client: TestClient, fake_telegram, telegram_bot, clock, sql
):
    link(client, fake_telegram, telegram_bot)
    update = fake_telegram.message("/help")
    telegram_bot.poll_once()
    assert sql("SELECT last_update_id FROM telegram_state") == [(update["update_id"],)]

    # Telegram прислал то же обновление ещё раз (бот перезапустили до подтверждения).
    fake_telegram.updates.append(update)
    restarted = bot.Bot(clock=clock, sleep=lambda seconds: None)
    restarted.poll_once()

    assert len(fake_telegram.sent) == 1
    last_call = [body for name, body in fake_telegram.calls if name == "getUpdates"][-1]
    assert last_call["offset"] == update["update_id"] + 1


def test_without_the_database_the_offset_does_not_move(
    client: TestClient, fake_telegram, telegram_bot, sql, monkeypatch
):
    link(client, fake_telegram, telegram_bot)
    before = sql("SELECT last_update_id FROM telegram_state")
    fake_telegram.message("/help")

    def broken(*args, **kwargs):
        raise psycopg.OperationalError("нет базы")

    with monkeypatch.context() as patched:
        patched.setattr(pool, "connection", broken)
        with pytest.raises(psycopg.OperationalError):
            telegram_bot.poll_once()
    assert sql("SELECT last_update_id FROM telegram_state") == before
    assert fake_telegram.sent == []

    telegram_bot.poll_once()

    assert len(fake_telegram.sent) == 1


def test_a_commit_that_fails_does_not_confirm_the_message_to_telegram(
    client: TestClient, fake_telegram, telegram_bot, monkeypatch
):
    link(client, fake_telegram, telegram_bot)
    fake_telegram.message("/help")
    real_connection, real_save = pool.connection, bot.save_bot_offset
    saved: list[bool] = []

    def save_offset(conn, update_id):
        real_save(conn, update_id)
        saved.append(True)

    @contextmanager
    def lost_on_commit(*args, **kwargs):
        saved.clear()
        with real_connection(*args, **kwargs) as conn:
            yield conn
            if saved:
                raise psycopg.OperationalError("связь оборвалась при коммите")

    with monkeypatch.context() as patched:
        patched.setattr(pool, "connection", lost_on_commit)
        patched.setattr(bot, "save_bot_offset", save_offset)
        with pytest.raises(psycopg.OperationalError):
            telegram_bot.poll_once()

    telegram_bot.poll_once()

    assert len(fake_telegram.sent) == 1


def test_the_bot_survives_a_message_that_breaks_the_handler(
    client: TestClient, fake_telegram, telegram_bot, monkeypatch, sql
):
    link(client, fake_telegram, telegram_bot)

    def explode(*args, **kwargs):
        raise ValueError("неожиданный сбой")

    monkeypatch.setattr(telegram_texts, "help_text", explode)
    update = fake_telegram.message("/help")
    telegram_bot.poll_once()

    assert fake_telegram.texts() == [
        "Не удалось обработать сообщение, отправьте его ещё раз"
    ]
    assert sql("SELECT last_update_id FROM telegram_state") == [(update["update_id"],)]


def test_a_reply_telegram_does_not_take_stays_in_the_outbox(
    client: TestClient, fake_telegram, telegram_bot, sql
):
    link(client, fake_telegram, telegram_bot)
    fake_telegram.down("sendMessage")

    fake_telegram.message("/help")
    telegram_bot.poll_once()

    assert fake_telegram.count("sendMessage") >= 3
    assert sql(
        "SELECT status, attempts, next_attempt_at <= now() FROM notifications_outbox "
        "WHERE event_key LIKE 'reply:%%' ORDER BY id DESC LIMIT 1"
    ) == [("pending", 1, True)]


def test_a_reply_to_a_user_who_blocked_the_bot_is_undeliverable(
    client: TestClient, fake_telegram, telegram_bot, sql
):
    link(client, fake_telegram, telegram_bot)
    fake_telegram.refuse("sendMessage", 403, "Forbidden: bot was blocked by the user")

    fake_telegram.message("/help")
    telegram_bot.poll_once()

    assert sql("SELECT status FROM notifications_outbox ORDER BY id DESC LIMIT 1") == [
        ("undeliverable",)
    ]


def test_a_broken_get_updates_is_retried_with_growing_pauses(
    fake_telegram, monkeypatch, clock
):
    monkeypatch.setattr(bot, "jitter", lambda: 1.0)
    fake_telegram.fail("getUpdates", httpx.ConnectError("нет сети"), times=7)
    pauses: list[float] = []
    runner = bot.Bot(clock=clock, sleep=lambda seconds: None)

    def sleep(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 7:
            runner.stop()

    runner._sleep = sleep
    runner.run()

    assert pauses == [1, 2, 4, 8, 16, 30, 30]


def test_the_bot_stops_when_asked(fake_telegram, telegram_bot):
    worker = threading.Thread(target=telegram_bot.run, daemon=True)
    worker.start()
    telegram_bot.stop()
    worker.join(timeout=10)

    assert not worker.is_alive()


def test_health_follows_the_last_successful_get_updates(telegram_bot, clock):
    assert telegram_bot.health.ok() is False

    telegram_bot.poll_once()
    assert telegram_bot.health.ok() is True

    clock.advance(119)
    assert telegram_bot.health.ok() is True
    clock.advance(2)
    assert telegram_bot.health.ok() is False


def test_the_health_endpoint_answers_200_or_503(telegram_bot):
    server = bot.start_health_server(telegram_bot.health, port=0)
    url = f"http://127.0.0.1:{server.server_address[1]}/health"
    try:
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(url, timeout=5)
        assert caught.value.code == 503

        telegram_bot.poll_once()
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("base_url", "buttons"),
    [
        ("http://localhost:8000", False),
        ("http://192.168.1.10:8000", False),
        ("http://[::1]:8000", False),
        ("http://box:8000", False),
        ("http://receipts.local", False),
        ("https://receipts.example.kz", True),
    ],
)
def test_links_are_buttons_only_for_a_public_domain(base_url, buttons):
    assert telegram_texts.links_as_buttons(base_url) is buttons
