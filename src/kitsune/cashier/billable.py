from __future__ import annotations

import datetime as _dt
from typing import Any

from kitsune.cashier.models import Subscription, SubscriptionItem, _from_timestamp, _now
from kitsune.cashier.stripe import StripeClient, StripeError


class CashierError(Exception):
    pass


class CustomerAlreadyCreated(CashierError):
    pass


class InvalidCustomer(CashierError):
    pass


class IncompletePayment(CashierError):
    """The payment needs the customer: a new card (``requires_payment_method``) or authentication (``requires_action``)."""

    def __init__(self, payment: "Payment") -> None:
        reason = "requires a valid payment method" if payment.requires_payment_method() else "requires an extra confirmation action" if payment.requires_action() else "is incomplete"
        super().__init__(f"The payment attempt failed: it {reason}.")
        self.payment = payment


class Payment:
    """Wraps a Stripe PaymentIntent."""

    def __init__(self, intent: dict[str, Any]) -> None:
        self.intent = intent

    @property
    def id(self) -> str:
        return self.intent["id"]

    def raw_amount(self) -> int:
        return int(self.intent.get("amount", 0))

    def amount(self) -> str:
        return f"{self.raw_amount() / 100:,.2f} {str(self.intent.get('currency', '')).upper()}".strip()

    def status(self) -> str:
        return self.intent.get("status", "")

    def requires_payment_method(self) -> bool:
        return self.status() == "requires_payment_method"

    def requires_action(self) -> bool:
        return self.status() in ("requires_action", "requires_source_action")

    def requires_confirmation(self) -> bool:
        return self.status() in ("requires_confirmation", "requires_source_confirmation")

    def is_canceled(self) -> bool:
        return self.status() == "canceled"

    def is_succeeded(self) -> bool:
        return self.status() == "succeeded"

    def is_processing(self) -> bool:
        return self.status() == "processing"

    def validate(self) -> "Payment":
        if self.requires_payment_method() or self.requires_action() or self.requires_confirmation() or self.is_canceled():
            raise IncompletePayment(self)
        return self


def _cashier() -> Any:
    from kitsune.foundation.application import Application

    return Application.get_instance().make("cashier")


