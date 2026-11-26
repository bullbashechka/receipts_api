"""Экран «Расходы» (задача 5.6, PRD §6.14): сводка трат по категориям за период."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Page, expect

NOW = datetime.now(ZoneInfo("Asia/Almaty"))
THIS_MONTH = NOW.strftime("%Y-%m")
PREVIOUS = f"{NOW.year - 1}-12" if NOW.month == 1 else f"{NOW.year}-{NOW.month - 1:02d}"


@pytest.fixture
def receipt_in(make_document, sql):
    """Чек на 1-е число месяца с одной строкой в категории; статус подтверждён или нет."""

    def _make(
        month: str, amount: str, category: dict | None, verified: bool = True
    ) -> dict:
        document = make_document(
            "receipt",
            {"issued_at": f"{month}-01T12:00:00", "total": amount},
            [
                {
                    "name": "товар",
                    "amount": amount,
                    **({"category_id": category["id"]} if category else {}),
                }
            ],
        )
        if verified:
            sql(
                "UPDATE documents SET status = 'verified', confirmed_at = now() WHERE id = %s",
                (document["id"],),
            )
        return document

    return _make


def open_stats(page: Page, query: str = "") -> None:
    page.goto(f"/ui/#/stats{query}")
    page.get_by_role("heading", name="Расходы", level=1).wait_for()


def row(page: Page, name: str):
    return page.get_by_role("row").filter(has_text=name)


def test_stats_show_the_current_month_by_category_with_a_total(
    signed_in_page: Page, receipt_in, make_category
):
    food = make_category("Продукты питания")
    transport = make_category("Транспорт")
    receipt_in(THIS_MONTH, "1500", food)
    receipt_in(THIS_MONTH, "2500", food)
    receipt_in(THIS_MONTH, "800", transport)
    receipt_in(THIS_MONTH, "300", None)
    receipt_in(
        THIS_MONTH, "9999", food, verified=False
    )  # не подтверждён: в сводку не входит
    receipt_in(PREVIOUS, "7777", food)  # другой месяц

    open_stats(signed_in_page)

    expect(row(signed_in_page, "Продукты питания")).to_contain_text("4 000,00")
    expect(row(signed_in_page, "Транспорт")).to_contain_text("800,00")
    expect(row(signed_in_page, "Без категории")).to_contain_text("300,00")
    expect(row(signed_in_page, "Итого")).to_contain_text("5 100,00")
    # По умолчанию крупнейшая категория сверху, «Без категории» в конце.
    names = signed_in_page.locator("tbody tr td:first-child").all_inner_texts()
    assert names == ["Продукты питания", "Транспорт", "Без категории"]


def test_unverified_documents_can_be_included(
    signed_in_page: Page, receipt_in, make_category
):
    food = make_category("Продукты питания")
    receipt_in(THIS_MONTH, "1000", food)
    receipt_in(THIS_MONTH, "500", food, verified=False)
    open_stats(signed_in_page)
    expect(row(signed_in_page, "Продукты питания")).to_contain_text("1 000,00")

    signed_in_page.get_by_label("Учитывать неподтверждённые").check()

    expect(row(signed_in_page, "Продукты питания")).to_contain_text("1 500,00")
    assert "unverified=1" in signed_in_page.url


def test_period_can_be_changed_and_is_kept_in_the_address(
    signed_in_page: Page, receipt_in, make_category
):
    food = make_category("Продукты питания")
    receipt_in(PREVIOUS, "7777", food)
    open_stats(signed_in_page)
    expect(
        signed_in_page.get_by_text("За выбранный период расходов нет")
    ).to_be_visible()

    signed_in_page.get_by_role("button", name="Прошлый месяц").click()

    expect(row(signed_in_page, "Продукты питания")).to_contain_text("7 777,00")
    assert f"from={PREVIOUS}-01" in signed_in_page.url
    signed_in_page.reload()
    expect(row(signed_in_page, "Продукты питания")).to_contain_text("7 777,00")


def test_custom_dates_include_the_last_day(
    signed_in_page: Page, make_document, sql, make_category
):
    food = make_category("Продукты питания")
    document = make_document(
        "receipt",
        {"issued_at": f"{THIS_MONTH}-15T23:30:00", "total": "100"},
        [{"name": "товар", "amount": "100", "category_id": food["id"]}],
    )
    sql(
        "UPDATE documents SET status = 'verified', confirmed_at = now() WHERE id = %s",
        (document["id"],),
    )
    open_stats(signed_in_page, f"?from={THIS_MONTH}-15&to={THIS_MONTH}-15")

    # Конец периода включительно: чек в 23:30 последнего дня учтён.
    expect(row(signed_in_page, "Продукты питания")).to_contain_text("100,00")


def test_nothing_to_show_explains_what_is_counted(signed_in_page: Page):
    open_stats(signed_in_page)

    expect(
        signed_in_page.get_by_text("За выбранный период расходов нет")
    ).to_be_visible()
    expect(
        signed_in_page.get_by_text(
            re.compile("считаются строки проверенных чеков", re.IGNORECASE)
        )
    ).to_be_visible()
