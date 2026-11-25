"""Автоматические проверки документа (PRD §6.9, задача 2.3). Проверки запускаются при
создании и при каждом сохранении правок, результат лежит в поле checks документа."""

from datetime import datetime, timedelta

import pytest

from config import APP_TZ

RECEIPT_DATE = "2026-03-15T12:00:00+05:00"


def checks_of(document: dict) -> dict[str, dict]:
    return {check["code"]: check for check in document["checks"]}


def receipt_line(name="Товар", quantity="1", price="100", amount="100", **extra):
    return {
        "name": name,
        "quantity": quantity,
        "price": price,
        "amount": amount,
        **extra,
    }


def make_receipt(make_document, lines, total=None, **fields):
    if total is not None:
        fields["total"] = total
    return make_document("receipt", {"issued_at": RECEIPT_DATE, **fields}, lines)


def make_z2(make_document, lines=(), **fields):
    base = {"org_name": "ТОО Поставщик", "doc_number": "7", "doc_date": "2026-03-15"}
    return make_document("z2", {**base, **fields}, list(lines))


def test_line_arithmetic_flags_the_wrong_line(make_document):
    document = make_receipt(
        make_document,
        [
            receipt_line("Хлеб", quantity="2", price="150", amount="300"),
            receipt_line("Молоко", quantity="1", price="200", amount="210"),
        ],
        total="510",
    )

    checks = checks_of(document)

    assert checks["LINE_ARITHMETIC"]["result"] == "failed"
    assert "Строка 2" in checks["LINE_ARITHMETIC"]["message"]
    assert checks["LINE_ARITHMETIC"]["fields"] == ["lines[2].amount"]
    assert checks["LINES_TOTAL"]["result"] == "passed"
    assert document["warnings_count"] == 1
    # Проверка не меняет документ, поэтому версия не растёт.
    assert document["version"] == 1


@pytest.mark.parametrize(
    ("amount", "result"),
    [
        ("450.75", "passed"),
        ("451.00", "passed"),
        ("450.15", "failed"),
        ("450.00", "failed"),
    ],
    ids=[
        "rounded-to-tiyn",
        "rounded-to-tenge",
        "error-in-tiyn",
        "rounded-down-to-tenge",
    ],
)
def test_receipt_accepts_both_roundings_of_weighed_goods(make_document, amount, result):
    # 0,347 кг по 1 299 ₸ это 450,753 ₸: касса печатает сумму до тиына или до тенге.
    document = make_receipt(
        make_document,
        [receipt_line(quantity="0.347", price="1299", amount=amount)],
        total=amount,
    )

    assert checks_of(document)["LINE_ARITHMETIC"]["result"] == result


@pytest.mark.parametrize(
    ("amount", "result"),
    [("200.01", "passed"), ("200.02", "failed")],
    ids=["within-a-tiyn", "over-a-tiyn"],
)
def test_z2_line_arithmetic_is_strict(make_document, amount, result):
    document = make_document(
        "z2",
        {"org_name": "ТОО Поставщик"},
        [
            {
                "name": "Бумага",
                "qty_released": "1",
                "price": "200",
                "amount_with_vat": amount,
            }
        ],
    )

    assert checks_of(document)["LINE_ARITHMETIC"]["result"] == result


def test_line_arithmetic_subtracts_line_discount(make_document):
    document = make_receipt(
        make_document,
        [receipt_line(quantity="2", price="150", amount="270", discount="30")],
        total="270",
    )

    assert checks_of(document)["LINE_ARITHMETIC"]["result"] == "passed"


def test_lines_total_compares_lines_with_total(make_document):
    document = make_receipt(
        make_document,
        [
            receipt_line(amount="300", price="300"),
            receipt_line(amount="210", price="210"),
        ],
        total="500",
    )

    check = checks_of(document)["LINES_TOTAL"]

    assert check["result"] == "failed"
    assert "fields.total" in check["fields"]


def test_lines_total_subtracts_receipt_discount(make_document):
    document = make_receipt(
        make_document,
        [
            receipt_line(amount="300", price="300"),
            receipt_line(amount="210", price="210"),
        ],
        total="500",
        discount="10",
    )

    assert checks_of(document)["LINES_TOTAL"]["result"] == "passed"


