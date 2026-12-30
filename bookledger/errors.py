from __future__ import annotations


class BookledgerError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


class ConfigError(BookledgerError):
    def __init__(self, message: str) -> None:
        super().__init__("config_error", message, 2)


class NotFoundError(BookledgerError):
    def __init__(self, message: str) -> None:
        super().__init__("not_found", message, 5)


class ReviewRequiredError(BookledgerError):
    def __init__(self, message: str) -> None:
        super().__init__("review_required", message, 3)


class RecoveryRequiredError(BookledgerError):
    def __init__(self, message: str) -> None:
        super().__init__("recovery_required", message, 4)
