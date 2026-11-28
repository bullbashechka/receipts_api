"""Карточка документа (задача 5.5, PRD §6.11): поля, подсветка, строки, автосохранение."""

import re

from make_files import jpeg, pdf
from playwright.sync_api import Page, expect

from e2e.helpers import field, open_card, saved, stored

# ---------------------------------------------------------------- просмотр полей


def test_card_shows_title_status_labels_and_formatted_values(
    signed_in_page: Page, receipt
):
    open_card(signed_in_page, receipt)

    expect(signed_in_page.get_by_role("heading", level=1)).to_have_text("Чек № 0412")
    signed_in_page.get_by_text("Требует проверки").first.wait_for()
    expect(field(signed_in_page, "Итог")).to_have_value("10 989,80")
    expect(field(signed_in_page, "Продавец")).to_have_value("ТОО «Әлем Маркет»")
    expect(field(signed_in_page, "Дата и время")).to_have_value("2026-11-14T18:32")
    expect(field(signed_in_page, "Способ оплаты")).to_have_value("card")


def test_manual_document_has_no_image_panel_and_no_ocr_tab(
    signed_in_page: Page, receipt
):
    open_card(signed_in_page, receipt)

    expect(signed_in_page.get_by_role("tab", name="Поля")).to_be_visible()
    expect(signed_in_page.get_by_role("tab", name="История")).to_be_visible()
    expect(signed_in_page.get_by_role("tab", name="Текст OCR")).to_have_count(0)
    expect(
        signed_in_page.get_by_role("img", name=re.compile("Страница"))
    ).to_have_count(0)


def test_uncertain_field_is_yellow_with_confidence_and_failed_check_is_red_with_its_text(
    signed_in_page: Page, receipt, sql
):
    sql(
        "UPDATE documents SET fields = jsonb_set(jsonb_set(fields, '{vat_total,confidence}', '0.64'),"
        " '{vat_total,source}', '\"ocr_llm\"') WHERE id = %s",
        (receipt["id"],),
    )

    open_card(signed_in_page, receipt)

    doubtful = signed_in_page.locator(".ui-field.is-doubt").filter(
        has_text="В том числе НДС"
    )
    expect(doubtful).to_be_visible()
    expect(doubtful.get_by_text("64%")).to_be_visible()
    failed = signed_in_page.locator(".ui-field.is-fail").filter(has_text="Итог")
    expect(failed.get_by_text("Сумма строк")).to_be_visible()


def test_qr_and_computed_values_are_marked(signed_in_page: Page, make_document, sql):
    document = make_document(
        "z2",
        {"org_name": "ТОО Дала", "doc_number": "117", "doc_date": "2026-11-12"},
        [
            {
                "name": "Бумага",
                "qty_released": "10",
                "price": "100",
                "amount_with_vat": "1000",
            }
        ],
    )
    sql(
        "UPDATE documents SET fields = jsonb_set(fields, '{doc_number,source}', '\"qr\"') WHERE id = %s",
        (document["id"],),
    )

    open_card(signed_in_page, document)

    qr = signed_in_page.locator(".ui-field").filter(has_text="Номер документа")
    expect(qr.get_by_text("QR", exact=True)).to_be_visible()
    computed = signed_in_page.locator(".ui-field").filter(has_text="Итого: отпущено")
    expect(computed.get_by_text("выч.")).to_be_visible()
    # Поля З-2 идут группами по форме.
    for group in ("Участники", "Итого", "Подписи"):
        expect(signed_in_page.get_by_text(group, exact=True).first).to_be_visible()