class SubscriptionBuilder:
    def __init__(self, owner: Any, type_: str, prices: str | list[str]) -> None:
        self.owner, self.type = owner, type_
        self.items: dict[str, int | None] = {}
        for price in ([prices] if isinstance(prices, str) else prices):
            self.items[price] = None
        self._trial_days: int | None = None
        self._trial_until: _dt.datetime | None = None
        self._skip_trial = False
        self._metadata: dict[str, Any] = {}
        self._coupon: str | None = None
        self._promotion_code: str | None = None
        self._anchor: int | None = None

    def price(self, price: str, quantity: int | None = 1) -> "SubscriptionBuilder":
        self.items[price] = quantity
        return self

    def quantity(self, quantity: int, price: str | None = None) -> "SubscriptionBuilder":
        if price is None:
            if len(self.items) != 1:
                raise ValueError("Several prices: pass the price this quantity is for.")
            price = next(iter(self.items))
        self.items[price] = quantity
        return self

    def trial_days(self, days: int) -> "SubscriptionBuilder":
        self._trial_days = days
        return self

    def trial_until(self, when: _dt.datetime) -> "SubscriptionBuilder":
        self._trial_until = when
        return self

    def skip_trial(self) -> "SubscriptionBuilder":
        self._skip_trial = True
        return self

    def with_metadata(self, metadata: dict[str, Any]) -> "SubscriptionBuilder":
        self._metadata = metadata
        return self

    def with_coupon(self, coupon: str) -> "SubscriptionBuilder":
        self._coupon = coupon
        return self

    def with_promotion_code(self, code: str) -> "SubscriptionBuilder":
        self._promotion_code = code
        return self

    def anchor_billing_cycle_on(self, when: _dt.datetime) -> "SubscriptionBuilder":
        self._anchor = int(when.timestamp())
        return self

    def _payload(self, payment_method: str | None) -> dict[str, Any]:
        payload: dict[str, Any] = {"items": [{"price": p, **({"quantity": q} if q is not None else {})} for p, q in self.items.items()], "payment_behavior": "allow_incomplete",
                                   "expand": ["latest_invoice.payment_intent"], "metadata": {**self._metadata, "type": self.type}}
        if payment_method:
            payload["default_payment_method"] = payment_method
        trial_end: int | None = None
        if not self._skip_trial:
            if self._trial_until is not None:
                trial_end = int(self._trial_until.timestamp())
            elif self._trial_days is not None:
                trial_end = int((_now() + _dt.timedelta(days=self._trial_days)).timestamp())
        if trial_end:
            payload["trial_end"] = trial_end
        if self._coupon:
            payload["coupon"] = self._coupon
        if self._promotion_code:
            payload["promotion_code"] = self._promotion_code
        if self._anchor:
            payload["billing_cycle_anchor"] = self._anchor
        return payload

    async def create(self, payment_method: str | None = None, customer_options: dict[str, Any] | None = None) -> Subscription:
        """Create the subscription; raises :class:`IncompletePayment` when the first payment needs the customer (the local row is still stored, as ``incomplete``)."""
        await self.owner.create_or_get_stripe_customer(customer_options or {})
        if payment_method:
            await self.owner.update_default_payment_method(payment_method)
        remote = await _cashier().client().post("/v1/subscriptions", {"customer": self.owner.stripe_id, **self._payload(payment_method or None)})
        return await self._store(remote)

    async def add(self) -> Subscription:
        """Create it with no payment method on file (trials, or invoices that will be paid later)."""
        return await self.create()

    async def _store(self, remote: dict[str, Any]) -> Subscription:
        trial = _from_timestamp(remote.get("trial_end")) if remote.get("status") == "trialing" else None
        subscription = await Subscription.create({"user_id": str(self.owner.get_key()), "type": self.type, "stripe_id": remote["id"], "stripe_status": remote["status"], "stripe_price": None,
                                                  "quantity": None, "trial_ends_at": trial, "ends_at": None})
        await subscription.sync_from_stripe(remote)
        intent = (remote.get("latest_invoice") or {}).get("payment_intent") if isinstance(remote.get("latest_invoice"), dict) else None
        if remote["status"] == "incomplete" and isinstance(intent, dict):
            raise IncompletePayment(Payment(intent))
        return subscription


