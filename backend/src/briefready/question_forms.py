"""Allowlisted question components and guidance metadata."""

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class QuestionFormSchema(BaseModel):
    kind: Literal["short_text", "long_text", "single_choice"] = "long_text"
    options: list[str] = Field(default_factory=list, max_length=8)
    allow_other: bool = False
    help_text: str | None = Field(default=None, max_length=700)
    visual_key: Literal["site_structure", "content_responsibility", "ordering_methods"] | None = None

    @model_validator(mode="after")
    def valid_options(self) -> "QuestionFormSchema":
        if self.kind == "single_choice":
            if len(self.options) < 2 or any(not item.strip() for item in self.options):
                raise ValueError("Single-choice questions need at least two named options")
            if len(set(self.options)) != len(self.options):
                raise ValueError("Question options must be unique")
        elif self.options or self.allow_other:
            raise ValueError("Text questions cannot declare choice options")
        return self


def text_form(*, help_text: str | None = None) -> QuestionFormSchema:
    return QuestionFormSchema(kind="long_text", help_text=help_text)


def validate_answer(form: QuestionFormSchema, raw_text: str) -> None:
    value = raw_text.strip()
    if not value:
        raise ValueError("Answer cannot be empty")
    if form.kind == "short_text" and len(value) > 500:
        raise ValueError("Short answers must be 500 characters or fewer")
    if form.kind == "single_choice" and not form.allow_other and value not in form.options:
        raise ValueError("Choose one of the available options")