def test_receipt_without_lines_gets_a_warning_about_statistics(make_document):
    document = make_receipt(make_document, [], total="500")

    checks = checks_of(document)

    assert checks["NO_LINES"]["result"] == "failed"
    assert "статистик" in checks["NO_LINES"]["message"]
    assert checks["LINES_TOTAL"]["result"] == "skipped"
    assert checks["LINE_ARITHMETIC"]["result"] == "skipped"


def test_z2_without_lines_gets_a_warning(make_document):
    document = make_document("z2", {"org_name": "ТОО"}, [])

    check = checks_of(document)["NO_LINES"]

    assert check["result"] == "failed"
    assert "статистик" not in check["message"]


def test_required_fields_are_reported_with_their_paths(make_document):
    document = make_document("receipt", {}, [{"quantity": "1", "price": "10"}])

    check = checks_of(document)["REQUIRED_FIELDS"]

    assert check["result"] == "failed"
    assert set(check["fields"]) == {
        "fields.issued_at",
        "fields.total",
        "lines[1].name",
        "lines[1].amount",
    }
    assert "Итог" in check["message"]


def test_checks_are_rerun_after_each_edit(client, make_document):
    document = make_receipt(
        make_document,
        [
            receipt_line(amount="300", price="300"),
            receipt_line(amount="210", price="210"),
        ],
        total="500",
    )
    assert checks_of(document)["LINES_TOTAL"]["result"] == "failed"
    assert document["warnings_count"] == 1

    response = client.patch(
        f"/documents/{document['id']}",
        json={"version": document["version"], "fields": {"total": "510"}},
    )

    assert response.status_code == 200
    fixed = response.json()
    assert checks_of(fixed)["LINES_TOTAL"]["result"] == "passed"
    assert fixed["warnings_count"] == 0

    # В карточке и в списке проверки те же.
    stored = client.get(f"/documents/{document['id']}").json()
    assert checks_of(stored) == checks_of(fixed)
    listed = client.get("/documents").json()["items"][0]
    assert checks_of(listed) == checks_of(fixed)


# --- НДС ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("issued_at", "result"),
    [("2026-02-15T12:00:00+05:00", "failed"), ("2025-12-15T12:00:00+05:00", "passed")],
    ids=["12-percent-after-the-change", "12-percent-before-the-change"],
)
def test_vat_rate_must_be_in_force_on_the_document_date(
    make_document, issued_at, result
):
    document = make_receipt(
        make_document,
        [receipt_line(price="1120", amount="1120", vat_rate="vat12", vat_amount="120")],
        total="1120",
        issued_at=issued_at,
    )

    check = checks_of(document)["VAT_RATE_DATE"]

    assert check["result"] == result
    if result == "failed":
        assert check["fields"] == ["lines[1].vat_rate"]


def test_vat_rate_date_is_skipped_when_no_line_has_a_rate(make_document):
    document = make_receipt(make_document, [receipt_line()], total="100")

    assert checks_of(document)["VAT_RATE_DATE"]["result"] == "skipped"


@pytest.mark.parametrize(
    ("vat_amount", "result"),
    [("120", "passed"), ("120.01", "passed"), ("100", "failed")],
    ids=["exact", "within-a-tiyn", "wrong"],
)
def test_line_vat_amount_follows_the_rate(make_document, vat_amount, result):
    document = make_receipt(
        make_document,
        [
            receipt_line(
                price="1120", amount="1120", vat_rate="vat12", vat_amount=vat_amount
            )
        ],
        total="1120",
        issued_at="2025-12-15T12:00:00+05:00",
        vat_total=vat_amount,
    )

    assert checks_of(document)["VAT_AMOUNT"]["result"] == result


def test_vat_amount_must_be_zero_without_vat(make_document):
    document = make_receipt(
        make_document,
        [receipt_line(vat_rate="novat", vat_amount="5")],
        total="100",
    )

    assert checks_of(document)["VAT_AMOUNT"]["result"] == "failed"


def test_receipt_vat_total_equals_the_sum_of_line_vat(make_document):
    document = make_receipt(
        make_document,
        [
            receipt_line(
                price="1120", amount="1120", vat_rate="vat12", vat_amount="120"
            ),
            receipt_line(price="560", amount="560", vat_rate="vat12", vat_amount="60"),
        ],
        total="1680",
        issued_at="2025-12-15T12:00:00+05:00",
        vat_total="170",
    )

    check = checks_of(document)["VAT_AMOUNT"]

    assert check["result"] == "failed"
    assert "fields.vat_total" in check["fields"]


