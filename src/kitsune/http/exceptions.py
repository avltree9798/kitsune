"""HTTP-level exceptions. Raise these anywhere; the exception handler turns them into responses."""

from __future__ import annotations

from typing import Any

from kitsune.validation.exceptions import ValidationException

__all__ = ["ValidationException", "HttpException", "NotFoundHttpException", "MethodNotAllowedHttpException", "TokenMismatchException", "ThrottleRequestsException",
           "InvalidSignatureException", "AuthenticationException", "AuthorisationException", "abort", "abort_if", "abort_unless"]


class HttpException(Exception):
    def __init__(self, status_code: int = 500, message: str = "", headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.headers = headers or {}


class NotFoundHttpException(HttpException):
    def __init__(self, message: str = "", headers: dict[str, str] | None = None) -> None:
        super().__init__(404, message, headers)


class MethodNotAllowedHttpException(HttpException):
    def __init__(self, allowed: list[str], message: str = "") -> None:
        super().__init__(405, message, {"Allow": ", ".join(allowed)})
        self.allowed = allowed


class TokenMismatchException(HttpException):
    def __init__(self, message: str = "CSRF token mismatch.") -> None:
        super().__init__(419, message)


class ThrottleRequestsException(HttpException):
    def __init__(self, message: str = "Too Many Attempts.", headers: dict[str, str] | None = None) -> None:
        super().__init__(429, message, headers)


class InvalidSignatureException(HttpException):
    def __init__(self, message: str = "Invalid signature.") -> None:
        super().__init__(403, message)


class AuthenticationException(Exception):
    def __init__(self, message: str = "Unauthenticated.", guards: list[str] | None = None, redirect_to: str | None = None) -> None:
        super().__init__(message)
        self.guards = guards or []
        self.redirect_to = redirect_to


class AuthorisationException(HttpException):
    def __init__(self, message: str = "This action is unauthorised.", status: int = 403) -> None:
        super().__init__(status, message)


def abort(status_code: int, message: str = "", headers: dict[str, str] | None = None) -> None:
    if status_code == 404:
        raise NotFoundHttpException(message, headers)
    if status_code == 403:
        exc = AuthorisationException(message or "This action is unauthorised.")
        exc.headers = headers or {}
        raise exc
    raise HttpException(status_code, message, headers)


def abort_if(condition: Any, status_code: int, message: str = "", headers: dict[str, str] | None = None) -> None:
    if condition:
        abort(status_code, message, headers)


def abort_unless(condition: Any, status_code: int, message: str = "", headers: dict[str, str] | None = None) -> None:
    if not condition:
        abort(status_code, message, headers)
