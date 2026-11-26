"""Узкое окно (PRD §6.18): одна колонка, страница не уезжает вбок."""

import pytest
from playwright.sync_api import Page, expect

SCREENS = [
    pytest.param("#/documents", id="registry"),
    pytest.param("#/upload", id="upload"),
    pytest.param("#/stats", id="stats"),
    pytest.param("#/manual/z2", id="manual_z2"),
]


@pytest.mark.parametrize("width", [390, 820])
@pytest.mark.parametrize("hash_", SCREENS)
def test_screens_do_not_overflow_a_narrow_window(signed_in_page: Page, hash_, width):
    signed_in_page.set_viewport_size({"width": width, "height": 800})

    signed_in_page.goto(f"/ui/{hash_}")
    signed_in_page.get_by_role("heading", level=1).wait_for()

    sizes = signed_in_page.evaluate(
        "[document.documentElement.scrollWidth, window.innerWidth]"
    )
    assert sizes[0] <= sizes[1], sizes


def test_card_stacks_the_image_above_the_fields(
    signed_in_page: Page, upload_document, process_jobs, sql
):
    document_id = upload_document()
    process_jobs()
    sql("UPDATE documents SET type = 'receipt' WHERE id = %s", (document_id,))
    signed_in_page.set_viewport_size({"width": 820, "height": 800})

    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    viewer = signed_in_page.get_by_label("Изображение документа")
    viewer.wait_for()

    image = viewer.bounding_box()
    title = signed_in_page.get_by_role("heading", level=1).bounding_box()
    assert image is not None and title is not None
    assert title["y"] >= image["y"] + image["height"] - 1  # поля под изображением
    # Меню стало строкой над содержимым, а не колонкой слева.
    menu = signed_in_page.get_by_role("link", name="Загрузка").bounding_box()
    assert menu is not None and menu["y"] < image["y"]
    expect(signed_in_page.get_by_role("separator")).to_be_hidden()
