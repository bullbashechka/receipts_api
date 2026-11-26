"""Экран «Telegram» (задача 6.10, PRD §6.2): подключить, увидеть привязку, отключить."""

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, expect

import deps
import linking
from deps import pool
from telegram import TelegramClient


def open_telegram(page: Page) -> None:
    page.goto("/ui/#/telegram")
    page.get_by_role("heading", name="Telegram", level=1).wait_for()


def connect(page: Page):
    page.get_by_role("button", name="Подключить Telegram").click()
    return page.get_by_role("link", name="Открыть Telegram")


def redeem(deep_link: str, username: str = "nurlan") -> None:
    """То, что делает бот, когда пользователь нажал «Старт» по ссылке."""
    code = parse_qs(urlsplit(deep_link).query)["start"][0]
    with pool.connection() as conn:
        result = linking.redeem_code(
            conn, code=code, telegram_user_id=500, chat_id=500, username=username
        )
    assert result.outcome == "linked"


def test_the_menu_opens_the_screen_with_a_link_a_qr_code_and_a_countdown(
    signed_in_page: Page,
):
    signed_in_page.goto("/ui/#/documents")
    signed_in_page.get_by_role("link", name="Telegram").click()

    link = connect(signed_in_page)

    expect(link).to_have_attribute(
        "href", re.compile(r"^https://t\.me/receipts_test_bot\?start=.{32}$")
    )
    expect(link).to_have_attribute("target", "_blank")
    qr = signed_in_page.get_by_role("img", name="QR-код ссылки на бота")
    expect(qr).to_be_visible()
    # Картинка действительно нарисовалась, а не только вставлена в страницу.
    assert qr.evaluate("image => image.complete && image.naturalWidth > 0")
    expect(
        signed_in_page.get_by_text(re.compile(r"действует ещё 1[45]:\d\d"))
    ).to_be_visible()


def test_the_screen_updates_itself_after_linking(signed_in_page: Page):
    open_telegram(signed_in_page)
    deep_link = connect(signed_in_page).get_attribute("href")
    assert deep_link is not None

    redeem(deep_link)

    expect(signed_in_page.get_by_text("Telegram подключён").first).to_be_visible()
    expect(signed_in_page.get_by_text("@nurlan")).to_be_visible()
    expect(
        signed_in_page.get_by_role("button", name="Отключить Telegram")
    ).to_be_visible()


def test_disconnecting_asks_first_and_then_unlinks(signed_in_page: Page, sql):
    open_telegram(signed_in_page)
    redeem(connect(signed_in_page).get_attribute("href"))
    disconnect = signed_in_page.get_by_role("button", name="Отключить Telegram")
    disconnect.click()
    dialog = signed_in_page.get_by_role("dialog")
    expect(dialog).to_contain_text("Отключить Telegram?")

    dialog.get_by_role("button", name="Отмена").click()
    assert sql("SELECT count(*) FROM telegram_links") == [(1,)]

    disconnect.click()
    signed_in_page.get_by_role("dialog").get_by_role(
        "button", name="Отключить", exact=True
    ).click()

    expect(
        signed_in_page.get_by_role("button", name="Подключить Telegram")
    ).to_be_visible()
    assert sql("SELECT count(*) FROM telegram_links") == [(0,)]


def test_an_expired_link_offers_a_new_one(signed_in_page: Page, monkeypatch):
    monkeypatch.setattr(linking, "CODE_LIFETIME_MINUTES", 0)
    open_telegram(signed_in_page)

    signed_in_page.get_by_role("button", name="Подключить Telegram").click()

    expect(signed_in_page.get_by_text("Ссылка устарела")).to_be_visible()
    expect(signed_in_page.get_by_role("link", name="Открыть Telegram")).to_have_count(0)
    expect(
        signed_in_page.get_by_role("button", name="Получить новую ссылку")
    ).to_be_visible()


def test_without_a_bot_there_is_nothing_to_connect(signed_in_page: Page, monkeypatch):
    monkeypatch.setattr(
        deps, "telegram_client", TelegramClient(token="", base_url="https://t.test")
    )

    open_telegram(signed_in_page)

    expect(signed_in_page.get_by_text("Telegram-бот не настроен")).to_be_visible()
    expect(
        signed_in_page.get_by_role("button", name="Подключить Telegram")
    ).to_have_count(0)


@pytest.mark.parametrize("width", [390, 820])
def test_the_screen_fits_a_narrow_window(signed_in_page: Page, width):
    signed_in_page.set_viewport_size({"width": width, "height": 800})
    open_telegram(signed_in_page)
    connect(signed_in_page).wait_for()

    sizes = signed_in_page.evaluate(
        "[document.documentElement.scrollWidth, window.innerWidth]"
    )
    assert sizes[0] <= sizes[1], sizes
