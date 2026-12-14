"""Provider and validation errors shared by backend layers."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class Failure:
    code: str
    component: str
    retryable: bool
    fallback: bool
    recovery: str
    message: str
    project_id: UUID | None = None
    execution_id: UUID | None = None


def provider_failure(status: int | None, code: object) -> Failure:
    if status in {401, 403}:
        return Failure("authentication_failed", "model", False, False, "check_credentials",
                       "Model access is temporarily unavailable.")
    if isinstance(code, str) and code.lower() in {"context_length_exceeded", "contextlengthexceeded"}:
        return Failure("context_limit_exceeded", "model", False, True, "reduce_context",
                       "This step needs a smaller amount of information to continue.")
    if status == 429:
        category = "rate_limited"
    elif status in {408, 504} or isinstance(code, str) and code.endswith("Timeout"):
        category = "provider_timeout"
    elif status in {404, 500, 502, 503} or code == "circuit_open":
        category = "provider_unavailable"
    elif status is None:
        category = "transient_external_failure"
    else:
        return Failure("invalid_configuration", "model", False, False, "check_configuration",
                       "Model access is temporarily unavailable.")
    return Failure(category, "model", status != 404 and code != "circuit_open", True, "retry",
                   "This step is temporarily unavailable. Please try again.")


class ModelConfigurationError(ValueError):
    """The configured provider or a required setting is missing."""


class ModelOutputError(Exception):
    """The provider response could not be used safely."""

    def __init__(self, message: str, *, code: str = "invalid_output", detail: str | None = None,
                 retryable: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail
        self.retryable = retryable


class ModelUnavailableError(Exception):
    """The configured model was unavailable after bounded retries."""

    def __init__(self, message: str, *, diagnostic: str | None = None, retryable: bool = True,
                 code: str | None = None, failure: Failure | None = None) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic
        self.retryable = retryable
        self.code = code
        self.failure = failure or provider_failure(None, code)


class AnswerInterpretationPending(Exception):
    """The original answer is committed and still needs interpretation."""

