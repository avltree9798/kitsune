"""Email verification: ``MustVerifyEmail`` mixin, the ``VerifyEmail`` notification, ``verified`` middleware and routes."""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
from typing import Any, Awaitable, Callable

from kitsune.http.exceptions import HttpException
from kitsune.http.response import JsonResponse, Redirect, Response
from kitsune.notifications import MailMessage, Notification

Next = Callable[[Any], Awaitable[Response]]


class Verified:
    """Event: a user verified their email address."""

    def __init__(self, user: Any) -> None:
        self.user = user


class VerifyEmail(Notification):
    def via(self, notifiable: Any) -> list[str]:
        return ["mail"]

    def verification_url(self, notifiable: Any) -> str:
        from kitsune.foundation.application import Application

        app = Application.get_instance()
        minutes = app.make("config").get("auth.verification.expire", 60)
        return app.make("url").temporary_signed_route(
            "verification.verify", _dt.timedelta(minutes=minutes),
            {"id": notifiable.get_key(), "hash": hashlib.sha1(notifiable.get_email_for_verification().encode()).hexdigest()})

    def to_mail(self, notifiable: Any) -> MailMessage:
        return (MailMessage().subject("Verify your email address").line("Please confirm your email address to finish setting up your account.")
                .action("Verify email address", self.verification_url(notifiable)).line("If you did not create an account, no further action is required."))


class MustVerifyEmail:
    """Mixin for the user model (needs an ``email_verified_at`` column)."""

    def has_verified_email(self) -> bool:
        return getattr(self, "email_verified_at", None) is not None

    def get_email_for_verification(self) -> str:
        return self.email  # type: ignore[attr-defined]

    async def mark_email_as_verified(self) -> bool:
        if self.has_verified_email():
            return False
        self.email_verified_at = _dt.datetime.now().replace(microsecond=0)  # type: ignore[attr-defined]
        await self.save()  # type: ignore[attr-defined]
        from kitsune.foundation.application import Application

        await Application.get_instance().make("events").dispatch(Verified(self))
        return True

    async def send_email_verification_notification(self) -> None:
        await self.notify(VerifyEmail())  # type: ignore[attr-defined]


class EnsureEmailIsVerified:
    """``verified`` middleware: unverified users get a redirect to ``verification.notice`` (or a 403 JSON body)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        user = await request.user()
        if user is None or not hasattr(user, "has_verified_email") or not user.has_verified_email():
            if request.expects_json():
                return JsonResponse({"message": "Your email address is not verified."}, 403)
            router = self.app.make("router")
            if not router.has_route("verification.notice"):
                raise HttpException(403, "Your email address is not verified.")
            return Redirect(router.url("verification.notice"))
        return await next(request)


def register_verification_routes(app: Any) -> None:
    """Registers ``verification.notice``, ``verification.verify`` and ``verification.send`` (all behind ``web`` + ``auth``)."""
    router = app.make("router")

    async def notice(request: Any):
        user = await request.user()
        if user.has_verified_email():
            return Redirect(app.make("config").get("auth.home", "/"))
        return JsonResponse({"message": "Verify your email address."}, 200) if request.expects_json() else "Verify your email address: check your inbox for the link."

    async def verify(request: Any, id: str, hash: str):
        user = await request.user()
        valid = str(user.get_key()) == str(id) and hmac.compare_digest(hashlib.sha1(user.get_email_for_verification().encode()).hexdigest(), hash)
        if not valid:
            raise HttpException(403, "Invalid verification link.")
        await user.mark_email_as_verified()
        return JsonResponse({"message": "Email verified."}) if request.expects_json() else Redirect(app.make("config").get("auth.home", "/"))

    async def send(request: Any):
        user = await request.user()
        if user.has_verified_email():
            return Redirect(app.make("config").get("auth.home", "/"))
        await user.send_email_verification_notification()
        return JsonResponse({"message": "Verification link sent."}, 202) if request.expects_json() else Redirect("/email/verify")

    router.get("/email/verify", notice).middleware("web", "auth").name("verification.notice")
    router.get("/email/verify/{id}/{hash}", verify).middleware("web", "auth", "signed").name("verification.verify")
    router.post("/email/verification-notification", send).middleware("web", "auth", "throttle:6,1").name("verification.send")
