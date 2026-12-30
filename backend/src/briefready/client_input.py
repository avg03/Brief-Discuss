"""Shape checks for text submitted through intake, answers, and voice."""

from typing import Annotated
from unicodedata import category

from pydantic import BeforeValidator, StrictStr
from pydantic_core import PydanticCustomError


def _validate_client_text(value: object) -> object:
    if not isinstance(value, str) or len(value) > 100_000:
        return value  # The request fields enforce type and size.
    if not value.strip():
        raise PydanticCustomError("client_text_blank", "Enter some text before continuing.")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise PydanticCustomError("client_text_encoding", "Use valid Unicode text.") from None
    if any(char not in "\t\r\n" and category(char) == "Cc" for char in value):
        raise PydanticCustomError("client_text_control", "Remove unsupported control characters and try again.")
    return value


ClientText = Annotated[StrictStr, BeforeValidator(_validate_client_text)]
