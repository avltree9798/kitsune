from __future__ import annotations

import datetime as _dt
from typing import Any, Optional

from kitsune.database import Model


def _now() -> _dt.datetime:
    return _dt.datetime.now().replace(microsecond=0)       # whole seconds: MySQL rounds fractions on insert, which could move "now" into the future


def _from_timestamp(value: Any) -> _dt.datetime | None:
    return _dt.datetime.fromtimestamp(int(value)) if value else None


class SubscriptionItem(Model):
    __table__ = "subscription_items"
    __fillable__ = ["subscription_id", "stripe_id", "stripe_product", "stripe_price", "quantity"]

    id: Optional[int] = None
    subscription_id: int
    stripe_id: str
    stripe_product: str = ""
    stripe_price: str = ""
    quantity: Optional[int] = None
    created_at: Optional[_dt.datetime] = None
    updated_at: Optional[_dt.datetime] = None


class Subscription(Model):
    __table__ = "subscriptions"
    __fillable__ = ["user_id", "type", "stripe_id", "stripe_status", "stripe_price", "quantity", "trial_ends_at", "ends_at"]

    id: Optional[int] = None
    user_id: str
    type: str
    stripe_id: str
    stripe_status: str
    stripe_price: Optional[str] = None
    quantity: Optional[int] = None
    trial_ends_at: Optional[_dt.datetime] = None
    ends_at: Optional[_dt.datetime] = None
    created_at: Optional[_dt.datetime] = None
    updated_at: Optional[_dt.datetime] = None

    # -- state --------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _config(key: str, default: Any) -> Any:
        from kitsune.foundation.application import Application

        return Application.get_instance().make("config").get(f"cashier.{key}", default)

    def incomplete(self) -> bool:
        return self.stripe_status == "incomplete"

    def past_due(self) -> bool:
        return self.stripe_status == "past_due"

    def on_trial(self) -> bool:
        return self.trial_ends_at is not None and self.trial_ends_at > _now()

    def cancelled(self) -> bool:
        return self.ends_at is not None

    def on_grace_period(self) -> bool:
        return self.ends_at is not None and self.ends_at > _now()

    def ended(self) -> bool:
        return self.cancelled() and not self.on_grace_period()

    def recurring(self) -> bool:
        return not self.on_trial() and not self.cancelled()

    def active(self) -> bool:
        if self.stripe_status in ("incomplete", "incomplete_expired") or (self._config("deactivate_past_due", True) and self.past_due()):
            return False
        return self.ends_at is None or self.on_grace_period()

    def valid(self) -> bool:
        return self.active() or self.on_trial()

    # -- Stripe ---------------------------------------------------------------------------------------------------------------------
    def _stripe(self) -> Any:
        from kitsune.foundation.application import Application

        return Application.get_instance().make("cashier").client()

    async def items(self) -> list[SubscriptionItem]:
        return list(await SubscriptionItem.where("subscription_id", self.id).get())

    async def as_stripe_subscription(self, expand: list[str] | None = None) -> dict[str, Any]:
        return await self._stripe().get(f"/v1/subscriptions/{self.stripe_id}", {"expand": expand or []})

    async def sync_from_stripe(self, remote: dict[str, Any]) -> "Subscription":
        """Copy status, price, quantity and dates from a Stripe subscription object, including its items."""
        items = remote.get("items", {}).get("data", [])
        self.stripe_status = remote.get("status", self.stripe_status)
        self.stripe_price = items[0]["price"]["id"] if len(items) == 1 else None
        self.quantity = items[0].get("quantity") if len(items) == 1 else None
        self.trial_ends_at = _from_timestamp(remote.get("trial_end")) if remote.get("status") == "trialing" or (self.trial_ends_at and self.trial_ends_at > _now()) else None
        if remote.get("cancel_at_period_end"):
            self.ends_at = _from_timestamp(remote.get("current_period_end"))
        elif remote.get("cancel_at"):
            self.ends_at = _from_timestamp(remote["cancel_at"])
        elif remote.get("ended_at"):
            self.ends_at = _from_timestamp(remote["ended_at"])
        else:
            self.ends_at = None
        await self.save()
        known = {i.stripe_id: i for i in await self.items()}
        for item in items:
            row = known.pop(item["id"], None)
            data = {"stripe_id": item["id"], "stripe_product": item["price"].get("product", ""), "stripe_price": item["price"]["id"], "quantity": item.get("quantity")}
            if row is None:
                await SubscriptionItem.create({"subscription_id": self.id, **data})
            else:
                row.fill(data)
                await row.save()
        for stale in known.values():
            await stale.delete()
        return self

    async def sync_stripe_status(self) -> "Subscription":
        return await self.sync_from_stripe(await self.as_stripe_subscription())

    async def update_quantity(self, quantity: int, price: str | None = None) -> "Subscription":
        item_id = await self._single_item_id(price)
        remote = await self._stripe().post(f"/v1/subscriptions/{self.stripe_id}", {"items": [{"id": item_id, "quantity": quantity}], "proration_behavior": "create_prorations"})
        return await self.sync_from_stripe(remote)

    async def increment_quantity(self, count: int = 1, price: str | None = None) -> "Subscription":
        return await self.update_quantity((self.quantity or 1) + count, price)

    async def decrement_quantity(self, count: int = 1, price: str | None = None) -> "Subscription":
        return await self.update_quantity(max(1, (self.quantity or 1) - count), price)

    async def _single_item_id(self, price: str | None) -> str:
        items = await self.items()
        if price:
            match = next((i for i in items if i.stripe_price == price), None)
            if match is None:
                raise ValueError(f"The subscription has no item for price [{price}].")
            return match.stripe_id
        if len(items) != 1:
            raise ValueError("This subscription has several prices: say which one (price=...).")
        return items[0].stripe_id

    async def swap(self, prices: str | list[str], options: dict[str, Any] | None = None) -> "Subscription":
        """Move to other price(s); items no longer wanted are deleted, prorations are created, a cancellation is cleared."""
        wanted = [prices] if isinstance(prices, str) else list(prices)
        current = {i.stripe_price: i for i in await self.items()}
        entries: list[dict[str, Any]] = [{"id": current[p].stripe_id, "quantity": current[p].quantity or 1} if p in current else {"price": p, "quantity": 1} for p in wanted]
        entries += [{"id": i.stripe_id, "deleted": True} for p, i in current.items() if p not in wanted]
        remote = await self._stripe().post(f"/v1/subscriptions/{self.stripe_id}", {"items": entries, "proration_behavior": "create_prorations", "cancel_at_period_end": False, **(options or {})})
        return await self.sync_from_stripe(remote)

    async def cancel(self) -> "Subscription":
        """Cancel at the end of the billing period (a grace period) or, on a trial, at the end of the trial."""
        remote = await self._stripe().post(f"/v1/subscriptions/{self.stripe_id}", {"cancel_at_period_end": True})
        await self.sync_from_stripe(remote)
        if self.on_trial() and self.trial_ends_at:
            self.ends_at = self.trial_ends_at
            await self.save()
        return self

    async def cancel_at(self, when: _dt.datetime) -> "Subscription":
        return await self.sync_from_stripe(await self._stripe().post(f"/v1/subscriptions/{self.stripe_id}", {"cancel_at": int(when.timestamp())}))

    async def cancel_now(self) -> "Subscription":
        await self._stripe().delete(f"/v1/subscriptions/{self.stripe_id}")
        self.stripe_status, self.ends_at = "canceled", _now()
        await self.save()
        return self

    async def resume(self) -> "Subscription":
        if not self.on_grace_period():
            raise ValueError("Unable to resume a subscription that is not within its grace period.")
        remote = await self._stripe().post(f"/v1/subscriptions/{self.stripe_id}", {"cancel_at_period_end": False, "trial_end": "now" if not self.on_trial() else int(self.trial_ends_at.timestamp())})
        return await self.sync_from_stripe(remote)

    async def extend_trial(self, until: _dt.datetime) -> "Subscription":
        if until <= _now():
            raise ValueError("Extending a trial needs a date in the future.")
        remote = await self._stripe().post(f"/v1/subscriptions/{self.stripe_id}", {"trial_end": int(until.timestamp()), "proration_behavior": "none"})
        self.trial_ends_at = until
        return await self.sync_from_stripe(remote)

    async def latest_payment(self) -> Any:
        from kitsune.cashier.billable import Payment

        remote = await self.as_stripe_subscription(["latest_invoice.payment_intent"])
        intent = (remote.get("latest_invoice") or {}).get("payment_intent")
        return Payment(intent) if isinstance(intent, dict) else None
