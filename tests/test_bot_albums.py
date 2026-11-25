"""Альбомы в боте (PRD §6.2, §7.2): один ответ на группу, без дублей после перезапуска."""

import re
from dataclasses import replace

import psycopg
import pytest
from fakes import FakeTelegram
from fastapi.testclient import TestClient
from make_files import jpeg, png
from test_bot import UNLINKED_TEXT, Clock, link

import bot
import limits

FORMATS = "Допустимые форматы: JPG, PNG, HEIC или PDF до 10 МБ"
FOUR_ACCEPTED = "Документы приняты (4), распознаю…"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def telegram_bot(
    client: TestClient, fake_telegram: FakeTelegram, clock: Clock
) -> bot.Bot:
    runner = new_bot(clock)
    link(client, fake_telegram, runner)
    return runner


def new_bot(clock: Clock) -> bot.Bot:
    return bot.Bot(clock=clock, sleep=lambda seconds: None)


def album(fake: FakeTelegram, count: int, group: str = "g1") -> list[dict]:
    return [fake.photo(jpeg(64 + n, 48), media_group_id=group) for n in range(count)]


def run_out(telegram_bot: bot.Bot, clock: Clock) -> None:
    """Получает обновления, ждёт окончания сбора альбома и обрабатывает его."""
    telegram_bot.poll_once()
    clock.advance(2.1)
    telegram_bot.poll_once()


def document_count(sql) -> int:
    return sql("SELECT count(*) FROM documents")[0][0]


def offsets(fake: FakeTelegram) -> list[int | None]:
    return [body.get("offset") for name, body in fake.calls if name == "getUpdates"]


def test_an_album_gives_a_document_per_file_and_one_reply(
    fake_telegram, telegram_bot, clock, sql, process_jobs
):
    updates = album(fake_telegram, 4)

    run_out(telegram_bot, clock)

    assert document_count(sql) == 4
    (reply,) = fake_telegram.sent
    assert reply.text == FOUR_ACCEPTED
    assert reply.reply_to == updates[0]["message"]["message_id"]
    assert process_jobs() == 4


def test_an_album_waits_two_seconds_for_all_its_files(
    fake_telegram, telegram_bot, clock, sql
):
    album(fake_telegram, 2)

    telegram_bot.poll_once()
    clock.advance(1.9)
    telegram_bot.poll_once()

    assert document_count(sql) == 0
    assert fake_telegram.sent == []

    # Третий файл пришёл позже, но в пределах двух секунд.
    fake_telegram.photo(jpeg(90, 90), media_group_id="g1")
    clock.advance(0.2)
    telegram_bot.poll_once()

    assert document_count(sql) == 3
    assert fake_telegram.texts() == ["Документы приняты (3), распознаю…"]


def test_ten_files_are_taken_without_waiting(fake_telegram, telegram_bot, sql):
    album(fake_telegram, 10)

    telegram_bot.poll_once()

    assert document_count(sql) == 10
    assert fake_telegram.texts() == ["Документы приняты (10), распознаю…"]


def test_the_reply_lists_duplicates_and_refused_files(
    fake_telegram, telegram_bot, clock, sql
):
    same = png(80, 80)
    fake_telegram.file(same, name="check.png", media_group_id="g")
    fake_telegram.photo(same, media_group_id="g")
    fake_telegram.file(b"text", name="notes.txt", media_group_id="g")
    fake_telegram.file(b"x", name="big.pdf", size=11 * 1024 * 1024, media_group_id="g")

    run_out(telegram_bot, clock)

    assert document_count(sql) == 1
    ((document_id,),) = sql("SELECT id FROM documents")
    (text,) = fake_telegram.texts()
    assert text == (
        "Документы приняты (1), распознаю…\n\n"
        "Уже загружены:\n"
        f"• Фото 2: http://localhost:8000/ui/#/documents/{document_id}\n\n"
        "Не приняты:\n"
        "• notes.txt: Неподдерживаемый формат файла\n"
        "• big.pdf: Файл больше 10 МБ\n\n"
        f"{FORMATS}"
    )


def test_an_album_with_nothing_new_says_so(fake_telegram, telegram_bot, clock, sql):
    fake_telegram.file(b"text", name="a.txt", media_group_id="g")
    fake_telegram.file(b"text", name="b.txt", media_group_id="g")

    run_out(telegram_bot, clock)

    (text,) = fake_telegram.texts()
    assert text.startswith("Новые документы не приняты.\n\nНе приняты:\n• a.txt")


def test_other_messages_are_answered_while_an_album_is_collected(
    fake_telegram, telegram_bot, clock, sql
):
    updates = album(fake_telegram, 2)
    other = fake_telegram.message("/help")

    telegram_bot.poll_once()
    telegram_bot.poll_once()

    assert len(fake_telegram.sent) == 1
    assert document_count(sql) == 0
    # Пока альбом копится, смещение держится на его первом сообщении: Telegram не должен
    # считать эти обновления полученными.
    assert offsets(fake_telegram)[-1] == updates[0]["update_id"]

    clock.advance(2.1)
    telegram_bot.poll_once()
    telegram_bot.poll_once()

    assert offsets(fake_telegram)[-1] == other["update_id"] + 1
    assert fake_telegram.texts()[1:] == ["Документы приняты (2), распознаю…"]


