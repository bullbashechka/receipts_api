"""Кнопка «Присоединить» под сводкой второго листа: бот присоединяет лист к документу по
нажатию (callback_query), отвечает на сводку и гасит часики на кнопке."""

import pytest
from conftest import FIRST_SHEET, SECOND_SHEET
from fakes import FakeTelegram
from fastapi.testclient import TestClient
from make_files import jpeg
from test_bot import Clock, link

import bot
import telegram_texts


@pytest.fixture
def telegram_bot(client: TestClient, fake_telegram: FakeTelegram) -> bot.Bot:
    runner = bot.Bot(clock=Clock(), sleep=lambda seconds: None)
    link(client, fake_telegram, runner)
    return runner


def send(fake: FakeTelegram, runner: bot.Bot, sql, size: tuple[int, int]) -> int:
    fake.photo(jpeg(size[0], size[1], color=(9, 9, 9)))
    runner.poll_once()
    ((document_id,),) = sql("SELECT max(id) FROM documents")
    return document_id


@pytest.fixture
def pair(fake_telegram, telegram_bot, sql, sheets, process_jobs) -> tuple[int, int]:
    """Накладная и её второй лист из Telegram, оба распознаны."""
    invoice = send(fake_telegram, telegram_bot, sql, FIRST_SHEET)
    sheet = send(fake_telegram, telegram_bot, sql, SECOND_SHEET)
    process_jobs()
    fake_telegram.sent.clear()
    return invoice, sheet


def press(fake: FakeTelegram, runner: bot.Bot, data: str, user_id: int = 500) -> None:
    fake.callback(data, user_id=user_id, message_id=1001)
    runner.poll_once()


def test_pressing_the_button_attaches_the_sheet(
    client: TestClient, fake_telegram, telegram_bot, pair
):
    invoice, sheet = pair

    press(fake_telegram, telegram_bot, f"attach:{sheet}:{invoice}")

    assert client.get(f"/documents/{sheet}").status_code == 404
    body = client.get(f"/documents/{invoice}").json()
    assert body["status"] == "uploaded"
    (reply,) = fake_telegram.sent
    assert reply.text == (
        "Лист присоединён к накладной № 0098. Распознаю заново и пришлю итог."
    )
    assert reply.reply_to == 1001
    assert fake_telegram.answered == [("cb1", None)]


def test_the_attached_document_is_recognized_with_both_pages(
    client: TestClient, fake_telegram, telegram_bot, pair, process_jobs
):
    invoice, sheet = pair
    press(fake_telegram, telegram_bot, f"attach:{sheet}:{invoice}")

    process_jobs()

    body = client.get(f"/documents/{invoice}").json()
    assert body["status"] == "needs_review"
    assert body["page_count"] == 2


def test_a_second_press_says_the_sheet_is_already_attached(
    fake_telegram, telegram_bot, pair
):
    invoice, sheet = pair
    press(fake_telegram, telegram_bot, f"attach:{sheet}:{invoice}")
    fake_telegram.sent.clear()

    press(fake_telegram, telegram_bot, f"attach:{sheet}:{invoice}")

    (reply,) = fake_telegram.sent
    assert reply.text == telegram_texts.SHEET_GONE


def test_a_press_from_an_unlinked_telegram_changes_nothing(
    client: TestClient, fake_telegram, telegram_bot, pair
):
    invoice, sheet = pair

    press(fake_telegram, telegram_bot, f"attach:{sheet}:{invoice}", user_id=777)

    assert client.get(f"/documents/{sheet}").status_code == 200
    (reply,) = fake_telegram.sent
    assert reply.text == telegram_texts.instruction()


def test_a_foreign_document_is_not_found(
    client: TestClient, fake_telegram, telegram_bot, pair, create_user_and_return_auth
):
    _, sheet = pair
    stranger = create_user_and_return_auth(email="other@mail.com")
    foreign = client.post(
        "/documents", json={"type": "z2", "fields": {}, "lines": []}, headers=stranger
    ).json()["id"]

    press(fake_telegram, telegram_bot, f"attach:{sheet}:{foreign}")

    (reply,) = fake_telegram.sent
    assert reply.text == f"Документ № {foreign} не найден"
    assert client.get(f"/documents/{sheet}").status_code == 200


def test_a_confirmed_document_refuses_the_sheet(
    client: TestClient, fake_telegram, telegram_bot, pair, sql
):
    invoice, sheet = pair
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (invoice,))

    press(fake_telegram, telegram_bot, f"attach:{sheet}:{invoice}")

    (reply,) = fake_telegram.sent
    assert reply.text == (
        f"Нельзя присоединить к документу № {invoice} в статусе проверен"
    )


def test_a_button_press_is_handled_once(fake_telegram, telegram_bot, pair, sql):
    invoice, sheet = pair
    update = fake_telegram.callback(f"attach:{sheet}:{invoice}", message_id=1001)
    telegram_bot.poll_once()
    fake_telegram.updates.append(update)

    telegram_bot.poll_once()

    assert len(fake_telegram.sent) == 1
    assert sql(
        "SELECT count(*) FROM document_audit WHERE action = 'sheet_attached'"
    ) == [(1,)]


def summaries(sql) -> list[tuple]:
    return sql(
        "SELECT document_id, event_key, status FROM notifications_outbox "
        "WHERE kind <> 'reply' ORDER BY id"
    )


def test_after_attaching_from_telegram_the_document_is_reported_again(
    fake_telegram, telegram_bot, pair, sql, process_jobs
):
    invoice, sheet = pair
    before = summaries(sql)
    press(fake_telegram, telegram_bot, f"attach:{sheet}:{invoice}")

    process_jobs()

    assert summaries(sql)[len(before) :] == [(invoice, "result:2", "pending")]


def test_after_attaching_in_the_web_app_no_summary_is_added(
    client: TestClient, telegram_bot, pair, sql, process_jobs
):
    invoice, sheet = pair
    before = summaries(sql)
    version = client.get(f"/documents/{sheet}").json()["version"]
    response = client.post(
        f"/documents/{sheet}/attach", json={"version": version, "target_id": invoice}
    )
    assert response.status_code == 200

    process_jobs()

    new = [row for row in summaries(sql) if row not in before]
    assert all(document_id != invoice for document_id, _, _ in new)
