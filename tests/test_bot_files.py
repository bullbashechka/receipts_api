"""Приём файлов ботом (PRD §6.2, §7.3). Bot API подменён, хранилище и база настоящие."""

import re
from dataclasses import replace

import pytest
from fakes import FakeTelegram
from fastapi.testclient import TestClient
from make_files import jpeg, pdf, png
from test_bot import UNLINKED_TEXT, Clock, link

import bot
import limits
import linking
from deps import pool, storage
from intake import MAX_FILE_BYTES

ACCEPTED = "Документ принят, распознаю…"
FORMATS = "Допустимые форматы: JPG, PNG, HEIC или PDF до 10 МБ"


@pytest.fixture
def telegram_bot(client: TestClient, fake_telegram: FakeTelegram) -> bot.Bot:
    """Бот, у которого Telegram пользователя 500 уже подключён к аккаунту клиента."""
    runner = bot.Bot(clock=Clock(), sleep=lambda seconds: None)
    link(client, fake_telegram, runner)
    return runner


def documents(sql) -> list[tuple]:
    return sql(
        "SELECT id, source, status, file_name, file_format, page_count "
        "FROM documents ORDER BY id"
    )


def test_a_photo_becomes_a_document_from_its_largest_size(
    client: TestClient, fake_telegram, telegram_bot, sql, process_jobs
):
    content = jpeg(300, 400)
    update = fake_telegram.photo(content)

    telegram_bot.poll_once()

    ((document_id, source, status, name, file_format, pages),) = documents(sql)
    assert (source, status, name, file_format, pages) == (
        "telegram",
        "uploaded",
        None,
        "jpg",
        1,
    )
    requested = [body for method, body in fake_telegram.calls if method == "getFile"]
    assert requested == [{"file_id": "photo1"}]
    (reply,) = fake_telegram.sent
    assert reply.text == ACCEPTED
    assert reply.reply_to == update["message"]["message_id"]

    assert process_jobs() == 1
    listed = client.get("/documents", params={"source": "telegram"}).json()["items"]
    assert [item["id"] for item in listed] == [document_id]
    assert listed[0]["status"] == "needs_review"

    response = client.get(f"/documents/{document_id}/file")
    assert response.content == content
    assert (
        f'filename="telegram_{document_id}.jpg"'
        in response.headers["content-disposition"]
    )


def test_a_pdf_sent_as_a_file_is_one_document_with_its_pages(
    fake_telegram, telegram_bot, sql
):
    fake_telegram.file(pdf(pages=3), name="Накладная.pdf")

    telegram_bot.poll_once()

    assert [row[3:] for row in documents(sql)] == [("Накладная.pdf", "pdf", 3)]
    assert fake_telegram.texts() == [ACCEPTED]


def test_a_file_over_ten_megabytes_is_refused_without_downloading(
    fake_telegram, telegram_bot, sql
):
    fake_telegram.file(b"x", size=MAX_FILE_BYTES + 1)

    telegram_bot.poll_once()

    assert fake_telegram.texts() == [f"Файл больше 10 МБ. {FORMATS}"]
    assert fake_telegram.count("getFile") == 0
    assert documents(sql) == []


def test_a_file_that_turns_out_to_be_bigger_than_said_is_refused(
    fake_telegram, telegram_bot, sql
):
    fake_telegram.file(b"x" * (MAX_FILE_BYTES + 1), size=100)

    telegram_bot.poll_once()

    assert fake_telegram.texts() == [f"Файл больше 10 МБ. {FORMATS}"]
    assert documents(sql) == []


def test_an_unsupported_file_is_refused_with_the_list_of_formats(
    fake_telegram, telegram_bot, sql
):
    fake_telegram.file(b"just a text", name="notes.png")

    telegram_bot.poll_once()

    assert fake_telegram.texts() == [f"Неподдерживаемый формат файла. {FORMATS}"]
    assert documents(sql) == []


@pytest.mark.parametrize(
    ("status", "hint"),
    [("needs_review", False), ("failed", True)],
    ids=["waiting", "failed"],
)
def test_the_same_file_again_gets_a_link_to_the_existing_document(
    client: TestClient, fake_telegram, telegram_bot, sql, status, hint
):
    content = png(80, 90)
    uploaded = client.post(
        "/documents/upload",
        files=[("files", ("web.png", content, "image/png"))],
    ).json()[0]["document_id"]
    sql("UPDATE documents SET status = %s WHERE id = %s", (status, uploaded))

    fake_telegram.file(content, name="again.png")
    telegram_bot.poll_once()

    assert len(documents(sql)) == 1
    (reply,) = fake_telegram.sent
    assert reply.text.startswith("Этот документ уже загружен")
    assert f"http://localhost:8000/ui/#/documents/{uploaded}" in reply.text
    assert ("Распознать заново" in reply.text) is hint
    assert reply.button_url is None


