"""Выгрузка в Excel (PRD §6.16, задача 2.7): один документ и реестр. Файл открывается
обратно через openpyxl, поэтому проверяется то, что увидит пользователь в Excel."""

from datetime import datetime
from io import BytesIO
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def verified(client: TestClient, make_document):
    """Подтверждённый документ: создаётся и подтверждается принятием всех замечаний."""

    def _make(doc_type="receipt", fields=None, lines=None) -> dict:
        document = make_document(doc_type, fields or {}, lines or [])
        failed = [c["code"] for c in document["checks"] if c["result"] == "failed"]
        response = client.post(
            f"/documents/{document['id']}/confirm",
            json={"version": document["version"], "acknowledged_warnings": failed},
        )
        assert response.status_code == 200, response.text
        return response.json()

    return _make


def receipt_fields(**extra) -> dict:
    return {
        "issued_at": "2026-03-10T21:30:00+05:00",
        "total": "1250.5",
        "seller_name": "ТОО Ромашка",
        "seller_bin": "000740001307",
        "receipt_number": "55",
        **extra,
    }


def sale_line(name="Молоко", quantity="2.5", price="500.2", amount="1250.5", **extra):
    return {
        "name": name,
        "quantity": quantity,
        "price": price,
        "amount": amount,
        **extra,
    }


def book(response) -> Workbook:
    assert response.status_code == 200, response.text
    return load_workbook(BytesIO(response.content))


def row_of(sheet, label: str) -> int:
    """Номер строки, у которой в первой колонке стоит подпись."""
    for row in range(1, sheet.max_row + 1):
        if sheet.cell(row=row, column=1).value == label:
            return row
    raise AssertionError(f"подписи {label!r} нет на листе {sheet.title}")


def table(sheet, header_row: int = 1) -> list[dict]:
    headers = [cell.value for cell in sheet[header_row]]
    return [
        dict(zip(headers, [cell.value for cell in row], strict=False))
        for row in sheet.iter_rows(min_row=header_row + 1)
        if any(cell.value is not None for cell in row)
    ]


# --- Один документ -------------------------------------------------------------------------


def test_only_a_verified_document_can_be_exported(client, make_document, verified):
    draft = make_document("receipt", receipt_fields(), [sale_line()])

    response = client.get(f"/documents/{draft['id']}/export.xlsx")

    assert response.status_code == 409
    assert response.json()["detail"] == "Действие недоступно в статусе требует проверки"

    done = verified("receipt", receipt_fields(), [sale_line()])
    assert client.get(f"/documents/{done['id']}/export.xlsx").status_code == 200


def test_foreign_document_cannot_be_exported(
    client, verified, create_user_and_return_auth
):
    done = verified("receipt", receipt_fields(), [sale_line()])
    client.headers.update(create_user_and_return_auth(email="other@mail.com"))

    assert client.get(f"/documents/{done['id']}/export.xlsx").status_code == 404


def test_file_name_is_in_cyrillic_with_an_ascii_fallback(client, verified):
    done = verified("receipt", receipt_fields(), [sale_line()])

    response = client.get(f"/documents/{done['id']}/export.xlsx")

    assert response.headers["content-type"] == XLSX
    disposition = response.headers["content-disposition"]
    assert f"filename*=UTF-8''{quote('Чек_55_2026-03-10.xlsx')}" in disposition
    assert f'filename="document_{done["id"]}.xlsx"' in disposition


@pytest.mark.parametrize(
    ("doc_type", "fields", "expected"),
    [
        (
            "z2",
            {
                "org_name": "ТОО",
                "doc_number": "7/1",
                "doc_date": "2026-03-10",
                "total_amount_with_vat": "100",
            },
            "З-2_7_1_2026-03-10.xlsx",
        ),
        ("receipt", {"issued_at": "2026-03-10T12:00:00+05:00", "total": "10"}, None),
    ],
    ids=["z2-unsafe-characters-replaced", "no-number-uses-id"],
)
def test_file_name_template(client, verified, doc_type, fields, expected):
    done = verified(doc_type, fields, [])

    disposition = client.get(f"/documents/{done['id']}/export.xlsx").headers[
        "content-disposition"
    ]

    name = expected or f"Чек_{done['id']}_2026-03-10.xlsx"
    assert f"filename*=UTF-8''{quote(name)}" in disposition


