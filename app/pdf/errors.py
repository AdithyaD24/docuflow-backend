"""Errors raised by PDF processing. All are permanent: retrying the same bytes can't help."""


class PdfRejectedError(Exception):
    """The file is not something we will process. `code` is stable and shown to users."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