class Billable:
    """Mixin for the billable model (usually ``User``). The table needs ``stripe_id``, ``pm_type``, ``pm_last_four`` and ``trial_ends_at`` (a migration ships with Cashier)."""

    def _stripe(self) -> StripeClient:
        return _cashier().client()

    def has_stripe_id(self) -> bool:
        return bool(getattr(self, "stripe_id", None))

    def _assert_customer(self) -> None:
        if not self.has_stripe_id():
            raise InvalidCustomer(f"{type(self).__name__} is not a Stripe customer yet. See the create_as_stripe_customer method.")

    # -- customer --------------------------------------------------------------------------------------------------------------------
    def stripe_name(self) -> str | None:
        return getattr(self, "name", None)

    def stripe_email(self) -> str | None:
        return getattr(self, "email", None)

    async def create_as_stripe_customer(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.has_stripe_id():
            raise CustomerAlreadyCreated(f"{type(self).__name__} is already a Stripe customer with ID {self.stripe_id}.")
        payload = {"name": self.stripe_name(), "email": self.stripe_email(), **(options or {})}
        customer = await self._stripe().post("/v1/customers", payload)
        self.stripe_id = customer["id"]
        await self.save()
        return customer

    async def create_or_get_stripe_customer(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.as_stripe_customer() if self.has_stripe_id() else await self.create_as_stripe_customer(options)

    async def as_stripe_customer(self, expand: list[str] | None = None) -> dict[str, Any]:
        self._assert_customer()
        return await self._stripe().get(f"/v1/customers/{self.stripe_id}", {"expand": expand or []})

    async def update_stripe_customer(self, options: dict[str, Any]) -> dict[str, Any]:
        self._assert_customer()
        return await self._stripe().post(f"/v1/customers/{self.stripe_id}", options)

    async def sync_stripe_customer_details(self) -> dict[str, Any]:
        return await self.update_stripe_customer({"name": self.stripe_name(), "email": self.stripe_email()})

    async def balance(self) -> str:
        customer = await self.as_stripe_customer()
        return Payment({"amount": customer.get("balance", 0), "currency": _cashier().currency()}).amount()

    async def credit_balance(self, amount: int, description: str | None = None) -> dict[str, Any]:
        """Add credit (negative balance) in minor units."""
        self._assert_customer()
        return await self._stripe().post(f"/v1/customers/{self.stripe_id}/balance_transactions", {"amount": -abs(amount), "currency": _cashier().currency(), "description": description})

    # -- payment methods -------------------------------------------------------------------------------------------------------------
    async def create_setup_intent(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        await self.create_or_get_stripe_customer()
        return await self._stripe().post("/v1/setup_intents", {"customer": self.stripe_id, **(options or {})})

    async def add_payment_method(self, payment_method: str) -> dict[str, Any]:
        self._assert_customer()
        method = await self._stripe().post(f"/v1/payment_methods/{payment_method}/attach", {"customer": self.stripe_id})
        if not getattr(self, "pm_type", None):
            await self.update_default_payment_method(method["id"])
        return method

    async def payment_methods(self, type_: str = "card") -> list[dict[str, Any]]:
        if not self.has_stripe_id():
            return []
        return (await self._stripe().get("/v1/payment_methods", {"customer": self.stripe_id, "type": type_})).get("data", [])

    async def default_payment_method(self) -> dict[str, Any] | None:
        if not self.has_stripe_id():
            return None
        customer = await self.as_stripe_customer(["invoice_settings.default_payment_method"])
        default = (customer.get("invoice_settings") or {}).get("default_payment_method")
        return default if isinstance(default, dict) else None

    async def update_default_payment_method(self, payment_method: str) -> dict[str, Any]:
        self._assert_customer()
        method = await self._stripe().get(f"/v1/payment_methods/{payment_method}")
        if method.get("customer") != self.stripe_id:
            method = await self._stripe().post(f"/v1/payment_methods/{payment_method}/attach", {"customer": self.stripe_id})
        await self._stripe().post(f"/v1/customers/{self.stripe_id}", {"invoice_settings": {"default_payment_method": method["id"]}})
        card = method.get("card") or {}
        self.pm_type, self.pm_last_four = (card.get("brand") or method.get("type")), card.get("last4")
        await self.save()
        return method

    async def delete_payment_method(self, payment_method: str) -> None:
        self._assert_customer()
        await self._stripe().post(f"/v1/payment_methods/{payment_method}/detach")
        default = await self.default_payment_method()
        if default is None:
            self.pm_type = self.pm_last_four = None
            await self.save()

    async def delete_payment_methods(self, type_: str = "card") -> None:
        for method in await self.payment_methods(type_):
            await self.delete_payment_method(method["id"])

    # -- charges ---------------------------------------------------------------------------------------------------------------------
    async def charge(self, amount: int, payment_method: str, options: dict[str, Any] | None = None) -> Payment:
        """Charge ``amount`` (minor units, e.g. 1000 = 10.00) immediately; raises :class:`IncompletePayment` if it needs the customer or ``StripeError`` if declined."""
        self._assert_customer()
        intent = await self._stripe().post("/v1/payment_intents", {"amount": amount, "currency": _cashier().currency(), "customer": self.stripe_id, "payment_method": payment_method,
                                                                   "confirm": True, "off_session": False, "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
                                                                   **(options or {})})
        return Payment(intent).validate()

    async def refund(self, payment_intent: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._stripe().post("/v1/refunds", {"payment_intent": payment_intent, **(options or {})})

    # -- invoices --------------------------------------------------------------------------------------------------------------------
    async def tab(self, description: str, amount: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Add a pending invoice item."""
        self._assert_customer()
        return await self._stripe().post("/v1/invoiceitems", {"customer": self.stripe_id, "amount": amount, "currency": _cashier().currency(), "description": description, **(options or {})})

    async def invoice(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoice pending items and pay it with the default payment method."""
        self._assert_customer()
        created = await self._stripe().post("/v1/invoices", {"customer": self.stripe_id, "pending_invoice_items_behavior": "include", **(options or {})})
        return await self._stripe().post(f"/v1/invoices/{created['id']}/pay")

    async def invoice_for(self, description: str, amount: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        await self.tab(description, amount)
        return await self.invoice(options)

    async def invoices(self) -> list[dict[str, Any]]:
        return (await self._stripe().get("/v1/invoices", {"customer": self.stripe_id})).get("data", []) if self.has_stripe_id() else []

    async def find_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        try:
            invoice = await self._stripe().get(f"/v1/invoices/{invoice_id}")
        except StripeError as exc:
            if exc.status == 404:
                return None
            raise
        if invoice.get("customer") != getattr(self, "stripe_id", None):
            raise InvalidCustomer(f"The invoice [{invoice_id}] does not belong to this customer.")
        return invoice

    async def upcoming_invoice(self) -> dict[str, Any] | None:
        self._assert_customer()
        try:
            return await self._stripe().get("/v1/invoices/upcoming", {"customer": self.stripe_id})
        except StripeError as exc:
            if exc.status == 404:
                return None
            raise

    # -- subscriptions -----------------------------------------------------------------------------------------------------------------
    def new_subscription(self, type_: str, prices: str | list[str]) -> SubscriptionBuilder:
        return SubscriptionBuilder(self, type_, prices)

    def subscriptions(self) -> Any:
        return Subscription.where("user_id", str(self.get_key())).order_by("created_at", "desc")  # type: ignore[attr-defined]

    async def subscription(self, type_: str = "default") -> Subscription | None:
        return await self.subscriptions().where("type", type_).first()

    async def subscribed(self, type_: str = "default", price: str | None = None) -> bool:
        subscription = await self.subscription(type_)
        if subscription is None or not subscription.valid():
            return False
        return price is None or await self._has_price(subscription, price)

    async def subscribed_to_price(self, price: str, type_: str = "default") -> bool:
        return await self.subscribed(type_, price)

    @staticmethod
    async def _has_price(subscription: Subscription, price: str) -> bool:
        return any(i.stripe_price == price for i in await subscription.items()) or subscription.stripe_price == price

    async def on_trial(self, type_: str = "default", price: str | None = None) -> bool:
        if type_ == "default" and price is None and self.on_generic_trial():
            return True
        subscription = await self.subscription(type_)
        return subscription is not None and subscription.on_trial() and (price is None or await self._has_price(subscription, price))

    def on_generic_trial(self) -> bool:
        trial = getattr(self, "trial_ends_at", None)
        return trial is not None and trial > _now()

    # -- checkout and portal -----------------------------------------------------------------------------------------------------------------
    async def checkout(self, prices: str | list[str] | dict[str, int], options: dict[str, Any] | None = None, mode: str | None = None) -> dict[str, Any]:
        """A Stripe Checkout session (``["url"]`` is where to send the customer). ``mode`` defaults to ``subscription`` for recurring-looking calls, else ``payment``."""
        await self.create_or_get_stripe_customer()
        entries = [{"price": p, "quantity": q} for p, q in prices.items()] if isinstance(prices, dict) else [{"price": p, "quantity": 1} for p in ([prices] if isinstance(prices, str) else prices)]
        cashier = _cashier()
        payload = {"customer": self.stripe_id, "mode": mode or "payment", "line_items": entries, "success_url": cashier.setting("checkout_success_url", "/"),
                   "cancel_url": cashier.setting("checkout_cancel_url", "/"), **(options or {})}
        return await self._stripe().post("/v1/checkout/sessions", payload)

    async def checkout_charge(self, amount: int, name: str, quantity: int = 1, options: dict[str, Any] | None = None) -> dict[str, Any]:
        await self.create_or_get_stripe_customer()
        cashier = _cashier()
        line = {"price_data": {"currency": cashier.currency(), "product_data": {"name": name}, "unit_amount": amount}, "quantity": quantity}
        return await self._stripe().post("/v1/checkout/sessions", {"customer": self.stripe_id, "mode": "payment", "line_items": [line], "success_url": cashier.setting("checkout_success_url", "/"),
                                                                    "cancel_url": cashier.setting("checkout_cancel_url", "/"), **(options or {})})

    async def billing_portal_url(self, return_url: str | None = None) -> str:
        self._assert_customer()
        session = await self._stripe().post("/v1/billing_portal/sessions", {"customer": self.stripe_id, "return_url": return_url or _cashier().setting("checkout_success_url", "/")})
        return session["url"]

    async def apply_coupon(self, coupon: str) -> dict[str, Any]:
        return await self.update_stripe_customer({"coupon": coupon})