def test_z2_vat_rate_date(make_document):
    line = {
        "name": "Бумага",
        "qty_released": "1",
        "price": "1120",
        "amount_with_vat": "1120",
        "vat_amount": "120",
        "vat_rate": "vat12",
    }

    assert (
        checks_of(make_z2(make_document, [line]))["VAT_RATE_DATE"]["result"] == "failed"
    )
    assert (
        checks_of(make_z2(make_document, [line], doc_date="2025-12-31"))[
            "VAT_RATE_DATE"
        ]["result"]
        == "passed"
    )


# --- БИН/ИИН, дата, сумма прописью, QR ---------------------------------------------------


@pytest.mark.parametrize(
    ("seller_bin", "result"),
    [("000740001307", "passed"), ("000740001308", "failed"), (None, "skipped")],
    ids=["valid", "wrong-check-digit", "absent"],
)
def test_bin_checksum(make_document, seller_bin, result):
    fields = {} if seller_bin is None else {"seller_bin": seller_bin}

    document = make_receipt(make_document, [receipt_line()], total="100", **fields)

    check = checks_of(document)["BIN_CHECKSUM"]

    assert check["result"] == result
    if result == "failed":
        assert check["fields"] == ["fields.seller_bin"]


def test_z2_bin_checksum_uses_the_organization_bin(make_document):
    document = make_z2(make_document, org_bin="000740001308")

    assert checks_of(document)["BIN_CHECKSUM"]["fields"] == ["fields.org_bin"]


@pytest.mark.parametrize(
    ("issued_at", "result"),
    [
        ("2014-12-31T12:00:00+05:00", "failed"),
        ("2015-01-01T12:00:00+05:00", "passed"),
        ("2099-01-01T12:00:00+05:00", "failed"),
    ],
    ids=["before-2015", "first-day", "far-future"],
)
def test_date_range(make_document, issued_at, result):
    document = make_receipt(
        make_document, [receipt_line()], total="100", issued_at=issued_at
    )

    assert checks_of(document)["DATE_RANGE"]["result"] == result


def test_date_range_allows_tomorrow_but_not_the_day_after(make_document):
    now = datetime.now(APP_TZ)

    tomorrow = make_receipt(
        make_document,
        [receipt_line()],
        total="100",
        issued_at=(now + timedelta(days=1)).replace(microsecond=0).isoformat(),
    )
    later = make_receipt(
        make_document,
        [receipt_line()],
        total="100",
        issued_at=(now + timedelta(days=3)).replace(microsecond=0).isoformat(),
    )

    assert checks_of(tomorrow)["DATE_RANGE"]["result"] == "passed"
    assert checks_of(later)["DATE_RANGE"]["result"] == "failed"


@pytest.mark.parametrize(
    ("words", "total", "result"),
    [
        ("Сто двадцать тысяч тенге 00 тиын", "120000", "passed"),
        ("Сто двадцать тысяч тенге 00 тиын", "121000", "failed"),
        ("жүз жиырма мың теңге", "120000", "passed"),
        ("абракадабра", "120000", "failed"),
        ("Сто двадцать тысяч тенге 00 тыйын", "120000", "passed"),
    ],
    ids=["match", "mismatch", "kazakh", "not-parsable", "tyiyn-spelling"],
)
def test_z2_amount_in_words(make_document, words, total, result):
    document = make_z2(
        make_document, amount_in_words=words, total_amount_with_vat=total
    )

    check = checks_of(document)["WORDS_MATCH"]

    assert check["result"] == result
    if words == "абракадабра":
        assert check["message"] == "Не удалось разобрать сумму прописью"


@pytest.mark.parametrize(
    ("total_qty", "result"),
    [("10", "passed"), ("11", "failed")],
    ids=["match", "mismatch"],
)
def test_z2_quantity_in_words(make_document, total_qty, result):
    document = make_z2(
        make_document, qty_in_words="Десять", total_qty_released=total_qty
    )

    assert checks_of(document)["WORDS_MATCH"]["result"] == result


