import jwt
import pytest
from argon2 import extract_parameters
from fastapi.testclient import TestClient

import deps
from routers import auth as auth_router
from security import SECRET_KEY, create_access_token

valid_token = create_access_token(user_id=1)
replaced = valid_token[:-1] + ("a" if valid_token[-1] != "a" else "b")


@pytest.mark.no_auth
def test_register(client: TestClient):
    response = client.post(
        "/auth/register",
        json={
            "email": "email@email.com",
            "password": "Abcdefg123",
        },
    )

    assert response.status_code == 201

    data = response.json()

    assert data["email"] == "email@email.com"
    assert "id" in data
    assert "password_hash" not in data


@pytest.mark.no_auth
def test_register_upper_email(client: TestClient):
    response = client.post(
        "/auth/register",
        json={
            "email": "TEST@MAIL.COM",
            "password": "testpass",
        },
    )

    assert response.status_code == 201
    assert response.json()["email"] == "test@mail.com"


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "email, status_code",
    [
        pytest.param(
            ("a" * 91) + "@mail.com",
            201,
            id="max_len",
        ),
        pytest.param(
            ("a" * 92) + "@mail.com",
            422,
            id="out_of_max_len",
        ),
    ],
)
def test_mail_credentials_constraints(client: TestClient, email, status_code):
    response = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "testpass",
        },
    )

    assert response.status_code == status_code

    if status_code == 422:
        data = response.json()
        assert len(data["detail"]) == 1
        assert data["detail"][0]["loc"] == ["body", "email"]
        assert data["detail"][0]["type"] == "too_long"


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "password, status_code",
    [
        pytest.param(
            "12345678",
            201,
            id="min_len",
        ),
        pytest.param(
            "1234567",
            422,
            id="out_of_min_len",
        ),
        pytest.param(
            f"{'1' * 128}",
            201,
            id="max_len",
        ),
        pytest.param(
            f"{'1' * 129}",
            422,
            id="out_of_max_len",
        ),
    ],
)
def test_password_credentials_constraints(client: TestClient, password, status_code):
    response = client.post(
        "/auth/register",
        json={
            "email": "test@mail.com",
            "password": password,
        },
    )

    assert response.status_code == status_code
    if status_code == 422:
        assert response.json()["detail"][0]["loc"] == ["body", "password"]


@pytest.mark.no_auth
def test_login(client: TestClient):
    response_register = client.post(
        "/auth/register",
        json={
            "email": "test@mail.com",
            "password": "testpass",
        },
    )

    assert response_register.status_code == 201

    response_login = client.post(
        "/auth/login",
        json={
            "email": "test@mail.com",
            "password": "testpass",
        },
    )

    assert response_login.status_code == 200

    data_login = response_login.json()

    assert "access_token" in data_login
    assert "refresh_token" in data_login
    assert data_login["token_type"] == "bearer"

    authorization = {"Authorization": f"Bearer {data_login['access_token']}"}

    response_me = client.get("/me", headers=authorization)

    assert response_me.status_code == 200

    data_me = response_me.json()
    data_register = response_register.json()

    assert data_me["id"] == data_register["id"]
    assert data_me["email"] == data_register["email"]
    assert "password_hash" not in data_login
    assert "password_hash" not in data_me


@pytest.mark.no_auth
def test_login_short_password(client: TestClient):
    assert (
        client.post(
            "/auth/register",
            json={
                "email": "test@mail.com",
                "password": "testpass",
            },
        ).status_code
        == 201
    )

    response = client.post(
        "/auth/login",
        json={
            "email": "test@mail.com",
            "password": "short",
        },
    )

    assert response.status_code == 401
    assert "detail" in response.json()


@pytest.mark.no_auth
def test_refresh_tokens(client: TestClient, create_user_and_return_login):
    login_data = create_user_and_return_login(
        email="test@mail.com",
        password="testpass",
    )

    refresh_response = client.post(
        "/auth/refresh", json={"refresh_token": login_data["refresh_token"]}
    )

    assert refresh_response.status_code == 200

    refresh_data = refresh_response.json()

    assert "refresh_token" in refresh_data
    assert "access_token" in refresh_data

    assert refresh_data["refresh_token"] != login_data["refresh_token"]

    me_response = client.get(
        "/me", headers={"Authorization": f"Bearer {refresh_data['access_token']}"}
    )

    assert me_response.status_code == 200


