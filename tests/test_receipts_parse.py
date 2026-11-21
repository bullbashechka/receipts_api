from decimal import Decimal

from fastapi.testclient import TestClient

import deps
from llm import LLMServiceError, ReceiptParseError
from models import ItemIn, ReceiptIn


def test_parse_receipt(client: TestClient, monkeypatch):

    async def fake_parse(text: str, categories: dict[str, int]) -> ReceiptIn:
        return ReceiptIn(
            shop="Магнум",
            total=Decimal(650),
            items=[
                ItemIn(
                    name="молоко",
                    price=Decimal(450),
                )
            ],
        )

    monkeypatch.setattr(deps.llm_client, "parse_receipt_text", fake_parse)

    response = client.post(
        "/receipts/parse",
        json={"text": "Магнум молоко 450 итог 650"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["shop"] == "Магнум"
    assert data["total"] == "650"
    assert len(data["items"]) == 1
    assert data["items"][0]["name"] == "молоко"
    assert data["items"][0]["price"] == "450"


def test_parse_receipt_parse_error(client: TestClient, monkeypatch):

    async def fake_parse_error_parse(
        text: str, categories: dict[str, int]
    ) -> ReceiptIn:
        raise ReceiptParseError("тест")

    monkeypatch.setattr(deps.llm_client, "parse_receipt_text", fake_parse_error_parse)

    response = client.post(
        "/receipts/parse",
        json={"text": "тестовый запрос"},
    )

    assert response.status_code == 422
    assert "detail" in response.json()
    assert response.json()["detail"] == "не удалось разобрать текст как чек"


def test_parse_receipt_service_error(client: TestClient, monkeypatch):

    async def fake_parse_error_service(
        text: str, categories: dict[str, int]
    ) -> ReceiptIn:
        raise LLMServiceError("тест")

    monkeypatch.setattr(deps.llm_client, "parse_receipt_text", fake_parse_error_service)

    response = client.post(
        "/receipts/parse",
        json={"text": "тестовый запрос"},
    )

    assert response.status_code == 503

    assert "detail" in response.json()


def test_parse_receipt_string_too_short_error(client: TestClient):

    response = client.post("/receipts/parse", json={"text": "abc"})

    assert response.status_code == 422

    data = response.json()

    assert "detail" in data
    assert len(data["detail"]) == 1
    assert data["detail"][0]["type"] == "string_too_short"


def test_parse_receipt_passes_categories(
    client: TestClient, monkeypatch, make_category
):
    created = make_category(name="еда")
    received = {}

    async def fake(text: str, categories: dict[str, int]) -> ReceiptIn:
        received["categories"] = categories
        return ReceiptIn(
            shop="магнум",
            items=[
                ItemIn(
                    name="молоко",
                    price=Decimal(100),
                    category_id=created["id"],
                )
            ],
        )

    monkeypatch.setattr(deps.llm_client, "parse_receipt_text", fake)

    client.post("/receipts/parse", json={"text": "магнум молоко 100"})

    assert received["categories"] == {"еда": created["id"]}
