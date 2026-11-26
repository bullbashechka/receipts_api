"""Экран «Реестр» (задача 5.4, PRD §6.15, §6.16): сводка, фильтры, опрос, удаление, Excel."""

import re
from collections.abc import Callable

import pytest
from playwright.sync_api import Page, expect


@pytest.fixture
def seed(make_document, sql) -> Callable[..., dict]:
    """Чек пользователя браузера с нужными полями, статусом и числом замечаний."""

    def _seed(
        number: str = "1",
        total: str = "100",
        seller: str = "ТОО Ромашка",
        status: str = "needs_review",
        warnings: int = 0,
    ) -> dict:
        document = make_document(
            "receipt",
            {
                "receipt_number": number,
                "seller_name": seller,
                "issued_at": "2026-11-14T18:32:00+05:00",
                "total": total,
            },
            [{"name": "товар", "amount": total}],
        )
        sql(
            "UPDATE documents SET status = %s, warnings_count = %s, "
            "confirmed_at = CASE WHEN %s = 'verified' THEN now() END WHERE id = %s",
            (status, warnings, status, document["id"]),
        )
        return document

    return _seed


def open_registry(page: Page, query: str = "") -> None:
    page.goto(f"/ui/#/documents{query}")
    page.get_by_role("heading", name="Реестр документов").wait_for()


def numbers(page: Page) -> list[str]:
    """Номера документов в таблице сверху вниз (без ожидания)."""
    return page.locator("tbody tr td.ui-doc a").all_inner_texts()


def expect_numbers(page: Page, expected: list[str]) -> None:
    """Ждёт, пока таблица покажет именно эти документы в этом порядке."""
    expect(page.locator("tbody tr td.ui-doc a")).to_have_text(expected)


def test_registry_shows_summary_tiles_and_documents(signed_in_page: Page, seed):
    seed(number="11", status="needs_review", warnings=2)
    seed(number="12", status="needs_review")
    seed(number="13", status="needs_review")
    seed(number="14", status="verified", total="2500")

    open_registry(signed_in_page)

    signed_in_page.get_by_text("4 документа · 3 ждут проверки").wait_for()
    tile = signed_in_page.get_by_role("button", name=re.compile("^Требует проверки"))
    expect(tile).to_contain_text("3")
    expect(tile).to_contain_text("с замечаниями 1")
    verified_tile = signed_in_page.get_by_role(
        "button", name=re.compile("^Проверено в")
    )
    expect(verified_tile).to_contain_text("2\u00a0500,00")
    assert sorted(numbers(signed_in_page)) == [
        "Чек № 11",
        "Чек № 12",
        "Чек № 13",
        "Чек № 14",
    ]


def test_tile_sets_the_status_filter_and_it_survives_going_back_from_a_document(
    signed_in_page: Page, seed
):
    seed(number="21", status="needs_review")
    seed(number="22", status="verified")
    open_registry(signed_in_page)

    signed_in_page.get_by_role("button", name=re.compile("^Требует проверки")).click()

    expect(signed_in_page.locator("tbody tr")).to_have_count(1)
    assert "status=needs_review" in signed_in_page.url
    signed_in_page.get_by_role("link", name="Чек № 21").click()
    signed_in_page.get_by_role("heading", name="Чек № 21").wait_for()

    signed_in_page.go_back()

    signed_in_page.get_by_role("heading", name="Реестр документов").wait_for()
    assert "status=needs_review" in signed_in_page.url
    expect(signed_in_page.locator("tbody tr")).to_have_count(1)
    expect(
        signed_in_page.get_by_role("button", name=re.compile("^Требует проверки"))
    ).to_have_attribute("aria-pressed", "true")


def test_search_filters_rows_and_is_kept_in_the_address(signed_in_page: Page, seed):
    seed(number="31", seller="ТОО Ромашка")
    seed(number="32", seller="ИП Васильков")
    open_registry(signed_in_page)

    signed_in_page.get_by_role("searchbox", name="Поиск по реестру").fill("Васильков")

    expect_numbers(signed_in_page, ["Чек № 32"])
    assert "q=" in signed_in_page.url


def test_status_chip_filters_by_several_statuses(signed_in_page: Page, seed):
    seed(number="41", status="needs_review")
    seed(number="42", status="verified")
    seed(number="43", status="failed")
    open_registry(signed_in_page)

    signed_in_page.get_by_role("button", name=re.compile("^Статус")).click()
    signed_in_page.get_by_role("checkbox", name="Проверен").check()
    signed_in_page.get_by_role("checkbox", name="Ошибка обработки").check()

    expect(signed_in_page.locator("tbody tr")).to_have_count(2)
    assert sorted(numbers(signed_in_page)) == ["Чек № 42", "Чек № 43"]
    assert signed_in_page.url.count("status=") == 2


def test_warnings_checkbox_filters_documents(signed_in_page: Page, seed):
    seed(number="51", warnings=3)
    seed(number="52")
    open_registry(signed_in_page)

    signed_in_page.get_by_label("Есть замечания").check()

    expect_numbers(signed_in_page, ["Чек № 51"])
    assert "has_warnings=1" in signed_in_page.url


def test_column_header_sorts_and_flips_direction(signed_in_page: Page, seed):
    seed(number="61", total="100")
    seed(number="62", total="300")
    seed(number="63", total="200")
    open_registry(signed_in_page)

    signed_in_page.get_by_role("button", name=re.compile("^Сумма")).click()
    expect_numbers(signed_in_page, ["Чек № 62", "Чек № 63", "Чек № 61"])
    assert "sort=-total" in signed_in_page.url

    signed_in_page.get_by_role("button", name=re.compile("^Сумма")).click()
    expect_numbers(signed_in_page, ["Чек № 61", "Чек № 63", "Чек № 62"])
    assert "sort=total" in signed_in_page.url


