"""Вкладки «Текст OCR» и «История» карточки (задача 5.5, PRD §6.11)."""

import json

from playwright.sync_api import Page, expect

from e2e.helpers import field, open_card, saved

OCR_TEXT = "ТОО Ромашка\nМолоко  1 280,00\nИТОГО 1 280,00"


def cell(value, source="ocr_llm"):
    return {"value": value, "confidence": 0.9, "source": source}


def recognized_receipt(upload_document, process_jobs, fake_luna6, sql) -> int:
    """Загруженный документ с текстом OCR и извлечёнными полями чека."""
    fake_luna6.say(OCR_TEXT)
    document_id = upload_document()
    process_jobs()
    sql(
        "UPDATE documents SET type = 'receipt', fields = %s WHERE id = %s",
        (
            json.dumps({"total": cell("1280.00"), "seller_name": cell("ТОО Ромашка")}),
            document_id,
        ),
    )
    return document_id


def test_focusing_a_field_highlights_its_value_in_the_ocr_text(
    signed_in_page: Page, upload_document, process_jobs, fake_luna6, sql
):
    document_id = recognized_receipt(upload_document, process_jobs, fake_luna6, sql)
    open_card(signed_in_page, {"id": document_id})

    field(signed_in_page, "Итог").focus()
    signed_in_page.get_by_role("tab", name="Текст OCR").click()

    marks = signed_in_page.locator(".ui-ocr mark")
    expect(marks).to_have_count(2)
    expect(marks.first).to_have_text("1 280,00")
    expect(
        signed_in_page.get_by_text("Поле «Итог»: найдено в тексте 2 раза")
    ).to_be_visible()

    signed_in_page.get_by_role("tab", name="Поля").click()
    field(signed_in_page, "Продавец").focus()
    signed_in_page.get_by_role("tab", name="Текст OCR").click()

    expect(marks).to_have_count(1)
    expect(marks.first).to_have_text("ТОО Ромашка")


def test_a_value_that_is_not_in_the_text_is_reported_as_not_found(
    signed_in_page: Page, upload_document, process_jobs, fake_luna6, sql
):
    document_id = recognized_receipt(upload_document, process_jobs, fake_luna6, sql)
    open_card(signed_in_page, {"id": document_id})

    field(signed_in_page, "Номер чека").fill("777")
    field(signed_in_page, "Номер чека").press("Tab")
    saved(signed_in_page)
    field(signed_in_page, "Номер чека").focus()
    signed_in_page.get_by_role("tab", name="Текст OCR").click()

    expect(signed_in_page.locator(".ui-ocr mark")).to_have_count(0)
    expect(
        signed_in_page.get_by_text("Поле «Номер чека»: значение не найдено в тексте")
    ).to_be_visible()


def test_history_shows_who_changed_what_and_from_which_value(
    signed_in_page: Page, receipt
):
    open_card(signed_in_page, receipt)
    field(signed_in_page, "Итог").fill("5 754,80")
    field(signed_in_page, "Итог").press("Tab")
    saved(signed_in_page)

    signed_in_page.get_by_role("tab", name="История").click()

    entry = signed_in_page.locator(".ui-history-item").filter(has_text="Изменено поле")
    expect(entry).to_contain_text("Итог")
    expect(entry).to_contain_text("10989.80")
    expect(entry).to_contain_text("5754.80")
    expect(
        signed_in_page.locator(".ui-history-item").filter(has_text="Документ создан")
    ).to_be_visible()
