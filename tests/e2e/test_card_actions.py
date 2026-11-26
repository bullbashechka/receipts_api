"""Действия в карточке (задача 5.5, PRD §6.10-§6.12): подтверждение, замечания, повторное
распознавание, смена типа, QR, удаление, Excel."""

import json
import re

import pytest
from playwright.sync_api import Page, expect

from amounts import bin_is_valid
from e2e.helpers import field, open_card, saved, stored

VALID_BIN = next(
    candidate
    for candidate in (f"18094001234{digit}" for digit in range(10))
    if bin_is_valid(candidate)
)


@pytest.fixture
def clean_receipt(make_document) -> dict:
    """Чек без замечаний: сумма строк сходится с итогом, БИН с верным контрольным разрядом."""
    return make_document(
        "receipt",
        {
            "receipt_number": "0500",
            "seller_name": "ТОО Ромашка",
            "seller_bin": VALID_BIN,
            "issued_at": "2026-11-14T18:32:00",
            "total": "1280",
        },
        [{"name": "Молоко", "quantity": "2", "price": "640", "amount": "1280"}],
    )


def button(page: Page, name: str):
    return page.get_by_role("button", name=name, exact=True)


def status_badge(page: Page, name: str):
    return page.locator(".ui-doc-title .ui-badge").filter(has_text=name)


# ---------------------------------------------------------------- подтверждение


def test_clean_document_is_confirmed_in_one_click(signed_in_page: Page, clean_receipt):
    open_card(signed_in_page, clean_receipt)

    button(signed_in_page, "Подтвердить").click()

    signed_in_page.get_by_text("Документ подтверждён", exact=True).wait_for()
    expect(status_badge(signed_in_page, "Проверен")).to_be_visible()
    expect(field(signed_in_page, "Итог")).to_have_attribute("readonly", "")
    expect(button(signed_in_page, "Снять подтверждение")).to_be_visible()
    expect(button(signed_in_page, "Скачать Excel")).to_be_enabled()
    expect(button(signed_in_page, "Подтвердить")).to_have_count(0)


def test_document_with_failed_checks_asks_to_accept_them(
    signed_in_page: Page, client, receipt
):
    open_card(signed_in_page, receipt)

    button(signed_in_page, "Подтвердить").click()
    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("heading", name="Подтвердить с замечаниями?").wait_for()
    expect(dialog.get_by_text("Сумма строк")).to_be_visible()
    expect(dialog.get_by_text("Контрольный разряд БИН/ИИН")).to_be_visible()
    # Пока замечания не приняты, документ остаётся на проверке.
    assert stored(client, receipt)["status"] == "needs_review"
    dialog.get_by_role("button", name="Подтвердить с замечаниями").click()

    expect(status_badge(signed_in_page, "Проверен")).to_be_visible()
    confirmed = [
        entry
        for entry in client.get(f"/documents/{receipt['id']}/audit").json()
        if entry["action"] == "confirmed"
    ]
    # В журнале остаются принятые замечания: кто и что подтвердил вопреки проверкам.
    accepted = {
        item["code"] for item in confirmed[0]["details"]["acknowledged_warnings"]
    }
    assert accepted == {"LINES_TOTAL", "BIN_CHECKSUM"}


def test_declining_the_warnings_dialog_keeps_the_document_on_review(
    signed_in_page: Page, client, receipt
):
    open_card(signed_in_page, receipt)

    button(signed_in_page, "Подтвердить").click()
    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("button", name="Отмена").click()

    expect(signed_in_page.get_by_role("dialog")).to_have_count(0)
    expect(status_badge(signed_in_page, "Требует проверки")).to_be_visible()
    assert stored(client, receipt)["status"] == "needs_review"


def test_confirm_marks_missing_required_fields(signed_in_page: Page, make_document):
    document = make_document("receipt", {"seller_name": "ТОО Ромашка"}, [])
    open_card(signed_in_page, document)

    button(signed_in_page, "Подтвердить").click()

    signed_in_page.get_by_text("Поле обязательно для подтверждения: Итог").wait_for()
    signed_in_page.get_by_text(
        "Поле обязательно для подтверждения: Дата и время"
    ).wait_for()
    expect(status_badge(signed_in_page, "Требует проверки")).to_be_visible()


