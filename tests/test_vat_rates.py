"""Справочник ставок НДС (задача 1.4): API, команда manage.py и выбор действующей ставки."""

from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from fastapi.testclient import TestClient

import manage
from config import DATABASE_URL
from documents import active_vat_rates
from models import VatRateOut

SEEDED = [
    {
        "code": "vat16",
        "name": "16%",
        "percent": "16.00",
        "valid_from": "2026-01-01",
        "valid_to": None,
    },
    {
        "code": "vat12",
        "name": "12%",
        "percent": "12.00",
        "valid_from": None,
        "valid_to": "2025-12-31",
    },
    {
        "code": "vat5",
        "name": "5% (медикаменты и медицинские услуги)",
        "percent": "5.00",
        "valid_from": "2026-01-01",
        "valid_to": None,
    },
    {
        "code": "vat0",
        "name": "0%",
        "percent": "0.00",
        "valid_from": None,
        "valid_to": None,
    },
    {
        "code": "novat",
        "name": "Без НДС",
        "percent": None,
        "valid_from": None,
        "valid_to": None,
    },
]


@pytest.fixture(autouse=True)
def restore_vat_rates() -> Iterator[None]:
    """Тесты добавляют и закрывают ставки, а справочник общий: после теста возвращаем как было."""
    columns = "code, name, percent, valid_from, valid_to"
    with psycopg.connect(DATABASE_URL) as conn:
        saved = conn.execute(f"SELECT {columns} FROM vat_rates").fetchall()
    yield
    # Не DELETE всей таблицы: на ставки ссылаются строки документов (внешний ключ), а они
    # остаются до очистки перед следующим тестом.
    with psycopg.connect(DATABASE_URL) as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM vat_rates WHERE code <> ALL(%s)", ([r[0] for r in saved],)
        )
        cur.executemany(
            f"""
            INSERT INTO vat_rates ({columns}) VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (code) DO UPDATE SET name = excluded.name,
                percent = excluded.percent, valid_from = excluded.valid_from,
                valid_to = excluded.valid_to
            """,
            saved,
        )


def get_rates(client: TestClient) -> list[dict]:
    response = client.get("/vat-rates")
    assert response.status_code == 200
    return response.json()


@pytest.mark.no_auth
def test_list_vat_rates_without_authorization(client: TestClient):
    response = client.get("/vat-rates")

    assert response.status_code == 200
    assert response.json() == SEEDED


def run(capsys, *args: str) -> tuple[int, str, str]:
    code = manage.main(["vat-rates", *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_manage_lists_rates(capsys):
    code, out, err = run(capsys, "list")

    assert code == 0
    assert err == ""
    for rate in SEEDED:
        assert rate["code"] in out
    (vat12_line,) = [line for line in out.splitlines() if "vat12" in line]
    assert "2025-12-31" in vat12_line


def test_manage_adds_a_rate(client: TestClient, capsys):
    code, out, err = run(
        capsys,
        "add",
        "--code",
        "vat10",
        "--name",
        "10%",
        "--percent",
        "10",
        "--from",
        "2027-01-01",
    )

    assert (code, err) == (0, "")
    assert "vat10" in out
    assert {
        "code": "vat10",
        "name": "10%",
        "percent": "10.00",
        "valid_from": "2027-01-01",
        "valid_to": None,
    } in get_rates(client)


@pytest.mark.parametrize(
    "args, message",
    [
        pytest.param(
            ["add", "--code", "vat16", "--name", "дубль", "--percent", "16"],
            "уже существует",
            id="duplicate_code",
        ),
        pytest.param(
            ["add", "--code", "bad", "--name", "x", "--percent", "101"],
            "процент",
            id="percent_over_100",
        ),
    ],
)
def test_manage_add_rejects_invalid(client: TestClient, capsys, args, message):
    code, out, err = run(capsys, *args)

    assert code == 1
    assert out == ""
    assert message in err
    assert get_rates(client) == SEEDED


def test_manage_closes_a_rate(client: TestClient, capsys):
    code, out, err = run(capsys, "close", "--code", "vat16", "--to", "2026-12-31")

    assert (code, err) == (0, "")
    assert "vat16" in out
    (closed,) = [rate for rate in get_rates(client) if rate["code"] == "vat16"]
    assert closed["valid_to"] == "2026-12-31"


@pytest.mark.parametrize(
    "args, message",
    [
        pytest.param(
            ["close", "--code", "nonexistent", "--to", "2026-12-31"],
            "не найдена",
            id="unknown_code",
        ),
    ],
)
def test_manage_close_rejects_invalid(client: TestClient, capsys, args, message):
    code, out, err = run(capsys, *args)

    assert code == 1
    assert out == ""
    assert message in err
    assert get_rates(client) == SEEDED


def rates_from_prd() -> list[VatRateOut]:
    return [VatRateOut(**rate) for rate in SEEDED]  # type: ignore[arg-type]


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "on_date, expected",
    [
        pytest.param(
            date(2025, 12, 31), {"vat12", "vat0", "novat"}, id="last_day_of_12_percent"
        ),
        pytest.param(
            date(2026, 1, 1),
            {"vat16", "vat5", "vat0", "novat"},
            id="first_day_of_16_percent",
        ),
    ],
)
def test_active_vat_rates_on_a_date(on_date, expected):
    active = active_vat_rates(rates_from_prd(), on_date)

    assert {rate.code for rate in active} == expected


def make_vat12_receipt(make_document) -> dict:
    return make_document(
        "receipt",
        {"issued_at": "2025-12-15T12:00:00+05:00", "total": "1120"},
        [
            {
                "name": "Товар",
                "price": "1120",
                "amount": "1120",
                "vat_rate": "vat12",
                "vat_amount": "120",
            }
        ],
    )


def vat_rate_date_check(document: dict) -> dict:
    return next(c for c in document["checks"] if c["code"] == "VAT_RATE_DATE")


def test_closing_a_rate_rechecks_documents_waiting_for_review(
    client: TestClient, make_document
):
    document = make_vat12_receipt(make_document)
    assert vat_rate_date_check(document)["result"] == "passed"

    # Ставку закрыли раньше даты чека: у чека замечание, хотя сам он не менялся.
    assert (
        manage.main(["vat-rates", "close", "--code", "vat12", "--to", "2025-11-30"])
        == 0
    )

    refreshed = client.get(f"/documents/{document['id']}").json()
    assert vat_rate_date_check(refreshed)["result"] == "failed"
    assert refreshed["warnings_count"] == 1
    assert refreshed["version"] == document["version"]


def test_changing_rates_does_not_touch_confirmed_documents(
    client: TestClient, make_document, sql
):
    document = make_vat12_receipt(make_document)
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (document["id"],))

    assert (
        manage.main(["vat-rates", "close", "--code", "vat12", "--to", "2025-11-30"])
        == 0
    )

    refreshed = client.get(f"/documents/{document['id']}").json()
    assert vat_rate_date_check(refreshed)["result"] == "passed"
