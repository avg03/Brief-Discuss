"""Provider and validation errors shared by backend layers."""


class ModelConfigurationError(ValueError):
    """The configured provider or a required setting is missing."""


class ModelOutputError(Exception):
    """The provider response could not be used safely."""


class ModelUnavailableError(Exception):
    """The configured model was unavailable after bounded retries."""

    def __init__(self, message: str, *, diagnostic: str | None = None, retryable: bool = True,
                 code: str | None = None) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic
        self.retryable = retryable
        self.code = code