def test_confirm_waits_for_the_edit_that_was_just_made(
    signed_in_page: Page, client, receipt
):
    open_card(signed_in_page, receipt)

    # Правка внесена, но из поля не вышли: щелчок по «Подтвердить» сам её сохранит первой.
    field(signed_in_page, "Итог").fill("5 754,80")
    button(signed_in_page, "Подтвердить").click()

    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("heading", name="Подтвердить с замечаниями?").wait_for()
    expect(dialog.get_by_text("Сумма строк")).to_have_count(0)  # итог уже исправлен
    expect(dialog.get_by_text("Контрольный разряд БИН/ИИН")).to_be_visible()
    assert stored(client, receipt)["fields"]["total"]["value"] == "5754.80"


def test_unconfirm_returns_the_document_to_review(signed_in_page: Page, clean_receipt):
    open_card(signed_in_page, clean_receipt)
    button(signed_in_page, "Подтвердить").click()
    expect(status_badge(signed_in_page, "Проверен")).to_be_visible()

    button(signed_in_page, "Снять подтверждение").click()

    expect(status_badge(signed_in_page, "Требует проверки")).to_be_visible()
    expect(field(signed_in_page, "Итог")).not_to_have_attribute("readonly", "")
    expect(button(signed_in_page, "Подтвердить")).to_be_visible()


# ---------------------------------------------------------------- Excel и удаление


def test_excel_is_available_only_for_a_verified_document(
    signed_in_page: Page, clean_receipt
):
    open_card(signed_in_page, clean_receipt)
    expect(button(signed_in_page, "Скачать Excel")).to_be_disabled()

    button(signed_in_page, "Подтвердить").click()
    expect(button(signed_in_page, "Скачать Excel")).to_be_enabled()
    with signed_in_page.expect_download() as download:
        button(signed_in_page, "Скачать Excel").click()

    assert download.value.suggested_filename.endswith(".xlsx")


def test_delete_asks_for_confirmation_and_returns_to_the_registry(
    signed_in_page: Page, sql, clean_receipt
):
    open_card(signed_in_page, clean_receipt)

    button(signed_in_page, "Удалить").click()
    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("heading", name="Удалить документ?").wait_for()
    dialog.get_by_role("button", name="Отмена").click()
    assert sql("SELECT count(*) FROM documents")[0][0] == 1

    button(signed_in_page, "Удалить").click()
    signed_in_page.get_by_role("dialog").get_by_role("button", name="Удалить").click()

    signed_in_page.get_by_role("heading", name="Реестр документов").wait_for()
    assert sql("SELECT count(*) FROM documents")[0][0] == 0


# ---------------------------------------------------------------- распознать заново, тип, вручную


def test_reprocess_says_how_many_edits_are_kept(signed_in_page: Page, sql, receipt):
    sql("UPDATE documents SET source = 'web', file_format = 'jpg', file_name = 'a.jpg'")
    open_card(signed_in_page, receipt)

    button(signed_in_page, "Распознать заново").click()
    dialog = signed_in_page.get_by_role("dialog")
    expect(dialog).to_contain_text("Ваши правки (7) сохранятся")
    dialog.get_by_role("button", name="Распознать заново").click()

    signed_in_page.get_by_text("Документ распознаётся").wait_for()
    assert sql("SELECT status FROM documents")[0][0] == "uploaded"


def test_reprocess_counts_edited_lines_too(signed_in_page: Page, sql, receipt):
    sql("UPDATE documents SET source = 'web', file_format = 'jpg', file_name = 'a.jpg'")
    open_card(signed_in_page, receipt)
    signed_in_page.get_by_label("Название, строка 1").fill("Иначе")
    signed_in_page.get_by_label("Название, строка 1").press("Tab")
    saved(signed_in_page)

    button(signed_in_page, "Распознать заново").click()

    expect(signed_in_page.get_by_role("dialog")).to_contain_text("и строки")


