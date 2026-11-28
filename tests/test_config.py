import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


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


def test_start_with_short_jwt_secret_fails_and_does_not_print_it():
    secret = "short-distinctive-secret"

    result = import_config(JWT_SECRET=secret)

    assert result.returncode != 0
    assert "слишком короткий" in result.stderr
    assert secret not in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("value", ["abc", "0", "1.5", "-0.2", "nan"])
def test_start_with_bad_confidence_threshold_fails(value):
    result = import_config(CONFIDENCE_THRESHOLD=value)

    assert result.returncode != 0
    assert "CONFIDENCE_THRESHOLD" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "name",
    ["S3_ENDPOINT_URL", "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_BUCKET"],
)
def test_start_without_object_storage_settings_fails(name):
    result = import_config(**{name: ""})

    assert result.returncode != 0
    assert name in result.stderr
    assert "Traceback" not in result.stderr


def test_start_with_bad_s3_endpoint_fails_and_does_not_print_the_secret():
    result = import_config(
        S3_ENDPOINT_URL="ftp://minio:9000", S3_SECRET_KEY="distinctive-s3-secret"
    )

    assert result.returncode != 0
    assert "S3_ENDPOINT_URL" in result.stderr
    assert "distinctive-s3-secret" not in result.stderr


@pytest.mark.parametrize("value", ["abc", "0", "-1", "33", "1.5"])
def test_start_with_bad_worker_concurrency_fails(value):
    result = import_config(WORKER_CONCURRENCY=value)

    assert result.returncode != 0
    assert "WORKER_CONCURRENCY" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LUNA6_TIMEOUT_SECONDS", "abc"),
        ("LUNA6_TIMEOUT_SECONDS", "0"),
        ("LLM_TIMEOUT_SECONDS", "-5"),
        ("OCR_BUDGET_SECONDS", "nan"),
        ("PARSE_BUDGET_SECONDS", "0"),
        ("LUNA6_API_URL", "ftp://luna6.example"),
        ("OPENAI_BASE_URL", "not a url"),
        ("TESSERACT_LANGS", "rus kaz"),
    ],
    ids=lambda value: value,
)
def test_start_with_bad_recognition_settings_fails(name, value):
    result = import_config(**{name: value})

    assert result.returncode != 0
    assert name in result.stderr
    assert "Traceback" not in result.stderr


def test_recognition_settings_have_defaults_and_luna6_may_be_unset():
    result = import_config(
        LUNA6_API_URL="", LUNA6_API_KEY="", LUNA6_MODEL="", OPENAI_BASE_URL=""
    )

    assert result.returncode == 0, result.stderr


def test_telegram_settings_have_defaults_and_the_bot_may_be_unconfigured():
    result = import_config(
        TELEGRAM_BOT_TOKEN="",
        TELEGRAM_BOT_USERNAME="",
        WEB_APP_BASE_URL="",
        TELEGRAM_API_URL="",
        METRICS_PORT="",
    )

    assert result.returncode == 0, result.stderr


def test_start_with_a_bot_token_but_without_the_bot_name_fails():
    token = "123456:distinctive-bot-token"

    result = import_config(TELEGRAM_BOT_TOKEN=token, TELEGRAM_BOT_USERNAME="")

    assert result.returncode != 0
    assert "TELEGRAM_BOT_USERNAME" in result.stderr
    assert token not in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TELEGRAM_BOT_TOKEN", "123456:broken token"),
        ("TELEGRAM_BOT_USERNAME", "my bot"),
        ("WEB_APP_BASE_URL", "ftp://receipts.example"),
        ("TELEGRAM_API_URL", "not a url"),
        ("METRICS_PORT", "abc"),
        ("METRICS_PORT", "70000"),
    ],
    ids=lambda value: value,
)
def test_start_with_bad_telegram_settings_fails(name, value):
    result = import_config(**{name: value})

    assert result.returncode != 0
    assert name in result.stderr
    assert "Traceback" not in result.stderr
    if name == "TELEGRAM_BOT_TOKEN":
        assert value not in result.stderr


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


@pytest.mark.parametrize("value", ["proxy.local", "10.0.0.1, 300.1.1.1", "10.0.0.0/40"])
def test_start_with_bad_trusted_proxies_fails(value):
    result = import_config(TRUSTED_PROXIES=value)

    assert result.returncode != 0
    assert "TRUSTED_PROXIES" in result.stderr
    assert "Traceback" not in result.stderr


def test_trusted_proxies_are_addresses_and_networks_or_nothing():
    for value in ("", "10.0.0.1, 172.18.0.0/16, ::1,"):
        assert import_config(TRUSTED_PROXIES=value).returncode == 0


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


def test_env_file_with_secrets_is_not_copied_into_the_docker_image():
    # Нужна строка ровно «.env»: склеенная с соседней она ничего не исключает.
    ignored = (ROOT / ".dockerignore").read_text().splitlines()

    assert ".env" in ignored
