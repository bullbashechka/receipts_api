import hashlib
from datetime import UTC, datetime, timedelta
from typing import Annotated

import psycopg
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request

import limits
from config import ACCESS_TOKEN_LIFETIME, REFRESH_TOKEN_LIFETIME
from db import (
    get_user_by_email,
    get_user_by_id,
    pop_refresh_token,
    save_refresh_token,
    save_user,
)
from deps import DUMMY_PASSWORD_HASH, get_current_user_id, hasher, pool
from models import RefreshIn, UserLogin, UserOut, UserRegister
from security import create_access_token, create_refresh_token, hash_token

router = APIRouter()


@router.get("/me")
def me(user_id: Annotated[int, Depends(get_current_user_id)]) -> UserOut:
    with pool.connection() as conn:
        try:
            response = get_user_by_id(conn=conn, user_id=user_id)
        except LookupError:
            raise HTTPException(
                status_code=401, detail="пользователь не найден"
            ) from None

    return response


@router.post(
    "/auth/register",
    status_code=201,
    responses={
        409: {"description": "пользователь с такой почтой уже существует"},
        429: {"description": "слишком много регистраций с одного адреса"},
    },
)
def create_user(user: UserRegister, request: Request) -> UserOut:
    # До хэширования: лимит защищает и от нагрузки argon2.
    limits.take(limits.REGISTER_IP, limits.client_ip(request))
    password_hash = hasher.hash(user.password)
    with pool.connection() as conn:
        try:
            user_out = save_user(conn, email=user.email, password_hash=password_hash)
        except psycopg.errors.UniqueViolation:
            raise HTTPException(
                status_code=409, detail="пользователь с такой почтой уже существует"
            ) from None

    return user_out


def _create_and_save_token_pair(
    conn: psycopg.Connection,
    user_id: int,
) -> dict[str, str]:
    access_token = create_access_token(
        user_id=user_id,
        duration_min=ACCESS_TOKEN_LIFETIME,
    )

    refresh_token = create_refresh_token()

    hash_refresh_token = hash_token(refresh_token)

    save_refresh_token(
        conn=conn,
        token_hash=hash_refresh_token,
        expires_at=datetime.now(UTC) + timedelta(days=REFRESH_TOKEN_LIFETIME),
        user_id=user_id,
    )

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
    }


@router.post(
    "/auth/login",
    status_code=200,
    responses={
        401: {"description": "неверный email или пароль"},
        429: {"description": "слишком много попыток входа"},
    },
)
def login_user(user: UserLogin, request: Request) -> dict[str, str]:
    address = limits.client_ip(request)
    # Email уже в нижнем регистре; в ключе только его хэш.
    pair = f"{address}:{hashlib.sha256(user.email.encode()).hexdigest()}"

    # Место в лимите пары берётся заранее и возвращается, если это не неудачная попытка:
    # успешный вход его не тратит, а пачка одновременных запросов не проскочит мимо.
    limits.take(limits.LOGIN_PAIR, pair)
    wrong_password = False
    try:
        limits.take(limits.LOGIN_IP, address)
        auth = _check_credentials_and_issue(user)
        if auth is None:
            wrong_password = True
            raise HTTPException(status_code=401, detail="неверный email или пароль")
        return auth
    finally:
        if not wrong_password:
            limits.release(limits.LOGIN_PAIR, pair)


def _check_credentials_and_issue(user: UserLogin) -> dict[str, str] | None:
    """Новая пара токенов или None, если email или пароль неверны."""
    with pool.connection() as conn:
        try:
            fetched_user = get_user_by_email(conn=conn, email=user.email)
        except LookupError:
            fetched_user = None

    # Ровно одна проверка argon2 в любом случае. Для неизвестного email пароль сверяется
    # с фиктивным хэшем, иначе по времени ответа видно, есть ли такой пользователь.
    password_hash = (
        fetched_user.password_hash if fetched_user is not None else DUMMY_PASSWORD_HASH
    )
    try:
        hasher.verify(password_hash, user.password)
    except (VerificationError, InvalidHashError):
        password_is_valid = False
    else:
        password_is_valid = True

    if fetched_user is None or not password_is_valid:
        return None

    with pool.connection() as conn:
        return _create_and_save_token_pair(conn=conn, user_id=fetched_user.id)


@router.post(
    "/auth/refresh",
    status_code=200,
    responses={401: {"description": "неверный или истекший токен"}},
)
def update_tokens(current_refresh: RefreshIn) -> dict[str, str]:
    current_token_hash = hash_token(current_refresh.refresh_token)

    with pool.connection() as conn:
        user_id = pop_refresh_token(conn=conn, token_hash=current_token_hash)

        if user_id is None:
            raise HTTPException(status_code=401, detail="неверный или истекший токен")

        auth = _create_and_save_token_pair(conn=conn, user_id=user_id)

    return auth


@router.post("/auth/logout", status_code=204)
def logout_user(current_refresh: RefreshIn) -> None:
    current_refresh_hash = hash_token(current_refresh.refresh_token)

    with pool.connection() as conn:
        pop_refresh_token(conn=conn, token_hash=current_refresh_hash)
