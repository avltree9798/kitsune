"""Cashier: Stripe billing (subscriptions, one-off charges, invoices, checkout, webhooks) without the Stripe SDK.

Register ``kitsune.cashier.CashierServiceProvider``, add :class:`~kitsune.cashier.billable.Billable` to the user model, set ``cashier.key`` / ``cashier.secret`` /
``cashier.webhook.secret`` (``STRIPE_KEY`` / ``STRIPE_SECRET`` / ``STRIPE_WEBHOOK_SECRET``) and point a Stripe webhook at ``/stripe/webhook``.
"""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any

from kitsune.cashier.billable import Billable, CashierError, CustomerAlreadyCreated, IncompletePayment, InvalidCustomer, Payment, SubscriptionBuilder
from kitsune.cashier.models import Subscription, SubscriptionItem
from kitsune.cashier.stripe import StripeClient, StripeError, WebhookSignatureError, verify_signature
from kitsune.foundation.provider import ServiceProvider
from kitsune.http.exceptions import HttpException
from kitsune.http.response import Response


class WebhookReceived:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload


class WebhookHandled:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload


class CashierManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.http_client: Any = None
        self._client: StripeClient | None = None

    def setting(self, key: str, default: Any = None) -> Any:
        return self.app.make("config").get(f"cashier.{key}", default)

    def currency(self) -> str:
        return str(self.setting("currency", "usd")).lower()

    def client(self) -> StripeClient:
        if self._client is None:
            self._client = StripeClient(self.setting("secret") or "", self.setting("api_version", "2024-06-20"), self.setting("api_base", "https://api.stripe.com"), self.http_client)
        return self._client

    def reset(self) -> None:
        self._client = None

    def model(self) -> Any:
        from kitsune.support.helpers import import_string

        configured = self.setting("model", "app.models.user.User")
        return import_string(configured) if isinstance(configured, str) else configured

    async def find_billable(self, stripe_id: str | None) -> Any:
        return await self.model().where("stripe_id", stripe_id).first() if stripe_id else None


class WebhookController:
    """Handles the events that keep local subscription rows in step with Stripe; everything else is acknowledged and surfaced through ``WebhookReceived``."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any) -> Response:
        cashier = self.app.make("cashier")
        secret = cashier.setting("webhook.secret")
        if not secret:
            raise HttpException(500, "Stripe webhooks are disabled until cashier.webhook.secret (STRIPE_WEBHOOK_SECRET) is set: refusing to trust unsigned events.")
        body = await request.body()
        try:
            verify_signature(body, request.headers.get("stripe-signature", ""), secret, int(cashier.setting("webhook.tolerance", 300)))
        except WebhookSignatureError as exc:
            raise HttpException(403, str(exc))
        try:
            payload = json.loads(body)
            event_type, data = payload["type"], payload["data"]["object"]
        except (ValueError, KeyError, TypeError):
            raise HttpException(400, "Malformed webhook payload.")
        events = self.app.make("events")
        await events.dispatch(WebhookReceived(payload))
        method = getattr(self, "handle_" + event_type.replace(".", "_"), None)
        if method is None:
            return Response("Webhook Received", 200)
        await method(cashier, data)
        await events.dispatch(WebhookHandled(payload))
        return Response("Webhook Handled", 200)

    async def handle_customer_subscription_created(self, cashier: CashierManager, data: dict[str, Any]) -> None:
        owner = await cashier.find_billable(data.get("customer"))
        if owner is None or await Subscription.where("stripe_id", data["id"]).first() is not None:
            return
        subscription = await Subscription.create({"user_id": str(owner.get_key()), "type": (data.get("metadata") or {}).get("type", "default"), "stripe_id": data["id"],
                                                  "stripe_status": data.get("status", "incomplete"), "stripe_price": None, "quantity": None})
        await subscription.sync_from_stripe(data)

    async def handle_customer_subscription_updated(self, cashier: CashierManager, data: dict[str, Any]) -> None:
        subscription = await Subscription.where("stripe_id", data["id"]).first()
        if subscription is None:
            return
        if data.get("status") == "incomplete_expired":
            for item in await subscription.items():
                await item.delete()
            await subscription.delete()
            return
        await subscription.sync_from_stripe(data)

    async def handle_customer_subscription_deleted(self, cashier: CashierManager, data: dict[str, Any]) -> None:
        subscription = await Subscription.where("stripe_id", data["id"]).first()
        if subscription is not None:
            subscription.stripe_status, subscription.ends_at = "canceled", _dt.datetime.now().replace(microsecond=0)
            await subscription.save()

    async def handle_customer_updated(self, cashier: CashierManager, data: dict[str, Any]) -> None:
        owner = await cashier.find_billable(data.get("id"))
        default = (data.get("invoice_settings") or {}).get("default_payment_method")
        if owner is not None and default is None:
            owner.pm_type = owner.pm_last_four = None
            await owner.save()

    async def handle_customer_deleted(self, cashier: CashierManager, data: dict[str, Any]) -> None:
        owner = await cashier.find_billable(data.get("id"))
        if owner is None:
            return
        for subscription in await owner.subscriptions().get():
            for item in await subscription.items():
                await item.delete()
            await subscription.delete()
        owner.stripe_id = owner.pm_type = owner.pm_last_four = owner.trial_ends_at = None
        await owner.save()

    async def handle_payment_method_automatically_updated(self, cashier: CashierManager, data: dict[str, Any]) -> None:
        owner = await cashier.find_billable(data.get("customer"))
        card = data.get("card") or {}
        if owner is not None and owner.pm_last_four is not None:
            owner.pm_type, owner.pm_last_four = card.get("brand") or owner.pm_type, card.get("last4") or owner.pm_last_four
            await owner.save()


class CashierServiceProvider(ServiceProvider):
    ignore_migrations = False

    def register(self) -> None:
        import os

        config = self.app.make("config")
        defaults = {"key": os.environ.get("STRIPE_KEY"), "secret": os.environ.get("STRIPE_SECRET"), "webhook.secret": os.environ.get("STRIPE_WEBHOOK_SECRET"),
                    "webhook.tolerance": 300, "currency": "usd", "path": "stripe", "model": "app.models.user.User", "deactivate_past_due": True, "migrations": True, "routes": True}
        for key, value in defaults.items():
            if not config.has(f"cashier.{key}"):
                config.set(f"cashier.{key}", value)
        self.app.singleton("cashier", lambda c: CashierManager(c))
        self.app.alias("cashier", CashierManager)

    def boot(self) -> None:
        config = self.app.make("config")
        if not self.ignore_migrations and config.get("cashier.migrations", True):
            self.load_migrations_from(str(Path(__file__).parent / "migrations"))
        if config.get("cashier.routes", True):
            controller = WebhookController(self.app)
            path = "/" + str(config.get("cashier.path", "stripe")).strip("/")
            self.app.make("router").post(f"{path}/webhook", controller.handle).name("cashier.webhook").without_middleware("csrf", "web")


__all__ = ["Billable", "CashierError", "CashierManager", "CashierServiceProvider", "CustomerAlreadyCreated", "IncompletePayment", "InvalidCustomer", "Payment", "StripeClient", "StripeError",
           "Subscription", "SubscriptionBuilder", "SubscriptionItem", "WebhookController", "WebhookHandled", "WebhookReceived"]