@pytest.mark.no_auth
def test_disposable_refresh_token(client: TestClient, create_user_and_return_login):
    login_data = create_user_and_return_login(
        email="test@mail.com",
        password="testpass",
    )

    refresh_response = client.post(
        "/auth/refresh", json={"refresh_token": login_data["refresh_token"]}
    )

    assert refresh_response.status_code == 200

    refresh_response = client.post(
        "/auth/refresh", json={"refresh_token": login_data["refresh_token"]}
    )

    assert refresh_response.status_code == 401
    assert "detail" in refresh_response.json()


def test_bad_refresh_token(client: TestClient):
    response = client.post("/auth/refresh", json={"refresh_token": "bad_token"})

    assert response.status_code == 401
    assert "detail" in response.json()


@pytest.mark.no_auth
def test_refresh_with_expired_token(
    client: TestClient, monkeypatch, create_user_and_return_login
):
    monkeypatch.setattr(auth_router, "REFRESH_TOKEN_LIFETIME", -1)

    login_data = create_user_and_return_login()

    refresh_response = client.post(
        "/auth/refresh", json={"refresh_token": login_data["refresh_token"]}
    )

    assert refresh_response.status_code == 401
    assert "detail" in refresh_response.json()


@pytest.mark.no_auth
def test_logout_refresh(client: TestClient, create_user_and_return_login):
    login_data = create_user_and_return_login(
        email="test@mail.com",
        password="testpass",
    )

    logout_response = client.post(
        "/auth/logout", json={"refresh_token": login_data["refresh_token"]}
    )

    assert logout_response.status_code == 204

    refresh_response = client.post(
        "/auth/refresh", json={"refresh_token": login_data["refresh_token"]}
    )

    assert refresh_response.status_code == 401
    assert "detail" in refresh_response.json()


@pytest.mark.no_auth
def test_logout_with_bad_refresh(client: TestClient):

    logout_response = client.post("/auth/logout", json={"refresh_token": "bad_token"})

    assert logout_response.status_code == 204


@pytest.mark.no_auth
def test_create_receipt_with_nonexistent_user(client: TestClient):
    token = create_access_token(999, 15)

    response = client.post(
        "/receipts",
        json={"items": [{"name": "test", "price": 100}]},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 401
    assert "detail" in response.json()


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(
            {
                "email": "test@mail.com",
                "password": "Abcdefg123",
            },
            id="same_mail",
        ),
        pytest.param(
            {
                "email": "TEST@mail.com",
                "password": "Abcdefg123",
            },
            id="same_mail_upper_and_lower",
        ),
    ],
)
def test_register_same_mail(client: TestClient, payload):
    client.post(
        "/auth/register", json={"email": "test@mail.com", "password": "testpass"}
    )

    response = client.post("/auth/register", json=payload)

    assert response.status_code == 409
    assert "detail" in response.json()


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "bad_payload",
    [
        pytest.param(
            {
                "email": "test@mail.com",
                "password": "bad_testpass",
            },
            id="wrong_password",
        ),
        pytest.param(
            {
                "email": "nonexist@mail.com",
                "password": "testpass",
            },
            id="nonexistent_mail",
        ),
    ],
)
def test_login_bad_data(client: TestClient, bad_payload):
    client.post(
        "/auth/register", json={"email": "test@mail.com", "password": "testpass"}
    )

    response = client.post("/auth/login", json=bad_payload)

    assert response.status_code == 401

    data = response.json()

    assert len(data) == 1
    assert "detail" in data


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "method, path, body",
    [
        pytest.param("GET", "/receipts", None, id="list_receipts"),
        pytest.param("GET", "/receipts/1", None, id="get_receipt"),
        pytest.param("GET", "/receipts/stats", None, id="get_stats"),
        pytest.param(
            "POST",
            "/receipts",
            {"items": [{"name": "test", "price": 100}]},
            id="create_receipt",
        ),
        pytest.param(
            "POST", "/receipts/parse", {"text": "test 100 test 50"}, id="get_parse"
        ),
        pytest.param("POST", "/categories", {"name": "test"}, id="create_category"),
        pytest.param("DELETE", "/receipts/1", None, id="delete_receipt"),
        pytest.param("PATCH", "/receipts/1", {}, id="patch_receipt"),
    ],
)
def test_no_token(client: TestClient, method, path, body):
    response = client.request(method=method, url=path, json=body)

    assert response.status_code == 401


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "token",
    [
        pytest.param("abc", id="not_token"),
        pytest.param(replaced, id="replaced_character"),
        pytest.param(
            jwt.encode(
                {"sub": "1"},
                "wrong_secret_wrong_secret_wrong_secret",
                algorithm="HS256",
            ),
            id="wrong_secret",
        ),
        pytest.param(
            jwt.encode({"exp": 9999999999}, SECRET_KEY, algorithm="HS256"), id="no_sub"
        ),
        pytest.param(
            jwt.encode({"sub": "abc"}, SECRET_KEY, algorithm="HS256"), id="bad_sub"
        ),
    ],
)
def test_me_bad_token(client: TestClient, token):
    response = client.get("/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert "detail" in response.json()


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(None, id="no_headers"),
        pytest.param({"Authorization": ""}, id="no_token"),
        pytest.param({"Authorization": "Basic abc"}, id="bad_authorization"),
    ],
)
def test_me_bad_headers(client: TestClient, headers):
    response = client.get("/me", headers=headers)

    assert response.status_code == 401
    assert "detail" in response.json()