@pytest.mark.scenario(
    "Обрыв при скачивании файла из Telegram",
    "Вторая попытка удаётся, документ создан один раз",
    prd="7.3",
)
def test_a_download_broken_once_still_gives_one_document(
    fake_telegram, telegram_bot, sql
):
    fake_telegram.down("download", times=1)
    fake_telegram.photo(jpeg())

    telegram_bot.poll_once()

    assert len(documents(sql)) == 1
    assert fake_telegram.texts() == [ACCEPTED]


def test_a_download_that_never_works_asks_to_send_again(
    fake_telegram, telegram_bot, sql
):
    fake_telegram.down("getFile", times=3)
    fake_telegram.photo(jpeg())

    telegram_bot.poll_once()

    assert fake_telegram.count("getFile") == 3
    assert documents(sql) == []
    assert fake_telegram.texts() == [
        "Не удалось получить файл из Telegram, отправьте его ещё раз"
    ]


def test_unavailable_storage_asks_to_send_again_later(
    fake_telegram, telegram_bot, storage_down, sql
):
    fake_telegram.photo(jpeg())

    telegram_bot.poll_once()

    assert documents(sql) == []
    assert fake_telegram.texts() == [
        "Хранилище временно недоступно, отправьте документ ещё раз через несколько минут"
    ]


@pytest.mark.scenario(
    "Обновление Telegram доставлено дважды",
    "Создаётся один документ и один ответ",
    prd="7.6",
)
def test_an_update_delivered_twice_creates_one_document(
    fake_telegram, telegram_bot, sql
):
    update = fake_telegram.photo(jpeg())
    telegram_bot.poll_once()
    fake_telegram.updates.append(update)

    bot.Bot(clock=Clock(), sleep=lambda seconds: None).poll_once()

    assert len(documents(sql)) == 1
    assert fake_telegram.texts() == [ACCEPTED]


def test_unlinking_while_the_file_is_downloading_accepts_nothing(
    client: TestClient, fake_telegram, telegram_bot, monkeypatch, sql
):
    user_id = client.get("/me").json()["id"]
    fetch = bot.deps.telegram_client.fetch_file

    def fetch_and_unlink(*args, **kwargs):
        content = fetch(*args, **kwargs)
        with pool.connection() as conn:
            linking.unlink(conn, user_id)
        return content

    monkeypatch.setattr(bot.deps.telegram_client, "fetch_file", fetch_and_unlink)
    fake_telegram.photo(jpeg())

    telegram_bot.poll_once()

    assert documents(sql) == []
    assert list(storage.iter_objects()) == []
    assert fake_telegram.texts() == [UNLINKED_TEXT]


def test_the_accepted_reply_survives_a_telegram_outage(
    fake_telegram, telegram_bot, sql
):
    fake_telegram.down("sendMessage")
    fake_telegram.photo(jpeg())

    telegram_bot.poll_once()

    assert len(documents(sql)) == 1
    assert sql(
        "SELECT status, text FROM notifications_outbox ORDER BY id DESC LIMIT 1"
    ) == [("pending", ACCEPTED)]


@pytest.mark.scenario(
    "Бот: лимит загрузок исчерпан",
    "Бот называет время ожидания и не скачивает файл",
    prd="7.10",
)
def test_an_exhausted_upload_limit_is_told_without_downloading_the_file(
    client: TestClient, fake_telegram, telegram_bot, sql, monkeypatch
):
    monkeypatch.setattr(limits, "UPLOADS", replace(limits.UPLOADS, max=1))
    fake_telegram.photo(jpeg(70, 48))
    telegram_bot.poll_once()
    fake_telegram.sent.clear()
    downloads = fake_telegram.count("getFile")

    fake_telegram.photo(jpeg(71, 48))
    telegram_bot.poll_once()

    (text,) = fake_telegram.texts()
    assert re.fullmatch(
        r"Превышен лимит загрузок, повторите через \d+ минут[уы]?", text
    )
    assert fake_telegram.count("getFile") == downloads
    assert [row[0] for row in documents(sql)] == [1]


@pytest.mark.scenario(
    "Бот: в обработке уже 200 документов",
    "Бот отвечает отказом и не скачивает файл",
    prd="7.10",
)
def test_a_full_queue_is_told_without_downloading_the_file(
    client: TestClient, fake_telegram, telegram_bot, sql
):
    ((owner,),) = sql("SELECT id FROM users")
    sql(
        "INSERT INTO documents (user_id, type, status, source) "
        "SELECT %s, 'unknown', 'uploaded', 'web' FROM generate_series(1, 200)",
        (owner,),
    )

    fake_telegram.photo(jpeg(70, 48))
    telegram_bot.poll_once()

    assert fake_telegram.texts() == [limits.IN_PROGRESS_TEXT]
    assert fake_telegram.count("getFile") == 0
