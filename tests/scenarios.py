"""Отчёт о тестах отказов (задача 7.3): тесты с маркером `scenario` собираются в таблицу
Markdown, которую можно вставить в слайды.

    @pytest.mark.scenario("luna6 недоступна", "читает Tesseract", prd="7.5")

    pytest -m "failures or scenario" --scenario-report reports/failure-tests.md
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest

# Разделы PRD, по которым группируются строки отчёта.
SECTIONS = {
    "7.1": "Фоновая очередь распознавания",
    "7.2": "Telegram: уведомления и long polling",
    "7.3": "Повторы с задержкой",
    "7.4": "Circuit breaker",
    "7.5": "Деградация вместо отказа",
    "7.6": "Идемпотентность",
    "7.10": "Ограничение частоты запросов",
}

PASSED = "пройден"
SKIPPED = "пропущен"
FAILED = "не пройден"
_SEVERITY = {PASSED: 0, SKIPPED: 1, FAILED: 2}


@dataclass
class Row:
    title: str
    checked: str
    prd: str
    outcome: str = PASSED
    seconds: float = 0.0


# Строки по (раздел, название): варианты одного теста складываются в одну.
_rows: dict[tuple[str, str], Row] = {}


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--scenario-report",
        metavar="PATH",
        help="записать таблицу сценариев отказов в этот файл",
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    report = yield
    marker = item.get_closest_marker("scenario")
    if marker is not None:
        title, checked = marker.args
        prd = marker.kwargs["prd"]
        row = _rows.setdefault((prd, title), Row(title, checked, prd))
        outcome = FAILED if report.failed else SKIPPED if report.skipped else PASSED
        row.outcome = max(row.outcome, outcome, key=_SEVERITY.__getitem__)
        row.seconds += report.duration
    return report


def pytest_sessionfinish(session: pytest.Session) -> None:
    target = session.config.getoption("--scenario-report")
    if not target:
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(_rows.values(), datetime.now()), encoding="utf-8")


def _seconds(value: float) -> str:
    return f"{value:.1f} с".replace(".", ",")


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def render(rows: Iterable[Row], moment: datetime) -> str:
    """Таблицы по разделам PRD в порядке номеров."""
    ordered = sorted(rows, key=lambda row: [int(part) for part in row.prd.split(".")])
    passed = sum(row.outcome == PASSED for row in ordered)
    total = _seconds(sum(row.seconds for row in ordered))
    summary = (
        f"Прогон {moment:%d.%m.%Y %H:%M}. Сценариев: {len(ordered)}, "
        f"пройдено: {passed}. Общее время: {total}."
    )
    lines = ["# Тесты отказов", "", summary]
    section = None
    for row in ordered:
        if row.prd != section:
            section = row.prd
            lines += [
                "",
                f"## §{section}. {SECTIONS[section]}",
                "",
                "| Сценарий | Что проверено | Итог | Время |",
                "|---|---|---|---|",
            ]
        lines.append(
            f"| {_cell(row.title)} | {_cell(row.checked)} | {row.outcome} | "
            f"{_seconds(row.seconds)} |"
        )
    return "\n".join(lines) + "\n"