@pytest.mark.no_auth
def test_me_expired_token(client: TestClient):
    token = create_access_token(user_id=1, duration_min=-1)

    response = client.get("/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert "detail" in response.json()


class CountingHasher:
    """Настоящий hasher, который считает вызовы verify."""

    def __init__(self, real) -> None:
        self.real = real
        self.verify_calls = 0

    def hash(self, password: str) -> str:
        return self.real.hash(password)

    def verify(self, password_hash: str, password: str) -> bool:
        self.verify_calls += 1
        return self.real.verify(password_hash, password)


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "payload, expected_status",
    [
        pytest.param(
            {"email": "test@mail.com", "password": "wrong-password"},
            401,
            id="wrong_password",
        ),
        pytest.param(
            {"email": "nobody@mail.com", "password": "testpass"},
            401,
            id="unknown_email",
        ),
        pytest.param(
            {"email": "test@mail.com", "password": "testpass"},
            200,
            id="success",
        ),
    ],
)
def test_login_verifies_password_exactly_once(
    client: TestClient, monkeypatch, payload, expected_status
):
    client.post(
        "/auth/register", json={"email": "test@mail.com", "password": "testpass"}
    )
    counting = CountingHasher(auth_router.hasher)
    monkeypatch.setattr(auth_router, "hasher", counting)

    response = client.post("/auth/login", json=payload)

    assert response.status_code == expected_status
    assert counting.verify_calls == 1


@pytest.mark.no_auth
def test_login_failures_are_indistinguishable(client: TestClient):
    client.post(
        "/auth/register", json={"email": "test@mail.com", "password": "testpass"}
    )

    wrong_password = client.post(
        "/auth/login", json={"email": "test@mail.com", "password": "wrong-password"}
    )
    unknown_email = client.post(
        "/auth/login", json={"email": "nobody@mail.com", "password": "wrong-password"}
    )

    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()
    assert wrong_password.json() == {"detail": "неверный email или пароль"}
    assert (
        wrong_password.headers["content-type"] == unknown_email.headers["content-type"]
    )


def test_dummy_hash_has_same_parameters_as_real_hashes():
    real_hash = deps.hasher.hash("any-password")

    assert not deps.hasher.check_needs_rehash(deps.DUMMY_PASSWORD_HASH)
    assert extract_parameters(deps.DUMMY_PASSWORD_HASH) == extract_parameters(real_hash)


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "login_email",
    [
        pytest.param("test@mail.com", id="lower"),
        pytest.param("TEST@MAIL.COM", id="upper"),
        pytest.param("Test@Mail.Com", id="mixed"),
    ],
)
def test_login_ignores_email_case(client: TestClient, login_email):
    registered = client.post(
        "/auth/register", json={"email": "Test@Mail.COM", "password": "testpass"}
    )
    assert registered.json()["email"] == "test@mail.com"

    response = client.post(
        "/auth/login", json={"email": login_email, "password": "testpass"}
    )

    assert response.status_code == 200
    me = client.get(
        "/me", headers={"Authorization": f"Bearer {response.json()['access_token']}"}
    )
    assert me.json()["email"] == "test@mail.com"