def test_a_pending_album_does_not_make_the_bot_spin(
    client: TestClient, fake_telegram, clock
):
    pauses: list[float] = []
    runner = bot.Bot(clock=clock, sleep=pauses.append)
    link(client, fake_telegram, runner)
    album(fake_telegram, 2)
    # Обработанное сообщение после альбома Telegram присылает снова, пока тот копится.
    fake_telegram.message("/help")

    runner.poll_once()
    runner.poll_once()
    runner.poll_once()

    assert pauses == [bot.ALBUM_PAUSE, bot.ALBUM_PAUSE]


@pytest.mark.scenario(
    "Бот перезапущен, пока собирал альбом",
    "Ни один файл не потерян и не задвоен",
    prd="7.2",
)
def test_a_restart_while_collecting_loses_and_doubles_nothing(
    fake_telegram, telegram_bot, clock, sql
):
    album(fake_telegram, 4)
    telegram_bot.poll_once()

    run_out(new_bot(clock), clock)

    assert document_count(sql) == 4
    assert fake_telegram.texts() == [FOUR_ACCEPTED]


@pytest.mark.scenario(
    "Бот перезапущен в середине альбома",
    "Без дублей документов и ответов",
    prd="7.2",
)
def test_a_restart_in_the_middle_of_an_album_doubles_nothing(
    fake_telegram, telegram_bot, clock, sql, monkeypatch
):
    album(fake_telegram, 4)
    real = bot.accept_file
    calls: list[int] = []

    def dies_on_the_third(*args, **kwargs):
        calls.append(1)
        if len(calls) == 3:
            raise psycopg.OperationalError("база пропала")
        return real(*args, **kwargs)

    monkeypatch.setattr(bot, "accept_file", dies_on_the_third)
    with pytest.raises(psycopg.OperationalError):
        run_out(telegram_bot, clock)
    assert document_count(sql) == 2
    assert fake_telegram.sent == []

    run_out(new_bot(clock), clock)

    assert document_count(sql) == 4
    assert fake_telegram.texts() == [FOUR_ACCEPTED]


def test_the_same_bot_finishes_the_album_after_the_database_returns(
    fake_telegram, telegram_bot, clock, sql, monkeypatch
):
    album(fake_telegram, 3)
    real = bot.accept_file
    broken = [True]

    def flaky(*args, **kwargs):
        if broken.pop() if broken else False:
            raise psycopg.OperationalError("база пропала")
        return real(*args, **kwargs)

    monkeypatch.setattr(bot, "accept_file", flaky)
    with pytest.raises(psycopg.OperationalError):
        run_out(telegram_bot, clock)

    telegram_bot.poll_once()

    assert document_count(sql) == 3
    assert fake_telegram.texts() == ["Документы приняты (3), распознаю…"]


def test_a_file_that_breaks_the_handler_does_not_lose_the_album_reply(
    fake_telegram, telegram_bot, clock, sql, monkeypatch
):
    album(fake_telegram, 2)
    real = bot.accept_file
    calls: list[int] = []

    def explode_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("неожиданный сбой")
        return real(*args, **kwargs)

    monkeypatch.setattr(bot, "accept_file", explode_once)
    run_out(telegram_bot, clock)

    assert document_count(sql) == 1
    (text,) = fake_telegram.texts()
    assert text.startswith("Документы приняты (1), распознаю…")
    assert "• Фото 1: Не удалось обработать файл" in text


def test_a_file_that_always_breaks_the_handler_does_not_stall_the_bot(
    fake_telegram, telegram_bot, clock, sql, monkeypatch
):
    updates = album(fake_telegram, 2)

    def always_explodes(*args, **kwargs):
        raise ValueError("неожиданный сбой")

    monkeypatch.setattr(bot, "save_update_result", always_explodes)
    run_out(telegram_bot, clock)
    telegram_bot.poll_once()

    assert offsets(fake_telegram)[-1] == updates[-1]["update_id"] + 1
    assert sql("SELECT count(*) FROM telegram_updates") == [(3,)]


def test_an_unlinked_album_gets_one_instruction_and_downloads_nothing(
    fake_telegram, clock, sql
):
    album(fake_telegram, 3)

    run_out(new_bot(clock), clock)

    assert fake_telegram.texts() == [UNLINKED_TEXT]
    assert fake_telegram.count("getFile") == 0
    assert document_count(sql) == 0


@pytest.mark.scenario(
    "Бот: альбом не помещается в лимит загрузок",
    "Лишние файлы перечислены в общем ответе",
    prd="7.10",
)
def test_album_files_over_the_upload_limit_are_listed_in_the_one_reply(
    fake_telegram, telegram_bot, clock, sql, monkeypatch
):
    monkeypatch.setattr(limits, "UPLOADS", replace(limits.UPLOADS, max=2))
    album(fake_telegram, 3)

    run_out(telegram_bot, clock)

    (reply,) = fake_telegram.sent
    assert re.fullmatch(
        r"Документы приняты \(2\), распознаю…\n\nНе приняты:\n"
        r"• Фото 3: Превышен лимит загрузок, повторите через \d+ минут[уы]?",
        reply.text,
    ), reply.text
    assert document_count(sql) == 2
    assert fake_telegram.count("getFile") == 2