@pytest.mark.parametrize(
    ("words", "total_qty", "result"),
    [
        ("Девяносто две целых пять десятых", "92.5", "passed"),
        ("Две тысячи сто тринадцать целых двадцать пять сотых", "2113.25", "passed"),
        ("Девяносто две целых пять десятых", "92", "failed"),
    ],
    ids=["tenths", "hundredths", "mismatch"],
)
def test_z2_fractional_quantity_in_words(make_document, words, total_qty, result):
    document = make_z2(make_document, qty_in_words=words, total_qty_released=total_qty)

    assert checks_of(document)["WORDS_MATCH"]["result"] == result


def test_words_match_is_skipped_without_words_and_exists_only_for_z2(make_document):
    z2 = make_z2(make_document)
    receipt = make_receipt(make_document, [receipt_line()], total="100")

    assert checks_of(z2)["WORDS_MATCH"]["result"] == "skipped"
    assert "WORDS_MATCH" not in checks_of(receipt)
    assert "QR_MATCH" not in checks_of(z2)


def test_qr_match_is_skipped_until_qr_codes_are_read(make_document):
    document = make_receipt(make_document, [receipt_line()], total="100")

    assert checks_of(document)["QR_MATCH"]["result"] == "skipped"


# --- Дубликаты ---------------------------------------------------------------------------

SELLER = {"seller_bin": "000740001307", "receipt_number": "55"}


def make_sale(make_document, **fields):
    return make_receipt(
        make_document, [receipt_line()], total="100", **{**SELLER, **fields}
    )


def test_only_the_later_document_is_marked_as_duplicate(make_document):
    original = make_sale(make_document)
    copy = make_sale(make_document)

    assert checks_of(original)["DUPLICATE"]["result"] == "passed"

    check = checks_of(copy)["DUPLICATE"]
    assert check["result"] == "failed"
    assert check["message"] == f"Похоже на дубликат документа №{original['id']}"
    assert check["details"] == {"document_ids": [original["id"]]}
    assert copy["warnings_count"] == 1


def test_same_fiscal_sign_means_duplicate_even_without_seller(make_document):
    first = make_receipt(make_document, [receipt_line()], total="100", fiscal_sign="9")
    second = make_receipt(make_document, [receipt_line()], total="999", fiscal_sign="9")

    assert checks_of(first)["DUPLICATE"]["result"] == "passed"
    assert checks_of(second)["DUPLICATE"]["result"] == "failed"


def test_different_receipts_of_one_seller_are_not_duplicates(make_document):
    make_sale(make_document)

    other_number = make_sale(make_document, receipt_number="56")
    other_total = make_receipt(make_document, [receipt_line()], total="200", **SELLER)

    assert checks_of(other_number)["DUPLICATE"]["result"] == "passed"
    assert checks_of(other_total)["DUPLICATE"]["result"] == "passed"


def test_duplicate_is_skipped_when_there_is_nothing_to_compare(make_document):
    document = make_receipt(make_document, [receipt_line()], total="100")

    assert checks_of(document)["DUPLICATE"]["result"] == "skipped"


def test_duplicates_are_not_found_among_other_users_documents(
    client, make_document, create_user_and_return_auth
):
    make_sale(make_document)
    client.headers.update(create_user_and_return_auth(email="other@mail.com"))

    mine = make_sale(make_document)

    assert checks_of(mine)["DUPLICATE"]["result"] == "passed"


def test_confirmed_original_still_counts(make_document, sql):
    original = make_sale(make_document)
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (original["id"],))

    copy = make_sale(make_document)

    assert checks_of(copy)["DUPLICATE"]["result"] == "failed"


def test_z2_duplicate_is_organization_number_and_date(make_document):
    first = make_z2(make_document, org_bin="000740001307")
    second = make_z2(make_document, org_bin="000740001307")
    other_date = make_z2(make_document, org_bin="000740001307", doc_date="2026-03-16")

    assert checks_of(first)["DUPLICATE"]["result"] == "passed"
    assert checks_of(second)["DUPLICATE"]["result"] == "failed"
    assert checks_of(other_date)["DUPLICATE"]["result"] == "passed"


def test_z2_without_bin_is_compared_by_organization_name(make_document):
    make_z2(make_document, org_name="ТОО Ромашка")

    copy = make_z2(make_document, org_name="тоо ромашка")

    assert checks_of(copy)["DUPLICATE"]["result"] == "failed"


