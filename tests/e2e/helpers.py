"""Помощники браузерных тестов карточки документа."""

import re

from playwright.sync_api import Page, expect


def open_card(page: Page, document: dict) -> None:
    page.goto(f"/ui/#/documents/{document['id']}")
    page.get_by_role("heading", level=1).wait_for()


def field(page: Page, label: str):
    return page.get_by_label(re.compile(f"^{label}"))


def saved(page: Page) -> None:
    expect(page.get_by_text("Сохранено", exact=True)).to_be_visible()


def stored(client, document: dict) -> dict:
    return client.get(f"/documents/{document['id']}").json()
