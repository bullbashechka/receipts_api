"""Привязка Telegram из веб-приложения: /telegram/link-code и /telegram/link (PRD §6.2)."""

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

import deps
from telegram import TelegramClient


def code_of(deep_link: str) -> str:
    return parse_qs(urlsplit(deep_link).query)["start"][0]


def link_telegram(sql, client: TestClient, telegram_id: int = 500) -> int:
    """Привязка прямо в базе, как её оставляет бот. Возвращает id пользователя."""
    user_id = client.get("/me").json()["id"]
    sql(
        "INSERT INTO telegram_links (user_id, telegram_user_id, chat_id, username) "
        "VALUES (%s, %s, %s, 'nurlan')",
        (user_id, telegram_id, telegram_id),
    )
    return user_id


@pytest.fixture
def bot_not_configured(monkeypatch) -> None:
    monkeypatch.setattr(
        deps, "telegram_client", TelegramClient(token="", base_url="https://t.test")
    )


def test_a_link_code_comes_as_a_deep_link_with_a_qr_code(client: TestClient, sql):
    before = datetime.now(UTC)

    response = client.post("/telegram/link-code")

    assert response.status_code == 200
    body = response.json()
    assert body["deep_link"].startswith("https://t.me/receipts_test_bot?start=")
    code = code_of(body["deep_link"])
    assert len(code) == 32
    expires_at = datetime.fromisoformat(body["expires_at"])
    assert timedelta(minutes=14) < expires_at - before < timedelta(minutes=16)
    # Обратный отсчёт на экране не зависит от часов компьютера.
    assert body["expires_in"] == 900
    # Картинку интерфейс показывает как есть: это data: с SVG.
    assert body["qr"].startswith("data:image/svg+xml")
    assert "<svg" in unquote(body["qr"].split(",", 1)[1]) or "<svg" in (
        base64.b64decode(body["qr"].split(",", 1)[1]).decode()
    )
    # В базе только хэш кода.
    ((stored,),) = sql("SELECT code_hash FROM telegram_link_codes")
    assert stored == hashlib.sha256(code.encode()).hexdigest()
    assert code not in stored


def test_a_new_code_replaces_the_previous_one(client: TestClient, sql):
    first = code_of(client.post("/telegram/link-code").json()["deep_link"])
    second = code_of(client.post("/telegram/link-code").json()["deep_link"])

    rows = sql("SELECT code_hash FROM telegram_link_codes")

    assert first != second
    assert rows == [(hashlib.sha256(second.encode()).hexdigest(),)]


@pytest.mark.scenario(
    "Коды привязки Telegram",
    "Не больше 10 в час на пользователя",
    prd="7.10",
)
def test_the_eleventh_link_code_in_an_hour_is_refused(client: TestClient):
    for _ in range(10):
        assert client.post("/telegram/link-code").status_code == 200

    response = client.post("/telegram/link-code")

    assert response.status_code == 429
    assert (
        response.json()["detail"] == "Слишком много запросов, повторите через 60 минут"
    )
    assert 3500 < int(response.headers["Retry-After"]) <= 3600


def test_without_a_bot_there_is_no_code_and_meta_says_so(
    client: TestClient, bot_not_configured, sql
):
    response = client.post("/telegram/link-code")

    assert response.status_code == 503
    assert response.json()["detail"] == "Telegram-бот не настроен"
    assert sql("SELECT count(*) FROM telegram_link_codes") == [(0,)]
    assert client.get("/meta").json()["telegram_enabled"] is False


def test_meta_says_the_bot_is_configured(client: TestClient):
    assert client.get("/meta").json()["telegram_enabled"] is True


def test_the_link_state_before_and_after_linking(client: TestClient, sql):
    assert client.get("/telegram/link").json() == {
        "linked": False,
        "telegram_username": None,
        "linked_at": None,
    }

    link_telegram(sql, client)
    body = client.get("/telegram/link").json()

    assert body["linked"] is True
    assert body["telegram_username"] == "nurlan"
    assert body["linked_at"] is not None


def test_unlinking_removes_the_link_cancels_notifications_and_is_logged(
    client: TestClient, sql
):
    user_id = link_telegram(sql, client)
    sql(
        "INSERT INTO notifications_outbox (user_id, document_id, event_key, kind) "
        "VALUES (%s, 1, 'result', 'recognized')",
        (user_id,),
    )
    sql(
        "INSERT INTO notifications_outbox (event_key, kind, chat_id, text) "
        "VALUES ('reply:1', 'reply', 500, 'ответ в этот чат'), "
        "('reply:2', 'reply', 999, 'ответ в другой чат')"
    )

    response = client.delete("/telegram/link")

    assert response.status_code == 204
    assert client.get("/telegram/link").json()["linked"] is False
    assert sql("SELECT event_key, status FROM notifications_outbox ORDER BY id") == [
        ("result", "cancelled"),
        ("reply:1", "cancelled"),
        ("reply:2", "pending"),
    ]
    assert sql("SELECT action, actor, owner_id FROM document_audit") == [
        ("telegram_unlinked", "user", user_id)
    ]


def test_unlinking_without_a_link_is_a_quiet_success(client: TestClient, sql):
    assert client.delete("/telegram/link").status_code == 204
    assert sql("SELECT count(*) FROM document_audit") == [(0,)]


def test_the_link_belongs_to_its_user_only(
    client: TestClient, sql, create_user_and_return_auth
):
    link_telegram(sql, client)
    stranger = create_user_and_return_auth(email="other@mail.com")

    assert client.get("/telegram/link", headers=stranger).json()["linked"] is False
    assert client.delete("/telegram/link", headers=stranger).status_code == 204
    assert client.get("/telegram/link").json()["linked"] is True