def test_warning_disappears_when_the_original_is_deleted(client, make_document):
    original = make_sale(make_document)
    copy = make_sale(make_document)
    assert checks_of(copy)["DUPLICATE"]["result"] == "failed"

    assert client.delete(f"/documents/{original['id']}").status_code == 204

    refreshed = client.get(f"/documents/{copy['id']}").json()
    assert checks_of(refreshed)["DUPLICATE"]["result"] == "passed"
    assert refreshed["warnings_count"] == 0
    # Пересчёт проверок не правка документа.
    assert refreshed["version"] == copy["version"]


def test_editing_an_earlier_document_can_make_a_later_one_a_duplicate(
    client, make_document
):
    earlier = make_sale(make_document, receipt_number="1")
    later = make_sale(make_document, receipt_number="2")
    assert checks_of(later)["DUPLICATE"]["result"] == "passed"

    client.patch(
        f"/documents/{earlier['id']}",
        json={"version": 1, "fields": {"receipt_number": "2"}},
    )

    refreshed = client.get(f"/documents/{later['id']}").json()
    assert checks_of(refreshed)["DUPLICATE"]["result"] == "failed"

    client.patch(
        f"/documents/{earlier['id']}",
        json={"version": 2, "fields": {"receipt_number": "3"}},
    )

    refreshed = client.get(f"/documents/{later['id']}").json()
    assert checks_of(refreshed)["DUPLICATE"]["result"] == "passed"


# --- Вычисляемые значения (источник computed) ---------------------------------------------


def field_of(document: dict, code: str) -> dict:
    return document["fields"][code]


def test_empty_receipt_total_is_computed_and_highlighted_as_doubtful(make_document):
    document = make_receipt(
        make_document,
        [
            receipt_line(price="300", amount="300"),
            receipt_line(price="210", amount="210"),
        ],
        discount="10",
    )

    total = field_of(document, "total")

    assert total["value"] == "500.00"
    assert total["source"] == "computed"
    assert total["confidence"] == 0.5
    # Жёлтое поле считается замечанием, но подтверждение не блокирует.
    assert document["warnings_count"] == 1
    assert checks_of(document)["REQUIRED_FIELDS"]["result"] == "passed"
    assert checks_of(document)["LINES_TOTAL"]["result"] == "passed"


def test_entered_total_is_never_replaced(make_document):
    document = make_receipt(
        make_document, [receipt_line(amount="510", price="510")], total="500"
    )

    total = field_of(document, "total")

    assert (total["value"], total["source"]) == ("500.00", "user")
    assert checks_of(document)["LINES_TOTAL"]["result"] == "failed"


def test_computed_total_follows_the_lines(client, make_document):
    document = make_receipt(make_document, [receipt_line(amount="100")])
    line_id = document["lines"][0]["id"]

    response = client.patch(
        f"/documents/{document['id']}",
        json={
            "version": 1,
            "lines": [
                {
                    "id": line_id,
                    "name": "Товар",
                    "quantity": 1,
                    "price": 250,
                    "amount": 250,
                }
            ],
        },
    )

    assert field_of(response.json(), "total")["value"] == "250.00"
    # Вычисленное значение не правка пользователя: в журнале только его изменение строки.
    paths = [
        e["field_path"] for e in client.get(f"/documents/{document['id']}/audit").json()
    ]
    assert "fields.total" not in paths


def test_total_is_not_computed_when_a_line_has_no_amount(make_document):
    document = make_receipt(
        make_document, [receipt_line(amount="100"), {"name": "Без суммы"}]
    )

    assert field_of(document, "total")["value"] is None


def test_erased_total_is_computed_again(client, make_document):
    document = make_receipt(make_document, [receipt_line(amount="100")], total="90")

    response = client.patch(
        f"/documents/{document['id']}", json={"version": 1, "fields": {"total": None}}
    )

    total = field_of(response.json(), "total")
    assert (total["value"], total["source"]) == ("100.00", "computed")


def test_sending_a_computed_total_accepts_it_as_entered(client, make_document):
    document = make_receipt(make_document, [receipt_line(amount="100")])
    assert document["warnings_count"] == 1

    response = client.patch(
        f"/documents/{document['id']}",
        json={"version": 1, "fields": {"total": "100"}},
    )

    accepted = response.json()
    total = field_of(accepted, "total")
    assert (total["source"], total["confidence"]) == ("user", 1.0)
    assert accepted["warnings_count"] == 0

    # Теперь итог закреплён: правка строки его не двигает.
    line_id = accepted["lines"][0]["id"]
    again = client.patch(
        f"/documents/{document['id']}",
        json={
            "version": accepted["version"],
            "lines": [
                {
                    "id": line_id,
                    "name": "Товар",
                    "quantity": 1,
                    "price": 250,
                    "amount": 250,
                }
            ],
        },
    ).json()
    assert field_of(again, "total")["value"] == "100.00"
    assert checks_of(again)["LINES_TOTAL"]["result"] == "failed"


