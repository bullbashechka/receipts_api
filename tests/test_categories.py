import pytest
from fastapi.testclient import TestClient

import manage


def test_create_category(client: TestClient):

    response = client.post(
        "/categories",
        json={"name": "тест"},
    )

    data = response.json()

    assert response.status_code == 201
    assert data["name"] == "тест"
    assert data["id"] > 0


def test_create_category_duplicate(client: TestClient, make_category):
    make_category(name="тест")

    response = client.post(
        "/categories",
        json={"name": "тест"},
    )

    assert response.status_code == 409
    assert "detail" in response.json()


# --- manage.py categories: новые категории добавляет администратор (PRD §6.14) ---


def run_manage(*args: str) -> int:
    return manage.main(["categories", *args])


def test_manage_adds_a_category_that_the_api_then_lists(client: TestClient, capsys):
    assert run_manage("add", "--name", "  Канцтовары ") == 0

    assert "Канцтовары" in capsys.readouterr().out
    names = [category["name"] for category in client.get("/categories").json()]
    assert "Канцтовары" in names


def test_manage_lists_the_categories(make_category, capsys):
    make_category("Аренда")

    assert run_manage("list") == 0

    assert "Аренда" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("name", "message"),
    [
        pytest.param("   ", "Пустое название", id="blank"),
        pytest.param("я" * 101, "длиннее 100", id="too_long"),
    ],
)
def test_manage_add_rejects_a_bad_name(capsys, name, message):
    assert run_manage("add", "--name", name) == 1

    assert message in capsys.readouterr().err


def test_manage_add_refuses_a_duplicate(make_category, capsys):
    make_category("Аренда")

    assert run_manage("add", "--name", "Аренда") == 1

    assert "уже существует" in capsys.readouterr().err
