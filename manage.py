"""Команды управления. Запуск: python manage.py <раздел> <действие> [параметры].

Разделы:

    справочник ставок НДС (PRD §6.9)
    python manage.py vat-rates list
    python manage.py vat-rates add --code vat10 --name "10%" --percent 10 --from 2027-01-01
    python manage.py vat-rates close --code vat16 --to 2026-12-31

    справочник категорий расходов (PRD §6.14)
    python manage.py categories list
    python manage.py categories add --name "Канцтовары"

Справочники общие для всех пользователей, а ролей в системе нет, поэтому ставки изменяются
только здесь, а новые категории добавляет администратор (в веб-интерфейсе их можно только
выбирать: созданная одним пользователем категория появилась бы у всех).
В Docker: docker compose exec api python manage.py ...
"""

import argparse
import re
import sys
from datetime import date
from decimal import Decimal, InvalidOperation

import psycopg

from config import DATABASE_URL
from db import (
    close_vat_rate,
    fetch_categories,
    fetch_vat_rates,
    save_category,
    save_vat_rate,
)
from review import recheck_waiting_documents

CODE_PATTERN = re.compile(r"[a-z0-9_]{1,20}")
CENTS = Decimal("0.01")
MAX_CATEGORY_NAME = 100


def _decimal(value: str) -> Decimal:
    try:
        return Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"не число: {value}") from None


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="manage.py", description=__doc__.split("\n")[0]
    )
    sections = parser.add_subparsers(dest="section", required=True)

    vat = sections.add_parser("vat-rates", help="справочник ставок НДС")
    actions = vat.add_subparsers(dest="action", required=True)

    actions.add_parser("list", help="показать все ставки")

    add = actions.add_parser("add", help="добавить ставку")
    add.add_argument("--code", required=True, help="код: a-z, 0-9, _, до 20 символов")
    add.add_argument("--name", required=True, help="название для интерфейса")
    add.add_argument("--percent", type=_decimal, help="процент; не задан у «Без НДС»")
    add.add_argument(
        "--from",
        dest="valid_from",
        type=date.fromisoformat,
        help="первый день, ГГГГ-ММ-ДД",
    )
    add.add_argument(
        "--to",
        dest="valid_to",
        type=date.fromisoformat,
        help="последний день, ГГГГ-ММ-ДД",
    )

    close = actions.add_parser("close", help="закрыть ставку датой")
    close.add_argument("--code", required=True)
    close.add_argument(
        "--to",
        dest="valid_to",
        type=date.fromisoformat,
        required=True,
        help="последний день действия, ГГГГ-ММ-ДД",
    )

    categories = sections.add_parser("categories", help="справочник категорий расходов")
    category_actions = categories.add_subparsers(dest="action", required=True)
    category_actions.add_parser("list", help="показать все категории")
    add_category = category_actions.add_parser("add", help="добавить категорию")
    add_category.add_argument("--name", required=True, help="название, до 100 символов")

    return parser


def _format_date(value: date | None) -> str:
    return "-" if value is None else value.isoformat()


def _list_rates() -> int:
    with psycopg.connect(DATABASE_URL) as conn:
        rates = fetch_vat_rates(conn=conn)

    print(f"{'код':<10}{'процент':>8}  {'с':<12}{'по':<12}название")
    for rate in rates:
        percent = "-" if rate.percent is None else str(rate.percent)
        print(
            f"{rate.code:<10}{percent:>8}  {_format_date(rate.valid_from):<12}"
            f"{_format_date(rate.valid_to):<12}{rate.name}"
        )
    return 0


def _add_rate(args: argparse.Namespace) -> int:
    code: str = args.code
    name: str = args.name.strip()
    percent: Decimal | None = args.percent

    if not CODE_PATTERN.fullmatch(code):
        return _fail(
            "Неверный код ставки: от 1 до 20 символов, только строчные латинские "
            "буквы, цифры и подчёркивание"
        )
    if not name:
        return _fail("Пустое название ставки")
    if percent is not None and not (
        percent.is_finite()
        and 0 <= percent <= 100
        and percent == percent.quantize(CENTS)
    ):
        return _fail(
            "Неверный процент: число от 0 до 100, не больше двух знаков после запятой"
        )
    if args.valid_from and args.valid_to and args.valid_to < args.valid_from:
        return _fail("Дата окончания раньше даты начала")

    try:
        with psycopg.connect(DATABASE_URL) as conn:
            save_vat_rate(
                conn=conn,
                code=code,
                name=name,
                percent=percent,
                valid_from=args.valid_from,
                valid_to=args.valid_to,
            )
            rechecked = recheck_waiting_documents(conn=conn)
    except psycopg.errors.UniqueViolation:
        return _fail(f"Ставка с кодом {code} уже существует")

    print(f"Добавлена ставка {code}. Пересчитано документов на проверке: {rechecked}")
    return 0


def _close_rate(args: argparse.Namespace) -> int:
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            closed = close_vat_rate(conn=conn, code=args.code, valid_to=args.valid_to)
            rechecked = recheck_waiting_documents(conn=conn) if closed else 0
    except psycopg.errors.CheckViolation:
        return _fail("Дата окончания раньше даты начала")

    if not closed:
        return _fail(f"Ставка с кодом {args.code} не найдена")

    print(
        f"Ставка {args.code} закрыта датой {args.valid_to.isoformat()}. "
        f"Пересчитано документов на проверке: {rechecked}"
    )
    return 0


def _list_categories() -> int:
    with psycopg.connect(DATABASE_URL) as conn:
        categories = fetch_categories(conn=conn)

    for category in categories:
        print(f"{category.id:<6}{category.name}")
    return 0


def _add_category(args: argparse.Namespace) -> int:
    name: str = args.name.strip()

    if not name:
        return _fail("Пустое название категории")
    if len(name) > MAX_CATEGORY_NAME:
        return _fail(f"Название категории длиннее {MAX_CATEGORY_NAME} символов")

    try:
        with psycopg.connect(DATABASE_URL) as conn:
            created = save_category(conn=conn, name=name)
    except psycopg.errors.UniqueViolation:
        return _fail(f"Категория «{name}» уже существует")

    print(f"Добавлена категория «{created.name}» (номер {created.id})")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    match (args.section, args.action):
        case ("vat-rates", "list"):
            return _list_rates()
        case ("vat-rates", "add"):
            return _add_rate(args)
        case ("vat-rates", "close"):
            return _close_rate(args)
        case ("categories", "list"):
            return _list_categories()
        case ("categories", "add"):
            return _add_category(args)

    raise AssertionError(f"неизвестное действие: {args.section} {args.action}")


if __name__ == "__main__":
    sys.exit(main())
