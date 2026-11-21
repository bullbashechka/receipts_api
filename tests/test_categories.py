from fastapi.testclient import TestClient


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
