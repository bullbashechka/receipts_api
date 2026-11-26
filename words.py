"""Числа прописью на русском и казахском (PRD §6.9, проверка WORDS_MATCH).

parse_words превращает «Сто двадцать тысяч тенге 00 тиын» в Decimal('120000.00'),
«двадцать пять» (количество без валюты) в Decimal(25), а «девяносто две целых пять
десятых» в Decimal('92.5'). Разбор строгий: незнакомое слово или нарушенный порядок слов («сто сто», «двенадцать пять») даёт WordsParseError, чтобы
шум распознавания не превратился в правдоподобную сумму. Проверка WORDS_MATCH тогда
получает понятный результат «Не удалось разобрать сумму прописью».

Казахские буквы приводятся к русским (қ→к, ү→у, ...), поэтому слова без диакритики
(«жуз», «тенге») тоже читаются: распознавание их часто теряет.
"""

import re
from dataclasses import dataclass
from decimal import Decimal

_FOLD = str.maketrans(
    {
        "ё": "е",
        "қ": "к",
        "ғ": "г",
        "ң": "н",
        "ү": "у",
        "ұ": "у",
        "ө": "о",
        "ә": "а",
        "і": "и",
        "һ": "х",
    }
)

_TOKEN = re.compile(r"\d+|[^\W\d_]+")

_CENTS = Decimal("0.01")
_MAX_TIYN = 99
_NO_SCALE = 10**15


class WordsParseError(ValueError):
    """Текст не удалось разобрать как число прописью."""


def _fold(text: str) -> str:
    return text.casefold().translate(_FOLD)


# Ранги слов внутри группы из трёх разрядов: сотни, десятки, единицы. Слово следующего
# ранга должно быть строго ниже предыдущего: «сто двадцать пять», но не «двадцать сто».
_HUNDREDS, _TENS, _UNITS = 3, 2, 1
_NOTHING_YET = 4


@dataclass(frozen=True)
class _Add:
    """Слагаемое группы. Двенадцать, тринадцать и другие «-надцать» (terminal) нельзя
    продолжать единицами и ставить после десятков."""

    value: int
    rank: int
    terminal: bool = False


@dataclass(frozen=True)
class _Scale:
    """Тысяча, миллион и так далее."""

    value: int


class _HundredMultiplier:
    """Казахское «жүз»: «екі жүз» это 200, а «жүз» одно это 100."""


class _Zero:
    pass


_ZERO = _Zero()
_HUNDRED_MULTIPLIER = _HundredMultiplier()

_Term = _Add | _Scale | _HundredMultiplier | _Zero


def _vocabulary() -> dict[str, _Term]:
    terms: dict[str, _Term] = {}

    def add(words: str, value: int, rank: int, terminal: bool = False) -> None:
        for word in words.split():
            terms[_fold(word)] = _Add(value, rank, terminal)

    def scale(words: str, value: int) -> None:
        for word in words.split():
            terms[_fold(word)] = _Scale(value)

    for word in ["ноль", "нуль", "нөл"]:
        terms[_fold(word)] = _ZERO

    # Русский.
    add("один одна одно одну", 1, _UNITS)
    add("два две", 2, _UNITS)
    add("три", 3, _UNITS)
    add("четыре", 4, _UNITS)
    add("пять", 5, _UNITS)
    add("шесть", 6, _UNITS)
    add("семь", 7, _UNITS)
    add("восемь", 8, _UNITS)
    add("девять", 9, _UNITS)
    for value, word in enumerate(
        [
            "десять",
            "одиннадцать",
            "двенадцать",
            "тринадцать",
            "четырнадцать",
            "пятнадцать",
            "шестнадцать",
            "семнадцать",
            "восемнадцать",
            "девятнадцать",
        ],
        start=10,
    ):
        add(word, value, _UNITS, terminal=True)
    for value, word in enumerate(
        [
            "двадцать",
            "тридцать",
            "сорок",
            "пятьдесят",
            "шестьдесят",
            "семьдесят",
            "восемьдесят",
            "девяносто",
        ],
        start=2,
    ):
        add(word, value * 10, _TENS)
    add("сто", 100, _HUNDREDS)
    add("двести", 200, _HUNDREDS)
    add("триста", 300, _HUNDREDS)
    add("четыреста", 400, _HUNDREDS)
    add("пятьсот", 500, _HUNDREDS)
    add("шестьсот", 600, _HUNDREDS)
    add("семьсот", 700, _HUNDREDS)
    add("восемьсот", 800, _HUNDREDS)
    add("девятьсот", 900, _HUNDREDS)
    scale("тысяча тысячи тысяч", 10**3)
    scale("миллион миллиона миллионов", 10**6)
    scale("миллиард миллиарда миллиардов", 10**9)
    scale("триллион триллиона триллионов", 10**12)

    # Казахский. «он» это десять, после него идут единицы: «он бір» (11).
    add("бір", 1, _UNITS)
    add("екі", 2, _UNITS)
    add("үш", 3, _UNITS)
    add("төрт", 4, _UNITS)
    add("бес", 5, _UNITS)
    add("алты", 6, _UNITS)
    add("жеті", 7, _UNITS)
    add("сегіз", 8, _UNITS)
    add("тоғыз", 9, _UNITS)
    add("он", 10, _TENS)
    add("жиырма", 20, _TENS)
    add("отыз", 30, _TENS)
    add("қырық", 40, _TENS)
    add("елу", 50, _TENS)
    add("алпыс", 60, _TENS)
    add("жетпіс", 70, _TENS)
    add("сексен", 80, _TENS)
    add("тоқсан", 90, _TENS)
    terms[_fold("жүз")] = _HUNDRED_MULTIPLIER
    scale("мың", 10**3)

    return terms


