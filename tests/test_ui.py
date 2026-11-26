"""Раздача веб-интерфейса (задача 5.1): адреса, заголовки безопасности, типы файлов."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

CSP = (
    "default-src 'self'; img-src 'self' blob: data:; object-src 'none'; "
    "frame-ancestors 'none'"
)


def test_root_redirects_to_ui(client: TestClient):
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/ui/"


def test_ui_serves_index_with_security_headers(client: TestClient):
    response = client.get("/ui/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-security-policy"] == CSP
    # Без сборщика у файлов нет имён с хэшем: браузер обязан спрашивать сервер каждый раз.
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_swagger_is_not_covered_by_ui_csp(client: TestClient):
    # Swagger грузит скрипты с CDN: общая CSP его сломала бы.
    response = client.get("/docs")

    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


def test_api_responses_carry_nosniff_and_referrer_policy(client: TestClient):
    response = client.get("/ping")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "content-security-policy" not in response.headers


@pytest.mark.parametrize(
    ("path", "media_type"),
    [
        pytest.param("/ui/js/app.js", "text/javascript", id="script"),
        pytest.param("/ui/css/app.css", "text/css", id="stylesheet"),
    ],
)
def test_static_file_types(client: TestClient, path: str, media_type: str):
    # С nosniff браузер не запустит модуль, отданный как text/plain (так делает Windows).
    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == media_type


def test_fonts_are_served_from_own_origin_as_woff2(client: TestClient):
    fonts = sorted((STATIC_DIR / "fonts").glob("*.woff2"))
    assert fonts, "шрифты должны лежать в static/fonts: CSP не пускает сторонние домены"

    response = client.get(f"/ui/fonts/{fonts[0].name}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "font/woff2"


def test_unchanged_static_file_answers_304(client: TestClient):
    first = client.get("/ui/js/app.js")

    again = client.get(
        "/ui/js/app.js", headers={"If-None-Match": first.headers["etag"]}
    )

    assert again.status_code == 304


def test_static_files_follow_the_csp_rules():
    """PRD §8: без innerHTML, встроенных скриптов и стилей, ресурсов с чужих доменов."""
    forbidden = [
        r"\.innerHTML",
        r"\.outerHTML",
        r"insertAdjacentHTML",
        r"document\.write",
        r"\beval\(",
        r"new Function\(",
        r"""setAttribute\(\s*["']style["']""",
        r"""\sstyle=["']""",
        r"\son[a-z]+=[\"']",
        r"<style",
        r"<script(?![^>]*\bsrc=)",
    ]
    own_namespace = "http://www.w3.org/2000/svg"
    problems = []

    for path in STATIC_DIR.rglob("*"):
        if path.suffix not in {".html", ".js", ".css"}:
            continue
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(STATIC_DIR)
        for pattern in forbidden:
            if re.search(pattern, text):
                problems.append(f"{relative}: {pattern}")
        for url in re.findall(r"https?://[^\s\"')]+", text):
            if url != own_namespace:
                problems.append(f"{relative}: сторонний адрес {url}")

    assert not problems, problems