def test_unknown_type_offers_a_choice_and_the_chosen_type_is_recognized(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document()
    process_jobs()
    open_card(signed_in_page, {"id": document_id})
    signed_in_page.get_by_text("Тип документа не определён").first.wait_for()
    expect(button(signed_in_page, "Подтвердить")).to_be_disabled()

    signed_in_page.get_by_role("button", name="Чек", exact=True).click()
    signed_in_page.get_by_text("Документ распознаётся").wait_for()
    process_jobs()

    field(signed_in_page, "Итог").wait_for(timeout=10_000)
    expect(signed_in_page.get_by_role("heading", level=1)).to_contain_text("Чек")


def test_changing_the_type_warns_and_replaces_the_values(
    signed_in_page: Page, sql, receipt
):
    open_card(signed_in_page, receipt)

    button(signed_in_page, "Сменить тип").click()
    dialog = signed_in_page.get_by_role("dialog")
    expect(dialog).to_contain_text("Значения прежнего типа будут заменены")
    expect(dialog.get_by_role("button", name="Чек", exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="Накладная З-2").click()

    field(signed_in_page, "Номер документа").wait_for()
    assert sql("SELECT type FROM documents")[0][0] == "z2"


def test_failed_document_shows_the_reason_and_can_be_filled_manually(
    signed_in_page: Page, insert_document, sql
):
    document_id = insert_document(
        status="failed",
        file_format="jpg",
        file_name="a.jpg",
        last_error="Файл повреждён",
    )
    open_card(signed_in_page, {"id": document_id})

    signed_in_page.get_by_text("Файл повреждён").first.wait_for()
    expect(button(signed_in_page, "Распознать заново")).to_be_visible()
    button(signed_in_page, "Заполнить вручную").click()

    expect(status_badge(signed_in_page, "Требует проверки")).to_be_visible()
    signed_in_page.get_by_text("Тип документа не определён").first.wait_for()


# ---------------------------------------------------------------- QR, строки не извлечены


def test_qr_block_and_taking_the_value_from_the_qr_code(
    signed_in_page: Page, client, receipt, sql
):
    sql(
        "UPDATE documents SET recognition = %s WHERE id = %s",
        (
            json.dumps(
                {
                    "qr": {
                        "status": "read",
                        "data": {"total": "5754.80", "fiscal_sign": "123456"},
                        "replaced": {},
                    }
                }
            ),
            receipt["id"],
        ),
    )
    open_card(signed_in_page, receipt)

    signed_in_page.get_by_text("QR-код ОФД прочитан").wait_for()
    total = signed_in_page.locator(".ui-field").filter(has_text="Итог")
    expect(total.get_by_text("В QR-коде:")).to_contain_text("5 754,80")
    total.get_by_role("button", name="Взять из QR").click()

    saved(signed_in_page)
    expect(field(signed_in_page, "Итог")).to_have_value("5 754,80")
    expect(total.get_by_role("button", name="Взять из QR")).to_have_count(0)
    assert stored(client, receipt)["fields"]["total"]["value"] == "5754.80"


def test_missing_lines_are_pointed_out(signed_in_page: Page, make_document):
    document = make_document(
        "receipt", {"total": "100", "issued_at": "2026-11-14T10:00:00"}, []
    )
    open_card(signed_in_page, document)

    signed_in_page.get_by_text("Строки не извлечены").wait_for()
    assert re.search(r"Добавить строку", signed_in_page.content())


# ---------------------------------------------------------------- присоединение листа


@pytest.fixture
def sheet_pair(upload_document, process_jobs, sql) -> tuple[int, int]:
    """Накладная и её второй лист, снятый отдельно: у листа нет ни типа, ни номера."""
    first = upload_document()
    second = upload_document()
    process_jobs()
    sql("UPDATE documents SET type = 'z2', doc_number = '17' WHERE id = %s", (first,))
    return first, second


def test_a_second_sheet_is_attached_from_its_notice(
    signed_in_page: Page, client, sheet_pair
):
    first, second = sheet_pair
    signed_in_page.goto("/ui/#/documents")
    expect(
        signed_in_page.get_by_text(f"Похоже на лист документа № {first}")
    ).to_be_visible()

    open_card(signed_in_page, {"id": second})
    notice = signed_in_page.locator(".ui-banner").filter(
        has_text="Похоже, это продолжение"
    )
    expect(notice).to_contain_text(f"документа № {first}")
    notice.get_by_role("button", name=f"Присоединить к № {first}").click()

    signed_in_page.wait_for_url(re.compile(f"#/documents/{first}$"))
    expect(signed_in_page.get_by_text("Лист присоединён", exact=False)).to_be_visible()
    assert client.get(f"/documents/{second}").status_code == 404
    assert client.get(f"/documents/{first}").json()["status"] == "uploaded"


def test_a_document_is_attached_to_a_number_typed_in_the_dialog(
    signed_in_page: Page, client, sheet_pair
):
    first, second = sheet_pair
    open_card(signed_in_page, {"id": second})

    button(signed_in_page, "Присоединить к документу…").click()
    dialog = signed_in_page.get_by_role("dialog")
    number = dialog.get_by_label("Номер документа")
    expect(number).to_have_value(str(first))
    number.fill(str(first))
    number.press("Enter")

    signed_in_page.wait_for_url(re.compile(f"#/documents/{first}$"))
    assert client.get(f"/documents/{second}").status_code == 404
