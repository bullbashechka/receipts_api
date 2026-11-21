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
    with psycopg.connect(DATABASE_URL) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM vat_rates")
        cur.executemany(
            f"INSERT INTO vat_rates ({columns}) VALUES (%s, %s, %s, %s, %s)", saved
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


def test_manage_adds_a_rate_without_percent(client: TestClient, capsys):
    code, _, err = run(capsys, "add", "--code", "exempt", "--name", "Освобождён")

    assert (code, err) == (0, "")
    (added,) = [rate for rate in get_rates(client) if rate["code"] == "exempt"]
    assert added["percent"] is None
    assert added["valid_from"] is None


@pytest.mark.parametrize(
    "args, message",
    [
        pytest.param(
            ["add", "--code", "vat16", "--name", "дубль", "--percent", "16"],
            "уже существует",
            id="duplicate_code",
        ),
        pytest.param(
            ["add", "--code", "Vat 10", "--name", "x"],
            "код",
            id="code_with_space_and_capital",
        ),
        pytest.param(
            ["add", "--code", "a" * 21, "--name", "x"], "код", id="code_too_long"
        ),
        pytest.param(
            ["add", "--code", "bad", "--name", "x", "--percent", "101"],
            "процент",
            id="percent_over_100",
        ),
        pytest.param(
            ["add", "--code", "bad", "--name", "x", "--percent", "-1"],
            "процент",
            id="negative_percent",
        ),
        pytest.param(
            ["add", "--code", "bad", "--name", "x", "--percent", "10.123"],
            "процент",
            id="percent_three_decimals",
        ),
        pytest.param(
            [
                "add",
                "--code",
                "bad",
                "--name",
                "x",
                "--from",
                "2026-02-01",
                "--to",
                "2026-01-01",
            ],
            "раньше",
            id="ends_before_it_starts",
        ),
        pytest.param(
            ["add", "--code", "bad", "--name", "   "], "название", id="blank_name"
        ),
    ],
)
def test_manage_add_rejects_invalid(client: TestClient, capsys, args, message):
    code, out, err = run(capsys, *args)

    assert code == 1
    assert out == ""
    assert message in err
    assert get_rates(client) == SEEDED


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["add", "--code", "x", "--name", "x", "--from", "2026-13-01"]),
        pytest.param(["add", "--code", "x", "--name", "x", "--percent", "abc"]),
        pytest.param(["add", "--name", "x"], id="no_code"),
        pytest.param(["close", "--code", "vat16"], id="close_without_date"),
    ],
)
def test_manage_rejects_malformed_arguments(args):
    with pytest.raises(SystemExit) as exit_info:
        manage.main(["vat-rates", *args])

    assert exit_info.value.code == 2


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
        pytest.param(
            ["close", "--code", "vat16", "--to", "2025-12-31"],
            "раньше",
            id="before_it_starts",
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
        pytest.param(date(2025, 12, 15), {"vat12", "vat0", "novat"}, id="before_2026"),
        pytest.param(
            date(2025, 12, 31), {"vat12", "vat0", "novat"}, id="last_day_of_12_percent"
        ),
        pytest.param(
            date(2026, 1, 1),
            {"vat16", "vat5", "vat0", "novat"},
            id="first_day_of_16_percent",
        ),
        pytest.param(
            date(2026, 2, 15), {"vat16", "vat5", "vat0", "novat"}, id="february_2026"
        ),
    ],
)
def test_active_vat_rates_on_a_date(on_date, expected):
    active = active_vat_rates(rates_from_prd(), on_date)

    assert {rate.code for rate in active} == expected
