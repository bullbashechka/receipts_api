"""Ограничение частоты запросов (PRD §7.10)."""

import ipaddress
import logging
import re

import pytest
from fastapi.testclient import TestClient

import limits
from api import app

WAIT = r"(\d+ (секунд[уы]?|минут[уы]?))"


def login(
    client: TestClient,
    email: str = "example@mail.com",
    password: str = "password-example",
):
    return client.post("/auth/login", json={"email": email, "password": password})


def assert_refused(response, text: str, window: int) -> None:
    assert response.status_code == 429, response.text
    assert re.fullmatch(f"{text}, повторите через {WAIT}", response.json()["detail"])
    assert 1 <= int(response.headers["Retry-After"]) <= window


# ---------- Вход ----------


@pytest.mark.no_auth
def test_the_sixth_failed_login_in_a_minute_is_refused(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()

    for _ in range(5):
        assert login(client, password="wrong-password").status_code == 401

    assert_refused(
        login(client, password="wrong-password"), "Слишком много запросов", 60
    )


@pytest.mark.no_auth
def test_a_blocked_login_refuses_even_the_right_password(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()
    for _ in range(5):
        login(client, password="wrong-password")

    assert login(client).status_code == 429


@pytest.mark.no_auth
def test_successful_logins_do_not_spend_the_pair_limit(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()
    for _ in range(4):
        login(client, password="wrong-password")

    for _ in range(8):
        assert login(client).status_code == 200

    assert login(client, password="wrong-password").status_code == 401
    assert login(client).status_code == 429


@pytest.mark.no_auth
def test_a_block_for_one_address_and_email_leaves_the_others_alone(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()
    create_user_and_return_login(email="second@mail.com")
    for _ in range(5):
        login(client, password="wrong-password")

    assert login(client, email="second@mail.com").status_code == 200
    elsewhere = TestClient(app, client=("203.0.113.7", 40000))
    assert login(elsewhere).status_code == 200


@pytest.mark.no_auth
def test_one_address_gets_twenty_login_attempts_a_minute(client: TestClient):
    for number in range(20):
        assert login(client, email=f"guess{number}@mail.com").status_code == 401

    assert_refused(
        login(client, email="guess20@mail.com"), "Слишком много запросов", 60
    )


@pytest.mark.no_auth
def test_without_redis_logins_are_not_limited_and_it_is_logged(
    client: TestClient, redis_down, caplog
):
    with caplog.at_level(logging.WARNING, logger="limits"):
        codes = {login(client, password="wrong-password").status_code for _ in range(8)}

    assert codes == {401}
    assert "лимит не проверен: Redis недоступен" in caplog.messages


# ---------- Адрес клиента ----------


def guess(client: TestClient, number: int, forwarded: str):
    return client.post(
        "/auth/login",
        json={"email": f"guess{number}@mail.com", "password": "password-example"},
        headers={"X-Forwarded-For": forwarded},
    )


@pytest.mark.no_auth
def test_a_forwarded_address_from_a_stranger_is_ignored(client: TestClient):
    for number in range(20):
        assert guess(client, number, f"203.0.113.{number}").status_code == 401

    assert guess(client, 20, "203.0.113.200").status_code == 429


@pytest.mark.no_auth
def test_a_trusted_proxy_passes_the_real_address(client: TestClient, monkeypatch):
    monkeypatch.setattr(
        limits, "TRUSTED_PROXIES", (ipaddress.ip_network("10.0.0.0/8"),)
    )
    proxy = TestClient(app, client=("10.0.0.2", 40000))

    # Разные клиенты за прокси считаются порознь.
    for number in range(21):
        assert guess(proxy, number, f"203.0.113.{number}").status_code == 401

    for number in range(20):
        guess(proxy, 100 + number, "198.51.100.1")
    # Учитывается крайний справа посторонний адрес: приписанный клиентом слева не помогает.
    assert guess(proxy, 200, "1.2.3.4, 198.51.100.1, 10.0.0.3").status_code == 429


# ---------- Регистрация ----------


@pytest.mark.no_auth
def test_one_address_gets_ten_registrations_an_hour(client: TestClient):
    for number in range(10):
        response = client.post(
            "/auth/register",
            json={"email": f"new{number}@mail.com", "password": "password-example"},
        )
        assert response.status_code == 201

    response = client.post(
        "/auth/register",
        json={"email": "one-more@mail.com", "password": "password-example"},
    )

    assert response.status_code == 429
    assert (
        response.json()["detail"] == "Слишком много запросов, повторите через 60 минут"
    )
    assert 3500 < int(response.headers["Retry-After"]) <= 3600


# ---------- Тексты ----------


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "1 секунду"),
        (21, "21 секунду"),
        (2, "2 секунды"),
        (11, "11 секунд"),
        (60, "1 минуту"),
        (61, "2 минуты"),
        (660, "11 минут"),
        (3600, "60 минут"),
    ],
    ids=str,
)
def test_wait_text_is_seconds_under_a_minute_and_minutes_after(seconds, text):
    assert limits.wait_text(seconds) == text