_VOCABULARY = _vocabulary()
_TENGE_WORDS = {_fold(word) for word in ("тенге", "теңге")}
_TIYN_WORDS = {
    _fold(word)
    for word in ("тиын", "тиына", "тиындар", "тиынов", "тыйын", "тыйына", "тыйынов")
}

# Дробное количество: «девяносто две целых пять десятых», «тоқсан екі бүтін оннан бес».
_WHOLE_WORDS = {_fold(word) for word in ("целая", "целых", "бүтін")}
# Русский знаменатель стоит после числителя, казахский перед ним. Значение: знаков после точки.
_DENOMINATORS_AFTER = {
    _fold(word): digits
    for words, digits in (
        ("десятая десятых", 1),
        ("сотая сотых", 2),
        ("тысячная тысячных", 3),
    )
    for word in words.split()
}
_DENOMINATORS_BEFORE = {
    _fold(word): digits for word, digits in (("оннан", 1), ("жүзден", 2), ("мыңнан", 3))
}


def _words_to_int(tokens: list[str]) -> int:
    """Целое число из слов без валюты."""
    if len(tokens) == 1 and isinstance(_VOCABULARY.get(tokens[0]), _Zero):
        return 0

    total = 0
    group = 0
    group_started = False
    last_rank = _NOTHING_YET
    last_terminal = False
    last_scale = _NO_SCALE

    for token in tokens:
        term = _VOCABULARY.get(token)

        if term is None:
            raise WordsParseError(f"неизвестное слово: {token}")

        match term:
            case _Zero():
                raise WordsParseError("«ноль» может стоять только один")

            case _Add(value, rank, terminal):
                if last_terminal or rank >= last_rank:
                    raise WordsParseError(f"слово «{token}» стоит не на месте")
                if terminal and last_rank <= _TENS:
                    raise WordsParseError(f"слово «{token}» стоит не на месте")
                group += value
                group_started = True
                last_rank = rank
                last_terminal = terminal

            case _HundredMultiplier():
                single_unit = last_rank == _UNITS and not last_terminal and group < 10
                if last_rank != _NOTHING_YET and not single_unit:
                    raise WordsParseError(f"слово «{token}» стоит не на месте")
                group = (group or 1) * 100
                group_started = True
                last_rank = _HUNDREDS

            case _Scale(value):
                if value >= last_scale:
                    raise WordsParseError(f"слово «{token}» стоит не на месте")
                total += (group if group_started else 1) * value
                group = 0
                group_started = False
                last_rank = _NOTHING_YET
                last_terminal = False
                last_scale = value

    return total + group


def _quantity(tokens: list[str]) -> Decimal:
    """Количество без валюты: целое или с дробью через «целых» («бүтін»)."""
    whole_at = [i for i, token in enumerate(tokens) if token in _WHOLE_WORDS]
    if not whole_at:
        return Decimal(_words_to_int(tokens))
    if len(whole_at) != 1:
        raise WordsParseError("слово «целых» должно быть одно")

    whole, rest = tokens[: whole_at[0]], tokens[whole_at[0] + 1 :]
    if not whole:
        raise WordsParseError("перед словом «целых» нет числа")

    if rest and rest[0] in _DENOMINATORS_BEFORE:
        digits, numerator = _DENOMINATORS_BEFORE[rest[0]], rest[1:]
    elif rest and rest[-1] in _DENOMINATORS_AFTER:
        digits, numerator = _DENOMINATORS_AFTER[rest[-1]], rest[:-1]
    else:
        raise WordsParseError("после «целых» ожидается дробь: «пять десятых»")

    if not numerator:
        raise WordsParseError("у дроби нет числителя")
    value = _words_to_int(numerator)
    if value >= 10**digits:
        raise WordsParseError("числитель дроби не меньше знаменателя")

    return Decimal(_words_to_int(whole)) + Decimal(value).scaleb(-digits)


def _tiyn(tokens: list[str]) -> int:
    """Тиыны: «00», «5» цифрами или слова («пятьдесят»)."""
    if not tokens:
        raise WordsParseError("перед словом «тиын» нет числа")

    if len(tokens) == 1 and tokens[0].isdecimal() and len(tokens[0]) <= 2:
        return int(tokens[0])

    value = _words_to_int(tokens)
    if value > _MAX_TIYN:
        raise WordsParseError("тиынов не может быть больше 99")
    return value


def parse_words(text: str) -> Decimal:
    """Число или сумма прописью. С валютой («тенге», «теңге») это сумма с двумя знаками,
    тиыны необязательны. Без валюты это количество: целое или с дробью через «целых»."""
    tokens = _TOKEN.findall(_fold(text))

    if not tokens:
        raise WordsParseError("пустой текст")

    tenge_at = [i for i, token in enumerate(tokens) if token in _TENGE_WORDS]
    has_tiyn_word = any(token in _TIYN_WORDS for token in tokens)

    if not tenge_at:
        if has_tiyn_word:
            raise WordsParseError("тиыны указаны без тенге")
        return _quantity(tokens)

    if len(tenge_at) != 1:
        raise WordsParseError("слово «тенге» должно быть одно")

    main, rest = tokens[: tenge_at[0]], tokens[tenge_at[0] + 1 :]

    if not main:
        raise WordsParseError("перед словом «тенге» нет суммы")

    amount = Decimal(_words_to_int(main))

    if not rest:
        return amount.quantize(_CENTS)

    if rest[-1] not in _TIYN_WORDS:
        raise WordsParseError("после тенге ожидаются тиыны со словом «тиын»")

    return (amount + Decimal(_tiyn(rest[:-1])) / 100).quantize(_CENTS)
