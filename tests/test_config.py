import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from config import MIN_JWT_SECRET_LENGTH, validate_env

ROOT = Path(__file__).resolve().parent.parent

VALID_ENV = {
    "DATABASE_URL": "postgresql://postgres:pass@localhost:5432/receipts",
    "REDIS_URL": "redis://:pass@localhost:6379/0",
    "JWT_SECRET": "x" * MIN_JWT_SECRET_LENGTH,
}


def with_changes(**changes: str | None) -> dict[str, str]:
    """VALID_ENV с изменениями. None удаляет переменную."""
    env = dict(VALID_ENV)
    for name, value in changes.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


@pytest.mark.parametrize(
    "env",
    [
        pytest.param(VALID_ENV, id="valid"),
        pytest.param(with_changes(JWT_SECRET="x" * 32), id="secret_exactly_min_length"),
        pytest.param(with_changes(LOG_LEVEL="debug"), id="log_level_any_case"),
        pytest.param(with_changes(APP_TIMEZONE="Asia/Almaty"), id="timezone_almaty"),
        pytest.param(with_changes(APP_TIMEZONE=" UTC "), id="timezone_with_spaces"),
        pytest.param(
            with_changes(REDIS_URL="unix:///var/run/redis.sock?db=0"),
            id="redis_unix_socket",
        ),
        pytest.param(
            with_changes(DATABASE_URL="postgresql://u:p%40ss@db:5432/receipts"),
            id="percent_encoded_password",
        ),
    ],
)
def test_validate_env_accepts_valid(env):
    assert validate_env(env) == []


@pytest.mark.parametrize(
    "changes, expected",
    [
        pytest.param(
            {"JWT_SECRET": None}, "JWT_SECRET не задан или пуст", id="no_secret"
        ),
        pytest.param(
            {"JWT_SECRET": ""}, "JWT_SECRET не задан или пуст", id="empty_secret"
        ),
        pytest.param(
            {"JWT_SECRET": " " * 40}, "JWT_SECRET не задан или пуст", id="blank_secret"
        ),
        pytest.param(
            {"JWT_SECRET": "x" * 31}, "слишком короткий", id="secret_31_chars"
        ),
        pytest.param(
            {"DATABASE_URL": None}, "DATABASE_URL не задана", id="no_database_url"
        ),
        pytest.param(
            {"DATABASE_URL": ""}, "DATABASE_URL не задана", id="empty_database_url"
        ),
        pytest.param({"REDIS_URL": None}, "REDIS_URL не задана", id="no_redis_url"),
        pytest.param(
            {"DATABASE_URL": "mysql://u:p@localhost:3306/db"},
            "должен начинаться с",
            id="database_wrong_scheme",
        ),
        pytest.param(
            {"REDIS_URL": "http://localhost:6379"},
            "должен начинаться с",
            id="redis_wrong_scheme",
        ),
        pytest.param(
            {"DATABASE_URL": "postgresql://u:pa@ss@localhost:5432/db"},
            "символ @",
            id="at_sign_in_password",
        ),
        pytest.param(
            {"DATABASE_URL": "postgresql://u:pa/ss@localhost:5432/db"},
            "не разбирается",
            id="slash_in_password",
        ),
        pytest.param(
            {"DATABASE_URL": "postgresql://u:pa#ss@localhost:5432/db"},
            "не разбирается",
            id="hash_in_password",
        ),
        pytest.param(
            {"DATABASE_URL": "postgresql://u:pass@:5432/db"},
            "нет имени сервера",
            id="no_host",
        ),
        pytest.param({"LOG_LEVEL": "loud"}, "LOG_LEVEL", id="bad_log_level"),
        pytest.param(
            {"APP_TIMEZONE": "Mars/Olympus"}, "APP_TIMEZONE", id="unknown_timezone"
        ),
        pytest.param({"APP_TIMEZONE": "../etc"}, "APP_TIMEZONE", id="path_as_timezone"),
    ],
)
def test_validate_env_rejects(changes, expected):
    errors = validate_env(with_changes(**changes))

    assert len(errors) == 1
    assert expected in errors[0]


def test_validate_env_reports_all_problems_at_once():
    errors = validate_env(
        with_changes(JWT_SECRET="", DATABASE_URL=None, REDIS_URL="http://x")
    )

    assert len(errors) == 3


def test_validate_env_does_not_leak_values():
    """Пароли и секрет не должны попадать в сообщения: их увидит любой, кто читает логи."""
    errors = validate_env(
        {
            "DATABASE_URL": "postgresql://u:TopSecretPa@ss@localhost:5432/db",
            "REDIS_URL": "http://:RedisSecret@localhost",
            "JWT_SECRET": "short-distinctive-secret",
        }
    )

    text = "\n".join(errors)
    assert errors
    for secret in ("TopSecretPa", "RedisSecret", "short-distinctive-secret"):
        assert secret not in text


def import_config(**env_changes: str) -> subprocess.CompletedProcess[str]:
    """Импортирует config в отдельном процессе: так проверяется реальный запуск."""
    return subprocess.run(
        [sys.executable, "-c", "import config"],
        check=False,
        cwd=ROOT,
        env={**os.environ, **env_changes},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_import_with_valid_config_succeeds():
    result = import_config()

    assert result.returncode == 0, result.stderr


def test_start_with_empty_jwt_secret_fails_with_clear_message():
    result = import_config(JWT_SECRET="")

    assert result.returncode != 0
    assert "JWT_SECRET" in result.stderr
    assert "openssl rand -hex 32" in result.stderr
    assert "Traceback" not in result.stderr


def test_start_with_short_jwt_secret_fails_and_does_not_print_it():
    secret = "short-distinctive-secret"

    result = import_config(JWT_SECRET=secret)

    assert result.returncode != 0
    assert "слишком короткий" in result.stderr
    assert secret not in result.stderr
    assert "Traceback" not in result.stderr


def parse_env_example() -> dict[str, str]:
    values = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            values[name] = value
    return values


def prd_env_names() -> list[str]:
    """Имена переменных из таблицы раздела 12 PRD."""
    prd = (ROOT / "PRD.md").read_text()
    section = prd.split("## 12. Переменные окружения", 1)[1].split("## 13.", 1)[0]
    return re.findall(r"^\| `([A-Z0-9_]+)` \|", section, flags=re.MULTILINE)


def test_env_example_lists_every_variable_from_prd():
    names = prd_env_names()
    example = parse_env_example()

    assert len(names) >= 30
    assert [name for name in names if name not in example] == []


def test_env_example_has_no_secrets():
    secret_suffixes = ("PASSWORD", "SECRET", "KEY", "TOKEN")

    filled = [
        name
        for name, value in parse_env_example().items()
        if name.endswith(secret_suffixes) and value != ""
    ]

    assert filled == []