def test_card_of_an_uploaded_document_waits_for_recognition(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document()
    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    signed_in_page.get_by_text("Загружен").first.wait_for()
    expect(
        signed_in_page.get_by_text("Распознаётся", exact=False).first
    ).to_be_visible()

    process_jobs()

    # Опрос раз в 3 секунды: карточка сама показывает результат.
    expect(signed_in_page.get_by_text("Требует проверки").first).to_be_visible(
        timeout=10_000
    )


# ---------------------------------------------------------------- изображение


def test_viewer_shows_the_page_image_zooms_and_switches_variant(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document(content=jpeg(320, 240))
    process_jobs()
    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    image = signed_in_page.get_by_role("img", name="Страница 1")
    image.wait_for()
    assert image.evaluate("el => el.src").startswith("blob:")
    expect(signed_in_page.get_by_text("100%", exact=True)).to_be_visible()

    signed_in_page.get_by_role("button", name="Увеличить").click()
    expect(signed_in_page.get_by_text("125%", exact=True)).to_be_visible()

    requested: list[str] = []
    signed_in_page.on(
        "request", lambda r: requested.append(r.url) if "/image" in r.url else None
    )
    signed_in_page.get_by_role("button", name="Исходное").click()
    expect(signed_in_page.get_by_role("button", name="Исходное")).to_have_attribute(
        "aria-pressed", "true"
    )
    assert any("variant=original" in url for url in requested)


def test_dragging_the_zoomed_page_moves_it_instead_of_dragging_the_image(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document(content=jpeg(320, 240))
    process_jobs()
    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    image = signed_in_page.get_by_role("img", name="Страница 1")
    image.wait_for()
    image.evaluate("el => el.decode()")
    signed_in_page.get_by_role("button", name="Увеличить").click()
    expect(signed_in_page.get_by_text("125%", exact=True)).to_be_visible()
    before = image.bounding_box()
    assert before is not None
    x = before["x"] + before["width"] / 2
    y = before["y"] + before["height"] / 2

    signed_in_page.mouse.move(x, y)
    signed_in_page.mouse.down()
    signed_in_page.mouse.move(x + 80, y + 60, steps=8)
    signed_in_page.mouse.up()

    after = image.bounding_box()
    assert after is not None
    shift = (after["x"] - before["x"], after["y"] - before["y"])
    assert abs(shift[0] - 80) < 3 and abs(shift[1] - 60) < 3, shift
    # Браузер не начинает «взять картинку»: иначе он прервал бы перемещение листа.
    started = image.evaluate(
        "el => el.dispatchEvent("
        "new DragEvent('dragstart', {bubbles: true, cancelable: true}))"
    )
    assert not started


def test_dragging_from_the_viewer_background_does_not_select_the_card_text(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document(content=jpeg(320, 240))
    process_jobs()
    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    signed_in_page.get_by_role("img", name="Страница 1").wait_for()
    stage = signed_in_page.locator(".ui-viewer-stage").bounding_box()
    heading = signed_in_page.get_by_role("heading", level=1).bounding_box()
    assert stage is not None and heading is not None

    # Тянем за тёмный фон рядом с фото в сторону полей карточки.
    signed_in_page.mouse.move(stage["x"] + 10, stage["y"] + 10)
    signed_in_page.mouse.down()
    signed_in_page.mouse.move(
        heading["x"] + heading["width"], heading["y"] + 400, steps=10
    )
    signed_in_page.mouse.up()

    assert signed_in_page.evaluate("() => getSelection().toString()") == ""


def test_retry_button_loads_the_page_image_after_a_failure(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document(content=jpeg(320, 240))
    process_jobs()
    failed: list[str] = []

    def fail_once(route):
        if failed:
            route.continue_()
        else:
            failed.append(route.request.url)
            route.fulfill(status=500, json={"detail": "сбой"})

    signed_in_page.route("**/image**", fail_once)
    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    viewer = signed_in_page.get_by_role("region", name="Изображение документа")

    viewer.get_by_role("button", name="Повторить").click()

    expect(viewer.get_by_role("img", name="Страница 1")).to_be_visible()


def test_viewer_switches_between_pdf_pages(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document(name="a.pdf", content=pdf(pages=2))
    process_jobs()
    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    signed_in_page.get_by_role("img", name="Страница 1").wait_for()
    expect(signed_in_page.get_by_text("1 / 2", exact=True)).to_be_visible()

    signed_in_page.get_by_role("button", name="Следующая страница").click()

    signed_in_page.get_by_role("img", name="Страница 2").wait_for()
    expect(signed_in_page.get_by_text("2 / 2", exact=True)).to_be_visible()


def test_splitter_width_is_remembered(
    signed_in_page: Page, upload_document, process_jobs
):
    document_id = upload_document()
    process_jobs()
    signed_in_page.goto(f"/ui/#/documents/{document_id}")
    splitter = signed_in_page.get_by_role("separator")
    splitter.wait_for()
    box = splitter.bounding_box()
    assert box is not None

    signed_in_page.mouse.move(box["x"] + 4, box["y"] + 200)
    signed_in_page.mouse.down()
    signed_in_page.mouse.move(box["x"] + 204, box["y"] + 200, steps=5)
    signed_in_page.mouse.up()
    moved = splitter.bounding_box()
    assert moved is not None and moved["x"] > box["x"] + 150

    signed_in_page.reload()
    again = signed_in_page.get_by_role("separator")
    again.wait_for()
    restored = again.bounding_box()
    assert restored is not None and abs(restored["x"] - moved["x"]) < 5


# ---------------------------------------------------------------- автосохранение полей


def test_leaving_a_field_saves_it_and_checks_update(
    signed_in_page: Page, client, receipt
):
    open_card(signed_in_page, receipt)
    failed = signed_in_page.locator(".ui-field.is-fail").filter(has_text="Итог")
    expect(failed).to_be_visible()

    field(signed_in_page, "Итог").fill("5 754,80")
    field(signed_in_page, "Итог").press("Tab")

    saved(signed_in_page)
    expect(failed).to_have_count(0)
    document = stored(client, receipt)
    assert document["fields"]["total"] == {
        "value": "5754.80",
        "confidence": 1.0,
        "source": "user",
    }
    assert document["version"] == receipt["version"] + 1
    audit = client.get(f"/documents/{receipt['id']}/audit").json()
    assert audit[-1]["field_path"] == "fields.total"


def test_server_validation_message_is_shown_under_the_field(
    signed_in_page: Page, receipt
):
    open_card(signed_in_page, receipt)

    field(signed_in_page, "БИН/ИИН продавца").fill("123")
    field(signed_in_page, "БИН/ИИН продавца").press("Tab")

    signed_in_page.get_by_text("БИН/ИИН должен состоять из 12 цифр").wait_for()
    expect(field(signed_in_page, "БИН/ИИН продавца")).to_have_value("123")


def test_invalid_number_is_reported_without_sending(signed_in_page: Page, receipt):
    open_card(signed_in_page, receipt)
    sent: list[str] = []
    signed_in_page.on(
        "request", lambda r: sent.append(r.method) if r.method == "PATCH" else None
    )

    field(signed_in_page, "Итог").fill("abc")
    field(signed_in_page, "Итог").press("Tab")

    signed_in_page.get_by_text("Введите число, например 1 234,56").wait_for()
    assert sent == []


def test_cleared_field_is_saved_as_empty(signed_in_page: Page, client, receipt):
    open_card(signed_in_page, receipt)

    field(signed_in_page, "Номер чека").fill("")
    field(signed_in_page, "Номер чека").press("Tab")

    saved(signed_in_page)
    assert stored(client, receipt)["fields"]["receipt_number"]["value"] is None


def test_second_tab_gets_a_conflict_message_and_can_refresh(signed_in_context, receipt):
    first, second = signed_in_context.new_page(), signed_in_context.new_page()
    open_card(first, receipt)
    open_card(second, receipt)

    field(first, "Продавец").fill("ИП Новый")
    field(first, "Продавец").press("Tab")
    saved(first)
    field(second, "Номер чека").fill("777")
    field(second, "Номер чека").press("Tab")

    second.get_by_text("Документ изменён в другом окне, обновите страницу").wait_for()
    second.get_by_role("button", name="Обновить").click()
    expect(field(second, "Продавец")).to_have_value("ИП Новый")
    expect(second.get_by_text("Документ изменён в другом окне")).to_have_count(0)


def test_verified_document_is_read_only(signed_in_page: Page, receipt, sql):
    sql(
        "UPDATE documents SET status = 'verified', confirmed_at = now() WHERE id = %s",
        (receipt["id"],),
    )

    open_card(signed_in_page, receipt)

    expect(field(signed_in_page, "Итог")).to_have_attribute("readonly", "")
    signed_in_page.get_by_text("Проверен").first.wait_for()


# ---------------------------------------------------------------- строки


def test_line_cell_edit_is_saved(signed_in_page: Page, client, receipt):
    open_card(signed_in_page, receipt)

    signed_in_page.get_by_label("Название, строка 1").fill("Молоко 3,2%")
    signed_in_page.get_by_label("Название, строка 1").press("Tab")

    saved(signed_in_page)
    lines = stored(client, receipt)["lines"]
    assert lines[0]["fields"]["name"]["value"] == "Молоко 3,2%"
    assert [line["id"] for line in lines] == [line["id"] for line in receipt["lines"]]
    # Сервер принимает строку как полное состояние: остальные значения строки и соседние
    # строки правка одной ячейки стирать не должна.
    for before, after in zip(receipt["lines"], lines, strict=True):
        for code in ("quantity", "price", "amount"):
            assert after["fields"][code]["value"] == before["fields"][code]["value"]
    assert lines[1]["fields"]["name"]["value"] == "Сыр"


def test_failed_check_marks_the_line_cell(signed_in_page: Page, receipt):
    open_card(signed_in_page, receipt)

    cell = signed_in_page.get_by_label("Сумма, строка 1")
    expect(cell).to_have_class(re.compile("is-fail"))
    signed_in_page.get_by_text("Сумма строк").first.wait_for()


def test_new_line_is_saved_once_it_has_content_and_an_empty_one_is_not(
    signed_in_page: Page, client, receipt
):
    open_card(signed_in_page, receipt)

    signed_in_page.get_by_role("button", name="Добавить строку").click()
    signed_in_page.get_by_label("Название, строка 3").fill("Хлеб")
    signed_in_page.get_by_label("Название, строка 3").press("Tab")
    signed_in_page.get_by_label("Сумма, строка 3").fill("280")
    signed_in_page.get_by_label("Сумма, строка 3").press("Tab")
    saved(signed_in_page)
    assert len(stored(client, receipt)["lines"]) == 3

    signed_in_page.get_by_role("button", name="Добавить строку").click()
    signed_in_page.get_by_label("Название, строка 4").focus()
    signed_in_page.get_by_label("Название, строка 4").press("Tab")
    signed_in_page.wait_for_timeout(500)
    assert len(stored(client, receipt)["lines"]) == 3


def test_deleted_line_can_be_restored_for_five_seconds_then_it_is_deleted(
    signed_in_page: Page, client, receipt
):
    open_card(signed_in_page, receipt)

    signed_in_page.get_by_role("button", name="Удалить строку 2").click()
    signed_in_page.get_by_text("Строка удалена").wait_for()
    signed_in_page.get_by_role("button", name="Вернуть").click()
    expect(signed_in_page.get_by_label("Название, строка 2")).to_have_value("Сыр")
    assert len(stored(client, receipt)["lines"]) == 2

    signed_in_page.get_by_role("button", name="Удалить строку 2").click()
    signed_in_page.get_by_text("Строка удалена").wait_for()
    signed_in_page.wait_for_timeout(5600)
    saved(signed_in_page)
    assert len(stored(client, receipt)["lines"]) == 1


def test_category_and_vat_rate_are_chosen_from_dictionaries(
    signed_in_page: Page, client, receipt, make_category
):
    category = make_category("Продукты питания")
    open_card(signed_in_page, receipt)

    signed_in_page.get_by_label("Категория, строка 1").select_option(
        label="Продукты питания"
    )
    saved(signed_in_page)
    signed_in_page.get_by_label("Ставка НДС, строка 1").select_option(label="16%")
    expect(signed_in_page.get_by_text("Сохранено", exact=True)).to_be_visible()

    lines = stored(client, receipt)["lines"]
    assert lines[0]["fields"]["category_id"]["value"] == category["id"]
    assert lines[0]["fields"]["vat_rate"]["value"] == "vat16"