def test_document_sheet_has_header_pairs_and_the_line_table(
    client, make_category, verified
):
    category = make_category(name="Продукты")["id"]
    done = verified(
        "receipt",
        receipt_fields(payment_method="card", discount="10"),
        [sale_line(category_id=category, vat_rate="novat", vat_amount="0")],
    )

    sheet = book(client.get(f"/documents/{done['id']}/export.xlsx"))["Документ"]

    assert sheet.cell(row=row_of(sheet, "Итог"), column=2).value == 1250.5
    assert sheet.cell(row=row_of(sheet, "Итог"), column=2).number_format == "#,##0.00"
    assert sheet.cell(row=row_of(sheet, "Продавец"), column=2).value == "ТОО Ромашка"
    assert (
        sheet.cell(row=row_of(sheet, "Способ оплаты"), column=2).value
        == "Банковская карта"
    )
    assert sheet.cell(row=row_of(sheet, "Скидка на чек"), column=2).value == 10
    # Время чека в местном поясе без смещения: 21:30 по Алматы, а не по UTC.
    moment = sheet.cell(row=row_of(sheet, "Дата и время"), column=2)
    assert moment.value == datetime(2026, 3, 10, 21, 30)
    assert moment.number_format == "DD.MM.YYYY HH:MM"

    header_row = row_of(sheet, "№")
    lines = table(sheet, header_row)
    assert lines == [
        {
            "№": 1,
            "Название": "Молоко",
            "Количество": 2.5,
            "Цена": 500.2,
            "Скидка": None,
            "Сумма": 1250.5,
            "Ставка НДС": "Без НДС",
            "Сумма НДС": 0,
            "Категория": "Продукты",
        }
    ]
    assert sheet.cell(row=header_row + 1, column=3).number_format == "#,##0.###"


def test_z2_document_sheet_has_the_whole_form(client, verified):
    done = verified(
        "z2",
        {
            "org_name": "ТОО Поставщик",
            "doc_number": "7",
            "doc_date": "2026-03-10",
            "recipient_name": "ИП Получатель",
            "amount_in_words": "Сто тенге 00 тиын",
            "poa_number": "12",
        },
        [
            {
                "name": "Бумага",
                "qty_released": "1",
                "price": "100",
                "amount_with_vat": "100",
            }
        ],
    )

    sheet = book(client.get(f"/documents/{done['id']}/export.xlsx"))["Документ"]

    assert (
        sheet.cell(row=row_of(sheet, "Организация-получатель"), column=2).value
        == "ИП Получатель"
    )
    assert (
        sheet.cell(row=row_of(sheet, "Сумма прописью"), column=2).value
        == "Сто тенге 00 тиын"
    )
    assert sheet.cell(row=row_of(sheet, "По доверенности №"), column=2).value == "12"
    assert sheet.cell(
        row=row_of(sheet, "Дата составления"), column=2
    ).value == datetime(2026, 3, 10)
    lines = table(sheet, row_of(sheet, "№ по порядку"))
    assert lines[0]["Наименование"] == "Бумага"
    assert lines[0]["Сумма с НДС"] == 100


def test_text_is_stored_as_text_not_as_a_formula(client, verified):
    done = verified(
        "receipt",
        receipt_fields(seller_name="@cmd"),
        [
            sale_line(name="=1+1"),
            sale_line(name="+7 (777) 000"),
            sale_line(name="-5% скидка"),
        ],
    )

    sheet = book(client.get(f"/documents/{done['id']}/export.xlsx"))["Документ"]

    names = [sheet.cell(row=row_of(sheet, "№") + i, column=2) for i in range(1, 4)]
    assert [cell.value for cell in names] == ["=1+1", "+7 (777) 000", "-5% скидка"]
    assert {cell.data_type for cell in names} == {"s"}
    assert sheet.cell(row=row_of(sheet, "Продавец"), column=2).data_type == "s"


def test_control_characters_do_not_break_the_file(client, verified):
    done = verified("receipt", receipt_fields(), [sale_line(name="Мо\x0bло\x01ко")])

    sheet = book(client.get(f"/documents/{done['id']}/export.xlsx"))["Документ"]

    assert table(sheet, row_of(sheet, "№"))[0]["Название"] == "Молоко"


# --- Реестр --------------------------------------------------------------------------------


def export_registry(client: TestClient, **params):
    return client.get("/exports/registry.xlsx", params=params)


def test_registry_has_only_verified_documents_of_the_period(
    client, make_document, verified
):
    verified(
        "receipt", receipt_fields(issued_at="2026-03-31T10:00:00+05:00"), [sale_line()]
    )
    verified(
        "receipt", receipt_fields(issued_at="2026-04-01T10:00:00+05:00"), [sale_line()]
    )
    make_document(
        "receipt", receipt_fields(issued_at="2026-03-15T10:00:00+05:00"), [sale_line()]
    )

    workbook = book(
        export_registry(client, date_from="2026-03-01", date_to="2026-03-31")
    )

    assert workbook.sheetnames == ["Документы", "Позиции", "Сведения"]
    documents = table(workbook["Документы"])
    # Документ от 31.03 входит, апрельский и непроверенный нет.
    assert [d["Дата"] for d in documents] == [datetime(2026, 3, 31)]
    assert documents[0] == {
        "ID": documents[0]["ID"],
        "Тип": "Чек",
        "Номер": "55",
        "Дата": datetime(2026, 3, 31),
        "Контрагент": "ТОО Ромашка",
        "БИН/ИИН": "000740001307",
        "Сумма с НДС": 1250.5,
        "Сумма НДС": None,
        "Скидка": None,
        "Способ оплаты": None,
        "Источник": "Ручной ввод",
        "Дата подтверждения": documents[0]["Дата подтверждения"],
    }
    assert isinstance(documents[0]["Дата подтверждения"], datetime)


