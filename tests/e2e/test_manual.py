"""Ручной ввод документа (задача 5.3, PRD §6.13): та же форма без изображения."""

import re

from playwright.sync_api import Page, expect

from amounts import bin_is_valid
from e2e.helpers import field

VALID_BIN = next(
    candidate
    for candidate in (f"18094001234{digit}" for digit in range(10))
    if bin_is_valid(candidate)
)


def open_manual(page: Page, doc_type: str = "receipt") -> None:
    page.goto(f"/ui/#/manual/{doc_type}")
    page.get_by_role("heading", level=1).wait_for()


def fill_clean_receipt(page: Page, total: str = "1 280,00") -> None:
    field(page, "Продавец").fill("ТОО Ромашка")
    field(page, "БИН/ИИН продавца").fill(VALID_BIN)
    field(page, "Номер чека").fill("0500")
    field(page, "Дата и время").fill("2026-11-14T18:32")
    field(page, "Итог").fill(total)
    page.get_by_label("Название, строка 1").fill("Молоко")
    page.get_by_label("Количество, строка 1").fill("2")
    page.get_by_label("Цена, строка 1").fill("640")
    page.get_by_label("Сумма, строка 1").fill("1280")


def button(page: Page, name: str):
    return page.get_by_role("button", name=name, exact=True)


def test_upload_screen_leads_to_manual_entry(signed_in_page: Page):
    signed_in_page.goto("/ui/#/upload")
    signed_in_page.get_by_role("link", name="Ввести чек вручную").click()

    expect(signed_in_page.get_by_role("heading", level=1)).to_have_text("Новый чек")
    expect(signed_in_page.get_by_label("Итог")).to_be_visible()
    # Изображения у ручного документа нет.
    expect(signed_in_page.get_by_role("separator")).to_have_count(0)


def test_save_and_confirm_creates_a_verified_document(signed_in_page: Page, sql):
    open_manual(signed_in_page)
    fill_clean_receipt(signed_in_page)

    button(signed_in_page, "Сохранить и подтвердить").click()

    expect(signed_in_page.get_by_role("heading", level=1)).to_have_text("Чек № 0500")
    expect(
        signed_in_page.locator(".ui-doc-title .ui-badge").filter(has_text="Проверен")
    ).to_be_visible()
    status, source = sql("SELECT status, source FROM documents")[0]
    assert (status, source) == ("verified", "manual")
    assert re.search(r"#/documents/\d+$", signed_in_page.url)


def test_save_creates_a_document_that_waits_for_review(signed_in_page: Page, sql):
    open_manual(signed_in_page)
    fill_clean_receipt(signed_in_page)

    button(signed_in_page, "Сохранить").click()

    expect(
        signed_in_page.locator(".ui-doc-title .ui-badge").filter(
            has_text="Требует проверки"
        )
    ).to_be_visible()
    assert sql("SELECT status FROM documents")[0][0] == "needs_review"
    # Теперь это обычная карточка: правка сохраняется сама.
    field(signed_in_page, "Номер чека").fill("0501")
    field(signed_in_page, "Номер чека").press("Tab")
    signed_in_page.get_by_text("Сохранено", exact=True).wait_for()


def test_confirm_with_warnings_asks_and_then_creates_the_document(
    signed_in_page: Page, sql
):
    open_manual(signed_in_page)
    fill_clean_receipt(signed_in_page, total="9 999,00")  # итог не равен сумме строк

    button(signed_in_page, "Сохранить и подтвердить").click()
    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("heading", name="Подтвердить с замечаниями?").wait_for()
    expect(dialog.get_by_text("Сумма строк")).to_be_visible()
    assert (
        sql("SELECT count(*) FROM documents")[0][0] == 0
    )  # пока не принято, ничего не создано
    dialog.get_by_role("button", name="Подтвердить с замечаниями").click()

    expect(
        signed_in_page.locator(".ui-doc-title .ui-badge").filter(has_text="Проверен")
    ).to_be_visible()
    assert sql("SELECT status FROM documents")[0][0] == "verified"


def test_missing_required_fields_are_marked_and_nothing_is_created(
    signed_in_page: Page, sql
):
    open_manual(signed_in_page)
    field(signed_in_page, "Продавец").fill("ТОО Ромашка")

    button(signed_in_page, "Сохранить и подтвердить").click()

    signed_in_page.get_by_text("Поле обязательно для подтверждения: Итог").wait_for()
    signed_in_page.get_by_text(
        "Поле обязательно для подтверждения: Дата и время"
    ).wait_for()
    assert sql("SELECT count(*) FROM documents")[0][0] == 0


def test_invalid_number_is_marked_without_sending(signed_in_page: Page):
    open_manual(signed_in_page)
    sent: list[str] = []
    signed_in_page.on(
        "request", lambda r: sent.append(r.method) if r.method == "POST" else None
    )

    field(signed_in_page, "Итог").fill("abc")
    button(signed_in_page, "Сохранить").click()

    signed_in_page.get_by_text("Введите число, например 1 234,56").wait_for()
    assert sent == []


def test_server_validation_message_is_shown_under_the_field(signed_in_page: Page, sql):
    open_manual(signed_in_page)

    field(signed_in_page, "БИН/ИИН продавца").fill("123")
    button(signed_in_page, "Сохранить").click()

    signed_in_page.get_by_text("БИН/ИИН должен состоять из 12 цифр").wait_for()
    assert sql("SELECT count(*) FROM documents")[0][0] == 0


def test_z2_form_has_its_groups_and_columns(signed_in_page: Page):
    open_manual(signed_in_page, "z2")

    expect(signed_in_page.get_by_role("heading", level=1)).to_have_text(
        "Новая накладная З-2"
    )
    for group in ("Участники", "Итого", "Подписи", "Доверенность"):
        expect(signed_in_page.get_by_text(group, exact=True).first).to_be_visible()
    expect(
        signed_in_page.get_by_role("columnheader", name="Номенклатурный номер")
    ).to_be_visible()


def test_leaving_a_filled_form_asks_for_confirmation(signed_in_page: Page):
    open_manual(signed_in_page)
    field(signed_in_page, "Продавец").fill("ТОО Ромашка")
    field(signed_in_page, "Продавец").press("Tab")

    signed_in_page.get_by_role("link", name="Реестр").click()
    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("heading", name="Уйти без сохранения?").wait_for()
    dialog.get_by_role("button", name="Остаться").click()

    expect(signed_in_page.get_by_role("heading", level=1)).to_have_text("Новый чек")
    expect(field(signed_in_page, "Продавец")).to_have_value("ТОО Ромашка")
    # Адрес возвращается сразу после закрытия окна, но не мгновенно.
    expect(signed_in_page).to_have_url(re.compile(r"#/manual/receipt$"))

    signed_in_page.get_by_role("link", name="Реестр").click()
    signed_in_page.get_by_role("dialog").get_by_role("button", name="Уйти").click()
    signed_in_page.get_by_role("heading", name="Реестр документов").wait_for()


def test_an_untouched_form_is_left_without_questions(signed_in_page: Page):
    open_manual(signed_in_page)

    signed_in_page.get_by_role("link", name="Реестр").click()

    signed_in_page.get_by_role("heading", name="Реестр документов").wait_for()
    expect(signed_in_page.get_by_role("dialog")).to_have_count(0)
