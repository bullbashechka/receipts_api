"""Определение типа документа (PRD §6.6): правила по признакам, затем LLM, затем перевес
признаков. Чистая логика с подменённой LLM."""

import pytest

from classify import Detected, classify
from llm import Classification, LLMError

Z2_TEXT = "НАКЛАДНАЯ НА ОТПУСК ЗАПАСОВ НА СТОРОНУ\nФорма З-2\nПодлежит отпуску 10"
RECEIPT_TEXT = "ТОО Магнум\nРНМ 600400123456 ЗНМ SWK123\nФП 9876543210\nИТОГО 1 050,00"


class FakeLLM:
    enabled = True

    def __init__(self, answer: Classification | Exception | None = None) -> None:
        self.answer = answer
        self.calls: list[str] = []

    def classify(self, text: str, deadline=None) -> Classification:
        self.calls.append(text)
        if isinstance(self.answer, Exception):
            raise self.answer
        assert self.answer is not None, "LLM не должна вызываться"
        return self.answer


def test_two_form_marks_make_a_z2_without_asking_the_llm():
    llm = FakeLLM()

    assert classify(Z2_TEXT, fiscal_qr=False, llm=llm) == Detected("z2", 0.95, "rules")
    assert llm.calls == []


def test_two_receipt_marks_make_a_receipt_without_asking_the_llm():
    llm = FakeLLM()

    assert classify(RECEIPT_TEXT, fiscal_qr=False, llm=llm) == Detected(
        "receipt", 0.95, "rules"
    )
    assert llm.calls == []


def test_a_fiscal_qr_is_a_receipt_mark():
    text = "ТОО Магнум\nРНМ 600400123456\nИТОГО 100,00"

    assert classify(text, fiscal_qr=True, llm=FakeLLM()).type == "receipt"


def test_marks_are_compared_without_case_extra_spaces_or_yo():
    text = "накладная   на отпуск\nзапасов на сторону\nОТПУСК  РАЗРЕШИЛ Иванов"

    assert classify(text, fiscal_qr=False, llm=FakeLLM()).type == "z2"


def test_a_mark_must_be_a_whole_word():
    # «ФП» внутри слова не признак: «шифпак».
    llm = FakeLLM(Classification("unknown", 0.2))

    assert classify("Шифпак ккммм", fiscal_qr=False, llm=llm).type == "unknown"
    assert len(llm.calls) == 1


def test_one_mark_is_not_enough_and_the_llm_decides():
    llm = FakeLLM(Classification("z2", 0.8))

    result = classify("Форма З-2\nкакой-то текст", fiscal_qr=False, llm=llm)

    assert result == Detected("z2", 0.8, "llm")
    assert len(llm.calls) == 1


def test_marks_of_both_types_leave_the_choice_to_the_llm():
    llm = FakeLLM(Classification("receipt", 0.7))

    result = classify(f"{Z2_TEXT}\n{RECEIPT_TEXT}", fiscal_qr=False, llm=llm)

    assert result == Detected("receipt", 0.7, "llm")


def test_a_photo_of_something_else_is_unknown():
    llm = FakeLLM(Classification("unknown", 0.9))

    result = classify("Меню ресторана. Борщ 1200", fiscal_qr=False, llm=llm)

    assert result.type == "unknown"


def test_without_the_llm_the_type_with_more_marks_wins_at_half_confidence():
    llm = FakeLLM(LLMError("down"))

    result = classify("Форма З-2\nРНМ 123", fiscal_qr=False, llm=llm)
    assert result == Detected("unknown", 0.0, "none")

    result = classify("Форма З-2\nПодлежит отпуску\nРНМ 123", fiscal_qr=False, llm=llm)
    assert result == Detected("z2", 0.5, "signs")


def test_without_the_llm_and_without_marks_the_type_is_unknown():
    assert classify(
        "просто текст", fiscal_qr=False, llm=FakeLLM(LLMError("down"))
    ) == Detected("unknown", 0.0, "none")


def test_a_disabled_llm_is_never_called():
    llm = FakeLLM()
    llm.enabled = False

    assert classify("просто текст", fiscal_qr=False, llm=llm).type == "unknown"
    assert llm.calls == []


def test_no_llm_at_all_works_the_same():
    assert classify(Z2_TEXT, fiscal_qr=False, llm=None).type == "z2"
    assert classify("просто текст", fiscal_qr=False, llm=None).type == "unknown"


@pytest.mark.parametrize("confidence", [0.0, 0.4, 1.0])
def test_the_llm_confidence_is_passed_through(confidence):
    llm = FakeLLM(Classification("receipt", confidence))

    assert classify("один ККМ", fiscal_qr=False, llm=llm).confidence == confidence