def test_registry_formats_and_headers(client, verified):
    verified("receipt", receipt_fields(), [sale_line()])

    workbook = book(export_registry(client))

    for name in ("Документы", "Позиции"):
        sheet = workbook[name]
        assert sheet.freeze_panes == "A2"
        assert sheet.auto_filter.ref
    documents = workbook["Документы"]
    headers = [cell.value for cell in documents[1]]
    assert (
        documents.cell(row=2, column=headers.index("Сумма с НДС") + 1).number_format
        == "#,##0.00"
    )
    assert (
        documents.cell(row=2, column=headers.index("Дата") + 1).number_format
        == "DD.MM.YYYY"
    )
    assert (
        documents.cell(
            row=2, column=headers.index("Дата подтверждения") + 1
        ).number_format
        == "DD.MM.YYYY HH:MM"
    )
    lines = workbook["Позиции"]
    headers = [cell.value for cell in lines[1]]
    assert (
        lines.cell(row=2, column=headers.index("Количество") + 1).number_format
        == "#,##0.###"
    )


def test_positions_add_up_to_the_document_sum(client, verified):
    verified(
        "receipt",
        receipt_fields(total="300"),
        [
            sale_line(quantity="1", price="100", amount="100"),
            sale_line(quantity="1", price="200", amount="200"),
        ],
    )
    verified(
        "z2",
        {"org_name": "ТОО", "doc_number": "7", "doc_date": "2026-03-10"},
        [{"name": "А", "qty_released": "3", "price": "50", "amount_with_vat": "150"}],
    )

    workbook = book(export_registry(client))

    totals = {d["ID"]: d["Сумма с НДС"] for d in table(workbook["Документы"])}
    sums: dict[int, float] = {}
    for line in table(workbook["Позиции"]):
        sums[line["ID документа"]] = (
            sums.get(line["ID документа"], 0) + line["Сумма с НДС"]
        )
    assert sums == totals
    assert sorted(totals.values()) == [150, 300]


def test_registry_shows_the_receipt_discount_next_to_the_line_discount(
    client, verified
):
    verified(
        "receipt",
        receipt_fields(total="270", discount="30"),
        [sale_line(quantity="1", price="300", amount="300")],
    )

    workbook = book(export_registry(client))

    assert table(workbook["Документы"])[0]["Скидка"] == 30
    assert table(workbook["Позиции"])[0]["Скидка"] is None


def test_registry_filters_apply_but_the_status_filter_does_not(
    client, make_document, verified
):
    verified(
        "receipt", receipt_fields(seller_name="ТОО Ромашка"), [sale_line(name="Молоко")]
    )
    verified(
        "receipt",
        receipt_fields(seller_name="ИП Иванов", receipt_number="56"),
        [sale_line(name="Хлеб")],
    )

    by_name = table(book(export_registry(client, counterparty="ромашк"))["Документы"])
    by_search = table(book(export_registry(client, q="хлеб"))["Документы"])
    by_status = table(book(export_registry(client, status="needs_review"))["Документы"])

    assert [d["Контрагент"] for d in by_name] == ["ТОО Ромашка"]
    assert [d["Контрагент"] for d in by_search] == ["ИП Иванов"]
    assert len(by_status) == 2


def test_summary_sheet_explains_what_was_left_out(client, make_document, verified):
    verified("receipt", receipt_fields(), [sale_line()])
    make_document("receipt", receipt_fields(receipt_number="56"), [sale_line()])
    make_document("receipt", receipt_fields(receipt_number="57"), [sale_line()])

    sheet = book(export_registry(client, type="receipt"))["Сведения"]

    assert (
        sheet.cell(
            row=row_of(sheet, "Выгружено проверенных документов"), column=2
        ).value
        == 1
    )
    assert (
        sheet.cell(row=row_of(sheet, "Не выгружено, не проверены"), column=2).value == 2
    )
    assert sheet.cell(row=row_of(sheet, "Тип документа"), column=2).value == "Чек"
    assert sheet.cell(row=row_of(sheet, "Дата выгрузки"), column=2).value


def test_registry_without_verified_documents_is_an_error_not_an_empty_file(
    client, make_document
):
    make_document("receipt", receipt_fields(), [sale_line()])

    response = export_registry(client)

    assert response.status_code == 422
    assert response.json()["detail"] == "В выборке нет проверенных документов"


def test_registry_with_too_many_documents_asks_to_narrow_the_period(
    client, verified, monkeypatch
):
    monkeypatch.setattr("routers.exports.EXPORT_LIMIT", 1)
    verified("receipt", receipt_fields(), [sale_line()])
    verified("receipt", receipt_fields(receipt_number="56"), [sale_line()])

    response = export_registry(client)

    assert response.status_code == 422
    assert response.json()["detail"] == "Сузьте период: в выборке больше 1 документов"


def test_registry_has_only_own_documents(client, verified, create_user_and_return_auth):
    verified("receipt", receipt_fields(), [sale_line()])
    client.headers.update(create_user_and_return_auth(email="other@mail.com"))

    assert export_registry(client).status_code == 422
