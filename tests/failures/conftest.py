from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import FakeTelegram
from fastapi.testclient import TestClient

from failures.stand import Stand


@pytest.fixture
def stand(
    client: TestClient, tmp_path: Path, fake_telegram: FakeTelegram
) -> Iterator[Stand]:
    """Стенд с пользователем клиента тестов; процессы тест запускает сам."""
    instance = Stand(
        tmp_path, fake_telegram, {"Authorization": client.headers["Authorization"]}
    )
    try:
        yield instance
    finally:
        instance.close()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    """К упавшему тесту прикладываются логи процессов стенда."""
    report = yield
    instance = getattr(item, "funcargs", {}).get("stand")
    if report.when == "call" and report.failed and instance is not None:
        report.sections.extend(
            (f"лог {name}", output) for name, output in instance.logs()
        )
    return report
