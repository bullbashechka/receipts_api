"""Уведомления о результате: запись в outbox и доставка (PRD §6.2, §7.2)."""

import pytest
from fakes import FakeTelegram, extraction
from fastapi.testclient import TestClient
from make_files import jpeg
from test_bot import Clock, link

import bot
import worker
from db import claim_document
from deps import pool, storage


@pytest.fixture
def telegram_bot(client: TestClient, fake_telegram: FakeTelegram) -> bot.Bot:
    runner = bot.Bot(clock=Clock(), sleep=lambda seconds: None)
    link(client, fake_telegram, runner)
    return runner


def send_photo(fake: FakeTelegram, telegram_bot: bot.Bot, sql, color: int = 1) -> int:
    """Фото боту, принятое как документ. Возвращает id документа."""
    fake.photo(jpeg(64, 48, color=(color, 100, 100)))
    telegram_bot.poll_once()
    ((document_id,),) = sql(
        "SELECT id FROM documents WHERE source = 'telegram' ORDER BY id DESC LIMIT 1"
    )
    return document_id


def outbox(sql) -> list[tuple]:
    return sql(
        "SELECT document_id, event_key, kind, status, chat_id FROM notifications_outbox "
        "WHERE kind <> 'reply' ORDER BY id"
    )


def test_the_first_recognition_queues_one_summary(
    fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)

    process_jobs()

    # Чат берётся из привязки в момент отправки, поэтому здесь его нет.
    assert outbox(sql) == [(document_id, "result", "recognized", "pending", None)]


def test_a_failed_processing_queues_a_failure_notice(
    fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    storage.delete_prefix("")

    process_jobs()

    assert outbox(sql) == [(document_id, "result", "failed", "pending", None)]


def test_a_web_document_notifies_nobody(
    fake_telegram, telegram_bot, upload_document, sql, process_jobs
):
    upload_document()

    process_jobs()

    assert outbox(sql) == []


def test_without_a_link_there_is_no_notification(
    client: TestClient, fake_telegram, telegram_bot, sql, process_jobs
):
    send_photo(fake_telegram, telegram_bot, sql)
    client.delete("/telegram/link")

    process_jobs()

    assert outbox(sql) == []


@pytest.mark.parametrize("first_linked", [True, False], ids=["sent", "unlinked"])
@pytest.mark.parametrize("action", ["reprocess", "type"])
def test_actions_in_the_web_app_never_add_a_summary(
    client: TestClient,
    fake_telegram,
    telegram_bot,
    fake_llm,
    sql,
    process_jobs,
    action,
    first_linked,
):
    fake_llm.says_type("receipt")
    fake_llm.answer = extraction("receipt")
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    if not first_linked:
        client.delete("/telegram/link")
    process_jobs()
    if not first_linked:
        link(client, fake_telegram, telegram_bot)
    before = outbox(sql)

    version = client.get(f"/documents/{document_id}").json()["version"]
    body = (
        {"version": version, "type": "z2"} if action == "type" else {"version": version}
    )
    response = client.post(f"/documents/{document_id}/{action}", json=body)
    assert response.status_code == 200, response.text
    assert process_jobs() == 1

    assert outbox(sql) == before


def test_finishing_the_same_run_twice_does_not_notify_twice(
    fake_telegram, telegram_bot, sql
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    with pool.connection() as conn:
        claimed = claim_document(conn, document_id)
    assert claimed is not None

    worker._finish(claimed, failure="Файл повреждён")
    worker._finish(claimed, failure="Файл повреждён")

    assert len(outbox(sql)) == 1


def test_deleting_a_document_cancels_its_notification(
    client: TestClient, fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    process_jobs()

    assert client.delete(f"/documents/{document_id}").status_code == 204

    assert outbox(sql) == [(document_id, "result", "recognized", "cancelled", None)]