def test_z2_totals_are_computed_without_a_warning(make_document):
    lines = [
        {
            "name": "А",
            "qty_to_release": "2",
            "qty_released": "2",
            "price": "560",
            "amount_with_vat": "1120",
            "vat_amount": "120",
        },
        {
            "name": "Б",
            "qty_to_release": "1",
            "qty_released": "1",
            "price": "560",
            "amount_with_vat": "560",
            "vat_amount": "60",
        },
    ]

    document = make_z2(make_document, lines, doc_date="2025-12-15")

    for code, value in {
        "total_qty_to_release": "3.000",
        "total_qty_released": "3.000",
        "total_amount_with_vat": "1680.00",
        "total_vat": "180.00",
    }.items():
        item = field_of(document, code)
        assert (item["value"], item["source"], item["confidence"]) == (
            value,
            "computed",
            1.0,
        )
    assert checks_of(document)["REQUIRED_FIELDS"]["result"] == "passed"
    assert document["warnings_count"] == 0


def test_z2_total_is_not_computed_when_a_line_lacks_the_value(make_document):
    lines = [
        {
            "name": "А",
            "qty_released": "1",
            "price": "100",
            "amount_with_vat": "100",
            "vat_amount": "0",
        },
        {"name": "Б", "qty_released": "1", "price": "100", "amount_with_vat": "100"},
    ]

    document = make_z2(make_document, lines)

    assert field_of(document, "total_amount_with_vat")["value"] == "200.00"
    assert field_of(document, "total_vat")["value"] is None


@pytest.mark.parametrize(
    ("doc_date", "amount", "vat_amount", "expected"),
    [
        ("2025-12-15", "1120", "120", "vat12"),
        ("2026-03-15", "1160", "160", "vat16"),
        ("2026-03-15", "1050", "50", "vat5"),
        ("2025-12-15", "1120", "119.50", "vat12"),
        ("2026-03-15", "1000", "0", "vat0"),
        ("2026-03-15", "1000", None, "novat"),
        ("2026-03-15", "1000", "77", None),
    ],
    ids=[
        "12-before",
        "16-after",
        "5-percent",
        "within-half-point",
        "zero",
        "dash",
        "no-rate-close",
    ],
)
def test_z2_line_vat_rate_is_derived_from_the_amounts(
    make_document, doc_date, amount, vat_amount, expected
):
    line = {
        "name": "А",
        "qty_released": "1",
        "price": amount,
        "amount_with_vat": amount,
    }
    if vat_amount is not None:
        line["vat_amount"] = vat_amount

    document = make_z2(make_document, [line], doc_date=doc_date)

    rate = document["lines"][0]["fields"]["vat_rate"]
    assert rate["value"] == expected
    if expected:
        assert rate["source"] == "computed"


def test_entered_vat_rate_is_not_replaced(make_document):
    line = {
        "name": "А",
        "qty_released": "1",
        "price": "1120",
        "amount_with_vat": "1120",
        "vat_amount": "120",
        "vat_rate": "vat0",
    }

    document = make_z2(make_document, [line], doc_date="2025-12-15")

    rate = document["lines"][0]["fields"]["vat_rate"]
    assert (rate["value"], rate["source"]) == ("vat0", "user")
    assert checks_of(document)["VAT_AMOUNT"]["result"] == "failed"


@pytest.mark.parametrize(
    ("price", "amount", "expected"),
    [("112", "112", True), ("100", "112", False)],
    ids=["price-with-vat", "price-without-vat"],
)
def test_z2_prices_include_vat_is_derived_from_the_lines(
    make_document, price, amount, expected
):
    line = {
        "name": "А",
        "qty_released": "1",
        "price": price,
        "amount_with_vat": amount,
        "vat_amount": "12",
    }

    document = make_z2(make_document, [line], doc_date="2025-12-15")

    item = field_of(document, "prices_include_vat")
    assert (item["value"], item["source"]) == (expected, "computed")
    assert checks_of(document)["LINE_ARITHMETIC"]["result"] == "passed"