def test_pagination_moves_between_pages(signed_in_page: Page, insert_document):
    for _ in range(21):
        insert_document(status="needs_review")
    open_registry(signed_in_page)

    signed_in_page.get_by_text("1–20 из 21").wait_for()
    signed_in_page.get_by_role("button", name="Вперёд").click()

    signed_in_page.get_by_text("21–21 из 21").wait_for()
    assert "page=2" in signed_in_page.url
    expect(signed_in_page.locator("tbody tr")).to_have_count(1)


def test_status_of_a_processing_document_updates_without_reload(
    signed_in_page: Page, upload_document, process_jobs
):
    upload_document()
    open_registry(signed_in_page)
    row = signed_in_page.locator("tbody tr").first
    expect(row.get_by_text("Загружен")).to_be_visible()

    process_jobs()

    # Опрос раз в 3 секунды: страницу перезагружать не нужно.
    expect(row.get_by_text("Требует проверки")).to_be_visible(timeout=10_000)


def test_new_documents_show_a_banner_and_do_not_move_the_rows(
    signed_in_page: Page, seed
):
    seed(number="71")
    open_registry(signed_in_page)
    expect(signed_in_page.locator("tbody tr")).to_have_count(1)

    seed(number="72")

    banner = signed_in_page.get_by_role("button", name="Новых документов: 1, показать")
    banner.wait_for(timeout=12_000)
    assert numbers(signed_in_page) == [
        "Чек № 71"
    ]  # строки на месте, пока человек не нажал
    banner.click()

    expect_numbers(signed_in_page, ["Чек № 72", "Чек № 71"])
    expect(banner).to_have_count(0)


def test_bulk_delete_asks_for_confirmation_and_reports_the_result(
    signed_in_page: Page, seed, sql
):
    first = seed(number="81")
    second = seed(number="82")
    seed(number="83")
    open_registry(signed_in_page)

    signed_in_page.get_by_role(
        "checkbox", name=f"Выбрать документ № {first['id']}"
    ).check()
    signed_in_page.get_by_role(
        "checkbox", name=f"Выбрать документ № {second['id']}"
    ).check()
    signed_in_page.get_by_role("button", name="Удалить выбранные").click()
    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("heading", name="Удалить 2 документа?").wait_for()
    dialog.get_by_role("button", name="Удалить").click()

    signed_in_page.get_by_text("Удалено 2 из 2").wait_for()
    expect(signed_in_page.locator("tbody tr")).to_have_count(1)
    assert sql("SELECT count(*) FROM documents")[0][0] == 1


def test_excel_button_counts_verified_documents_and_downloads_the_file(
    signed_in_page: Page, seed
):
    seed(number="91", status="verified")
    seed(number="92", status="needs_review")
    open_registry(signed_in_page)
    button = signed_in_page.get_by_role("button", name=re.compile("^Реестр в Excel"))

    expect(button).to_contain_text("1")
    with signed_in_page.expect_download() as download:
        button.click()

    assert download.value.suggested_filename.endswith(".xlsx")


def test_excel_button_is_disabled_without_verified_documents(
    signed_in_page: Page, seed
):
    seed(number="93", status="needs_review")
    open_registry(signed_in_page)

    expect(
        signed_in_page.get_by_role("button", name=re.compile("^Реестр в Excel"))
    ).to_be_disabled()


def test_degraded_documents_can_be_reprocessed_in_one_action(
    signed_in_page: Page, insert_document, sql
):
    document_id = insert_document(
        status="needs_review", file_format="jpg", file_name="a.jpg", type="receipt"
    )
    sql("UPDATE documents SET ocr_engine = 'tesseract' WHERE id = %s", (document_id,))
    open_registry(signed_in_page)

    signed_in_page.get_by_role(
        "button", name=re.compile("^Распознать заново все")
    ).click()

    signed_in_page.get_by_text("Отправлено на повторное распознавание: 1").wait_for()
    expect(
        signed_in_page.locator("tbody tr").first.get_by_text("Загружен")
    ).to_be_visible()
    expect(
        signed_in_page.get_by_role("button", name=re.compile("^Распознать заново все"))
    ).to_have_count(0)


def test_a_partly_sent_bulk_reprocessing_says_how_many_are_left(
    signed_in_page: Page, insert_document, sql
):
    document_id = insert_document(
        status="needs_review", file_format="jpg", file_name="a.jpg", type="receipt"
    )
    sql("UPDATE documents SET ocr_engine = 'tesseract' WHERE id = %s", (document_id,))
    signed_in_page.route(
        re.compile(r".*/documents/reprocess-degraded$"),
        lambda route: route.fulfill(
            json={"count": 150, "total": 230, "document_ids": []}
        ),
    )
    open_registry(signed_in_page)

    signed_in_page.get_by_role(
        "button", name=re.compile("^Распознать заново все")
    ).click()

    signed_in_page.get_by_text(
        "Отправлено 150 из 230. Остальные отправьте, когда эти распознаются"
    ).wait_for()


def test_empty_registry_invites_to_upload(signed_in_page: Page):
    open_registry(signed_in_page)

    signed_in_page.get_by_text("Документов пока нет").wait_for()
    signed_in_page.get_by_role("link", name="Загрузить документы").click()
    signed_in_page.get_by_role("heading", name="Загрузка документов").wait_for()


def test_filter_without_results_offers_to_reset(signed_in_page: Page, seed):
    seed(number="99")
    open_registry(signed_in_page, "?q=несуществующий")

    signed_in_page.get_by_text("Ничего не найдено").wait_for()
    signed_in_page.get_by_role("button", name="Сбросить фильтры").click()

    expect(signed_in_page.locator("tbody tr")).to_have_count(1)
