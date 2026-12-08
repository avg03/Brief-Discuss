import pytest
from pydantic import ValidationError

from briefready.question_forms import QuestionFormSchema, validate_answer


def test_question_forms_reject_unsupported_controls_and_choices() -> None:
    with pytest.raises(ValidationError):
        QuestionFormSchema(kind="generated_html")
    with pytest.raises(ValidationError):
        QuestionFormSchema(kind="single_choice", options=["Only one"])
    with pytest.raises(ValidationError):
        QuestionFormSchema(kind="long_text", visual_key="arbitrary_component")


def test_short_text_limit_is_enforced() -> None:
    with pytest.raises(ValueError):
        validate_answer(QuestionFormSchema(kind="short_text"), "x" * 501)
