from __future__ import annotations


class PipelineError(Exception):
    """A classified failure with a stable error code."""

    code: str = "internal_error"
    retryable: bool = False

    def __init__(
        self,
        code: str | None = None,
        detail: str | None = None,
        *,
        usage: object | None = None,
        conservative_charge: bool = False,
    ) -> None:
        if code:
            self.code = code
        self.detail = detail
        self.usage = usage
        self.conservative_charge = conservative_charge
        super().__init__(f"{self.code}: {detail}" if detail else self.code)


class PermanentError(PipelineError):
    """Retrying cannot help: bad file, unsupported type, invalid model output."""

    retryable = False


class TransientError(PipelineError):
    """A dependency failed; retry with backoff."""

    retryable = True


def code_of(exc: BaseException) -> str:
    if isinstance(exc, PipelineError):
        return exc.code
    return "internal_error"
