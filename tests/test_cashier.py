"""Billing against a stateful fake Stripe server: customers, payment methods, charges, invoices, subscriptions, checkout and signed webhooks."""
import datetime as dt
import json

import pytest

from kitsune.cashier import (CashierManager, CustomerAlreadyCreated, IncompletePayment, InvalidCustomer, Payment, StripeError, Subscription, SubscriptionItem, WebhookHandled,
                             WebhookReceived)
from kitsune.cashier.stripe import sign_payload
from kitsune.facades import Event
from app.models.user import User
from stripe_fake import FakeStripe

WEBHOOK_SECRET = "whsec_test_secret"


@pytest.fixture(scope="module")
def fake():
    server = FakeStripe()
    yield server
    server.stop()


@pytest.fixture
async def stripe(app, client, fake):
    fake.reset()
    config = app.make("config")
    config.set("cashier.secret", "sk_test_fake")
    config.set("cashier.api_base", fake.url)
    config.set("cashier.webhook.secret", WEBHOOK_SECRET)
    config.set("cashier.checkout_success_url", "https://shop.test/thanks")
    config.set("cashier.checkout_cancel_url", "https://shop.test/cart")
    app.make("cashier").reset()
    return fake


@pytest.fixture
async def ann(stripe):
    return await User.create({"name": "Ann", "email": "ann@example.com", "password": "x"})


# ---- customers ---------------------------------------------------------------------------------------------------------------------------------------
async def test_customers_are_created_once_and_synced(ann, stripe):
    assert not ann.has_stripe_id()
    for call in (ann.as_stripe_customer(), ann.update_stripe_customer({}), ann.add_payment_method("pm_card_visa"), ann.upcoming_invoice(), ann.tab("x", 1), ann.invoice(), ann.billing_portal_url(), ann.charge(100, "pm_card_visa")):
        with pytest.raises(InvalidCustomer, match="not a Stripe customer yet"):
            await call
    customer = await ann.create_as_stripe_customer({"description": "VIP"})
    assert ann.stripe_id == customer["id"] and (await User.find(ann.id)).stripe_id == customer["id"]
    assert stripe.customers[customer["id"]]["email"] == "ann@example.com" and stripe.customers[customer["id"]]["description"] == "VIP"
    with pytest.raises(CustomerAlreadyCreated, match="already a Stripe customer"):
        await ann.create_as_stripe_customer()
    assert (await ann.create_or_get_stripe_customer())["id"] == customer["id"] and len([r for r in stripe.requests if r["path"] == "/v1/customers" and r["method"] == "POST"]) == 1
    ann.name = "Ann Smith"
    await ann.sync_stripe_customer_details()
    assert stripe.customers[customer["id"]]["name"] == "Ann Smith"
    bo = await User.create({"name": "Bo", "email": "bo@example.com", "password": "x"})
    assert (await bo.create_or_get_stripe_customer())["id"] != customer["id"] and bo.has_stripe_id()
    assert await ann.balance() == "0.00 USD" and (await ann.credit_balance(500, "goodwill"))["amount"] == -500 and await ann.balance() == "-5.00 USD"


async def test_payment_methods_defaults_and_removal(ann, stripe):
    assert await ann.payment_methods() == [] and await ann.default_payment_method() is None
    await ann.create_as_stripe_customer()
    setup = await ann.create_setup_intent()
    assert setup["customer"] == ann.stripe_id and setup["client_secret"]
    method = await ann.add_payment_method("pm_card_visa")
    assert method["customer"] == ann.stripe_id and (ann.pm_type, ann.pm_last_four) == ("visa", "4242")                   # the first method becomes the default
    default = await ann.default_payment_method()
    assert default["id"] == "pm_card_visa"
    await ann.add_payment_method("pm_card_mastercard")
    assert ann.pm_type == "visa" and {m["id"] for m in await ann.payment_methods()} == {"pm_card_visa", "pm_card_mastercard"}
    await ann.update_default_payment_method("pm_card_mastercard")
    assert (ann.pm_type, ann.pm_last_four) == ("mastercard", "4444") and (await User.find(ann.id)).pm_last_four == "4444"
    await ann.delete_payment_method("pm_card_visa")
    assert ann.pm_last_four == "4444"
    await ann.delete_payment_methods()
    assert (ann.pm_type, ann.pm_last_four) == (None, None) and await ann.payment_methods() == []
    stripe.customers[ann.stripe_id]["invoice_settings"]["default_payment_method"] = None
    fresh = await ann.update_default_payment_method("pm_card_visa")                                                      # an unattached method is attached on the way
    assert fresh["customer"] == ann.stripe_id
    with pytest.raises(StripeError, match="No such PaymentMethod"):
        await ann.add_payment_method("pm_unknown")


# ---- charges and refunds -----------------------------------------------------------------------------------------------------------------------------
async def test_charges_succeed_fail_or_need_action_and_can_be_refunded(ann, stripe):
    await ann.create_as_stripe_customer()
    payment = await ann.charge(2500, "pm_card_visa", {"description": "Order 7"})
    assert isinstance(payment, Payment) and payment.is_succeeded() and payment.raw_amount() == 2500 and payment.amount() == "25.00 USD" and payment.id.startswith("pi_")
    posted = [r for r in stripe.requests if r["path"] == "/v1/payment_intents"][-1]["params"]
    assert posted["amount"] == "2500" and posted["confirm"] == "true" and posted["customer"] == ann.stripe_id and posted["description"] == "Order 7" and posted["currency"] == "usd"
    with pytest.raises(StripeError, match="Your card was declined.") as declined:
        await ann.charge(1000, "pm_card_chargeDeclined")
    assert declined.value.code == "card_declined" and declined.value.decline_code == "generic_decline" and declined.value.status == 402
    with pytest.raises(IncompletePayment, match="extra confirmation action") as needs_action:
        await ann.charge(1000, "pm_card_authenticationRequired")
    assert needs_action.value.payment.requires_action() and not needs_action.value.payment.requires_payment_method()
    refund = await ann.refund(payment.id, {"amount": 1000})
    assert refund["amount"] == 1000 and refund["status"] == "succeeded" and (await ann.refund(payment.id))["amount"] == 2500
    with pytest.raises(StripeError):
        await ann.refund("pi_missing")


def test_payment_states_and_validation():
    for status, flags in (("requires_payment_method", "requires_payment_method"), ("requires_action", "requires_action"), ("requires_source_action", "requires_action"),
                          ("requires_confirmation", "requires_confirmation"), ("requires_source_confirmation", "requires_confirmation"), ("canceled", "is_canceled"),
                          ("processing", "is_processing"), ("succeeded", "is_succeeded")):
        payment = Payment({"id": "pi", "amount": 123456, "currency": "eur", "status": status})
        assert getattr(payment, flags)() is True and payment.status() == status and payment.amount() == "1,234.56 EUR"
        if flags in ("requires_payment_method", "requires_action", "requires_confirmation", "is_canceled"):
            with pytest.raises(IncompletePayment):
                payment.validate()
        else:
            assert payment.validate() is payment
    assert str(IncompletePayment(Payment({"id": "x", "status": "requires_payment_method"}))).endswith("requires a valid payment method.")
    assert str(IncompletePayment(Payment({"id": "x", "status": "canceled"}))).endswith("is incomplete.")
    assert Payment({"id": "x"}).amount() == "0.00" and Payment({"id": "x"}).raw_amount() == 0


# ---- invoices -----------------------------------------------------------------------------------------------------------------------------------------
async def test_invoices_tabs_and_upcoming(ann, stripe):
    await ann.create_as_stripe_customer()
    assert await ann.invoices() == [] and await ann.find_invoice("in_missing") is None
    with pytest.raises(StripeError, match="no attached payment source"):
        await ann.invoice_for("Setup fee", 5000)
    await ann.add_payment_method("pm_card_visa")
    await ann.tab("Extra seat", 1500)
    await ann.tab("Support", 500)
    paid = await ann.invoice()
    assert paid["status"] == "paid" and paid["total"] == 2000
    again = await ann.invoice_for("Onboarding", 9900)
    assert again["total"] == 9900 and len(await ann.invoices()) == 3                    # the first, unpaid attempt left its invoice behind, as on Stripe
    assert (await ann.find_invoice(paid["id"]))["id"] == paid["id"]
    other = await User.create({"name": "Bo", "email": "bo@example.com", "password": "x"})
    await other.create_as_stripe_customer()
    with pytest.raises(InvalidCustomer, match="does not belong"):
        await other.find_invoice(paid["id"])
    assert await ann.upcoming_invoice() is None
    await ann.new_subscription("default", "price_basic").create("pm_card_visa")
    assert (await ann.upcoming_invoice())["total"] == 1000


# ---- subscriptions -----------------------------------------------------------------------------------------------------------------------------------
async def test_creating_subscriptions_and_their_state_helpers(ann, stripe):
    subscription = await ann.new_subscription("default", "price_basic").quantity(3).with_metadata({"plan": "x"}).create("pm_card_visa")
    assert isinstance(subscription, Subscription) and subscription.stripe_status == "active" and subscription.stripe_price == "price_basic" and subscription.quantity == 3
    assert subscription.valid() and subscription.active() and subscription.recurring() and not subscription.cancelled() and not subscription.on_trial() and not subscription.ended()
    assert not subscription.on_grace_period() and not subscription.incomplete() and not subscription.past_due()
    items = await subscription.items()
    assert len(items) == 1 and isinstance(items[0], SubscriptionItem) and items[0].stripe_price == "price_basic" and items[0].quantity == 3 and items[0].stripe_product == "prod_basic"
    sent = [r for r in stripe.requests if r["path"] == "/v1/subscriptions" and r["method"] == "POST"][-1]["params"]
    assert sent["items"] == [{"price": "price_basic", "quantity": "3"}] and sent["metadata"] == {"plan": "x", "type": "default"} and sent["default_payment_method"] == "pm_card_visa"
    assert await ann.subscribed() and await ann.subscribed("default", "price_basic") and await ann.subscribed_to_price("price_basic") and not await ann.subscribed("default", "price_pro")
    assert not await ann.subscribed("other") and (await ann.subscription()).id == subscription.id and await ann.subscription("other") is None and len(await ann.subscriptions().get()) == 1
    assert not await ann.on_trial() and not ann.on_generic_trial()


async def test_trials_coupons_multiple_prices_and_anchors(ann, stripe):
    trialing = await ann.new_subscription("trialled", "price_basic").trial_days(14).with_coupon("SAVE10").with_promotion_code("promo_1").create("pm_card_visa")
    assert trialing.stripe_status == "trialing" and trialing.on_trial() and trialing.valid() and not trialing.recurring() and 13 <= (trialing.trial_ends_at - dt.datetime.now()).days <= 14
    sent = [r for r in stripe.requests if r["path"] == "/v1/subscriptions"][-1]["params"]
    assert sent["coupon"] == "SAVE10" and sent["promotion_code"] == "promo_1" and int(sent["trial_end"]) > 0
    assert await ann.on_trial("trialled") and await ann.on_trial("trialled", "price_basic") and not await ann.on_trial("trialled", "price_pro")
    until = dt.datetime.now() + dt.timedelta(days=3)
    anchored = await ann.new_subscription("anchored", ["price_a", "price_b"]).price("price_b", 2).trial_until(until).anchor_billing_cycle_on(until + dt.timedelta(days=30)).create()
    assert anchored.stripe_price is None and anchored.quantity is None and len(await anchored.items()) == 2
    sent = [r for r in stripe.requests if r["path"] == "/v1/subscriptions"][-1]["params"]
    assert sent["items"] == [{"price": "price_a"}, {"price": "price_b", "quantity": "2"}] and sent["trial_end"] == str(int(until.timestamp())) and "billing_cycle_anchor" in sent
    skipped = await ann.new_subscription("skipped", "price_basic").trial_days(30).skip_trial().create("pm_card_visa")
    assert skipped.stripe_status == "active" and "trial_end" not in [r for r in stripe.requests if r["path"] == "/v1/subscriptions"][-1]["params"]
    added = await ann.new_subscription("added", "price_basic").trial_days(2).add()
    assert added.stripe_status == "trialing"
    with pytest.raises(ValueError, match="Several prices"):
        ann.new_subscription("x", ["price_a", "price_b"]).quantity(2)
    ann.trial_ends_at = dt.datetime.now() + dt.timedelta(days=5)
    assert ann.on_generic_trial() and await ann.on_trial()
    ann.trial_ends_at = dt.datetime.now() - dt.timedelta(days=5)
    assert not ann.on_generic_trial()


async def test_incomplete_payments_raise_but_leave_a_row_to_resume(ann, stripe):
    await ann.create_as_stripe_customer()
    with pytest.raises(IncompletePayment, match="requires a valid payment method") as caught:
        await ann.new_subscription("default", "price_basic").create("pm_card_chargeDeclined")
    assert caught.value.payment.requires_payment_method()
    row = await ann.subscription()
    assert row.incomplete() and not row.active() and not row.valid() and not await ann.subscribed()
    with pytest.raises(IncompletePayment, match="extra confirmation action"):
        await ann.new_subscription("sca", "price_basic").create("pm_card_authenticationRequired")
    payment = await (await ann.subscription("sca")).latest_payment()
    assert payment.requires_action()
    assert await (await ann.subscription()).latest_payment() is not None
    trial_row = await ann.new_subscription("trial", "price_basic").trial_days(7).create("pm_card_visa")
    assert await trial_row.latest_payment() is None


async def test_swapping_quantities_and_syncing(ann, stripe):
    subscription = await ann.new_subscription("default", "price_basic").create("pm_card_visa")
    swapped = await subscription.swap("price_pro")
    assert swapped.stripe_price == "price_pro" and [i.stripe_price for i in await swapped.items()] == ["price_pro"]
    sent = [r for r in stripe.requests if r["method"] == "POST" and r["path"].startswith("/v1/subscriptions/")][-1]["params"]
    assert sent["proration_behavior"] == "create_prorations" and sent["cancel_at_period_end"] == "false" and any(e.get("deleted") == "true" for e in sent["items"])
    both = await subscription.swap(["price_pro", "price_addon"])
    assert both.stripe_price is None and {i.stripe_price for i in await both.items()} == {"price_pro", "price_addon"}
    back = await subscription.swap("price_pro", {"payment_behavior": "pending_if_incomplete"})
    assert back.stripe_price == "price_pro"
    assert (await back.increment_quantity()).quantity == 2 and (await back.increment_quantity(3)).quantity == 5 and (await back.decrement_quantity(2)).quantity == 3 and (await back.decrement_quantity(10)).quantity == 1
    assert (await back.update_quantity(7)).quantity == 7
    two = await ann.new_subscription("multi", ["price_a", "price_b"]).create("pm_card_visa")
    with pytest.raises(ValueError, match="several prices"):
        await two.update_quantity(2)
    assert (await two.update_quantity(4, "price_b")).quantity is None and sorted(i.quantity for i in await two.items()) == [1, 4]
    with pytest.raises(ValueError, match="no item for price"):
        await two.update_quantity(2, "price_zzz")
    stripe.subscriptions[back.stripe_id]["status"] = "past_due"
    assert (await back.sync_stripe_status()).past_due() and not back.active() and not back.valid()


async def test_cancelling_resuming_and_extending(ann, stripe):
    subscription = await ann.new_subscription("default", "price_basic").create("pm_card_visa")
    cancelled = await subscription.cancel()
    assert cancelled.cancelled() and cancelled.on_grace_period() and cancelled.active() and cancelled.valid() and not cancelled.recurring() and not cancelled.ended()
    assert abs((cancelled.ends_at - dt.datetime.now()).days - 30) <= 1 and await ann.subscribed()
    resumed = await cancelled.resume()
    assert not resumed.cancelled() and resumed.ends_at is None and resumed.recurring()
    with pytest.raises(ValueError, match="not within its grace period"):
        await resumed.resume()
    when = dt.datetime.now() + dt.timedelta(days=10)
    scheduled = await resumed.cancel_at(when)
    assert scheduled.on_grace_period() and abs((scheduled.ends_at - when).total_seconds()) < 5
    await scheduled.cancel_now()
    assert scheduled.stripe_status == "canceled" and scheduled.ended() and not scheduled.valid() and not await ann.subscribed()
    resynced = await scheduled.sync_stripe_status()                                                         # Stripe reports the end through ended_at
    assert resynced.stripe_status == "canceled" and resynced.ended()
    trialling = await ann.new_subscription("trial", "price_basic").trial_days(10).create("pm_card_visa")
    cancelled_trial = await trialling.cancel()
    assert cancelled_trial.ends_at == cancelled_trial.trial_ends_at and cancelled_trial.on_trial() and cancelled_trial.on_grace_period()
    resumed_trial = await cancelled_trial.resume()
    assert not resumed_trial.cancelled() and resumed_trial.on_trial()
    extended = await resumed_trial.extend_trial(dt.datetime.now() + dt.timedelta(days=30))
    assert 29 <= (extended.trial_ends_at - dt.datetime.now()).days <= 30
    with pytest.raises(ValueError, match="date in the future"):
        await extended.extend_trial(dt.datetime.now() - dt.timedelta(days=1))
    with pytest.raises(StripeError, match="No such subscription"):
        gone = await ann.new_subscription("gone", "price_basic").create("pm_card_visa")
        del stripe.subscriptions[gone.stripe_id]
        await gone.sync_stripe_status()


async def test_past_due_subscriptions_follow_the_deactivation_setting(app, ann, stripe):
    subscription = await ann.new_subscription("default", "price_basic").create("pm_card_visa")
    subscription.stripe_status = "past_due"
    assert subscription.past_due() and not subscription.active()
    app.make("config").set("cashier.deactivate_past_due", False)
    assert subscription.active() and subscription.valid()
    subscription.stripe_status = "incomplete_expired"
    assert not subscription.active()


# ---- checkout, portal, coupons -------------------------------------------------------------------------------------------------------------------------
async def test_checkout_sessions_the_billing_portal_and_coupons(ann, stripe):
    session = await ann.checkout(["price_basic", "price_pro"], mode="subscription")
    assert session["url"].startswith("https://checkout.stripe.test/") and session["mode"] == "subscription" and ann.has_stripe_id()
    sent = [r for r in stripe.requests if r["path"] == "/v1/checkout/sessions"][-1]["params"]
    assert sent["line_items"] == [{"price": "price_basic", "quantity": "1"}, {"price": "price_pro", "quantity": "1"}] and sent["success_url"] == "https://shop.test/thanks" and sent["cancel_url"] == "https://shop.test/cart"
    await ann.checkout({"price_basic": 3}, {"allow_promotion_codes": True})
    sent = [r for r in stripe.requests if r["path"] == "/v1/checkout/sessions"][-1]["params"]
    assert sent["mode"] == "payment" and sent["line_items"] == [{"price": "price_basic", "quantity": "3"}] and sent["allow_promotion_codes"] == "true"
    await ann.checkout("price_one")
    assert [r for r in stripe.requests if r["path"] == "/v1/checkout/sessions"][-1]["params"]["line_items"] == [{"price": "price_one", "quantity": "1"}]
    charge = await ann.checkout_charge(1999, "Poster", 2, {"locale": "en"})
    line = [r for r in stripe.requests if r["path"] == "/v1/checkout/sessions"][-1]["params"]["line_items"][0]
    assert charge["mode"] == "payment" and line == {"price_data": {"currency": "usd", "product_data": {"name": "Poster"}, "unit_amount": "1999"}, "quantity": "2"}
    assert (await ann.billing_portal_url()).startswith("https://billing.stripe.test/") and await ann.billing_portal_url("https://shop.test/account")
    assert [r for r in stripe.requests if r["path"] == "/v1/billing_portal/sessions"][-1]["params"]["return_url"] == "https://shop.test/account"
    await ann.apply_coupon("WELCOME")
    assert stripe.customers[ann.stripe_id]["coupon"] == "WELCOME"


# ---- webhooks -----------------------------------------------------------------------------------------------------------------------------------------
def event(type_, obj):
    return json.dumps({"id": "evt_1", "type": type_, "data": {"object": obj}}).encode()


async def deliver(client, payload, secret=WEBHOOK_SECRET, header=None):
    return await client.post("/stripe/webhook", content=payload, headers={"Stripe-Signature": header if header is not None else sign_payload(payload, secret), "Content-Type": "application/json"})


async def test_webhooks_require_a_valid_recent_signature(app, client, stripe):
    payload = event("customer.subscription.created", {"id": "sub_x", "customer": "cus_none"})
    (await deliver(client, payload)).assert_ok().assert_see("Webhook Handled")
    (await deliver(client, payload, header="")).assert_forbidden()
    (await deliver(client, payload, secret="whsec_other")).assert_forbidden()
    (await deliver(client, payload, header=sign_payload(payload, WEBHOOK_SECRET, 1000))).assert_forbidden()
    (await deliver(client, payload + b" ", header=sign_payload(payload, WEBHOOK_SECRET))).assert_forbidden()      # the body changed after signing
    for bad in (b"not json", b"[]", b'{"type": 1}', b'{"data": {}}'):
        (await deliver(client, bad)).assert_status(400)
    app.make("config").set("cashier.webhook.secret", None)
    (await deliver(client, payload)).assert_status(500)


async def test_webhook_subscription_lifecycle(app, client, ann, stripe):
    await ann.create_as_stripe_customer()
    received, handled = [], []
    app.make("events").listen(WebhookReceived, lambda e: received.append(e.payload["type"]))
    app.make("events").listen(WebhookHandled, lambda e: handled.append(e.payload["type"]))
    remote = {"id": "sub_hook", "customer": ann.stripe_id, "status": "active", "metadata": {"type": "team"}, "trial_end": None, "cancel_at_period_end": False,
              "items": {"data": [{"id": "si_1", "price": {"id": "price_basic", "product": "prod_basic"}, "quantity": 2}]}}
    (await deliver(client, event("customer.subscription.created", remote))).assert_ok()
    created = await Subscription.where("stripe_id", "sub_hook").first()
    assert created.type == "team" and created.user_id == str(ann.id) and created.quantity == 2 and created.stripe_price == "price_basic" and len(await created.items()) == 1
    (await deliver(client, event("customer.subscription.created", remote))).assert_ok()                                      # a replayed event creates nothing new
    assert len(await Subscription.where("stripe_id", "sub_hook").get()) == 1
    updated = {**remote, "status": "past_due", "items": {"data": [{"id": "si_1", "price": {"id": "price_pro", "product": "prod_pro"}, "quantity": 5}, {"id": "si_2", "price": {"id": "price_x"}, "quantity": 1}]}}
    (await deliver(client, event("customer.subscription.updated", updated))).assert_ok()
    refreshed = await Subscription.find(created.id)
    assert refreshed.stripe_status == "past_due" and refreshed.stripe_price is None and sorted(i.stripe_price for i in await refreshed.items()) == ["price_pro", "price_x"]
    (await deliver(client, event("customer.subscription.updated", {**remote, "items": {"data": [{"id": "si_1", "price": {"id": "price_pro"}, "quantity": 1}]}}, ))).assert_ok()
    assert [i.stripe_id for i in await (await Subscription.find(created.id)).items()] == ["si_1"]                           # items no longer on Stripe are removed
    (await deliver(client, event("customer.subscription.updated", {**remote, "cancel_at_period_end": True, "current_period_end": 4102444800}))).assert_ok()
    assert (await Subscription.find(created.id)).on_grace_period()
    (await deliver(client, event("customer.subscription.updated", {"id": "sub_unknown", "status": "active"}))).assert_ok()
    (await deliver(client, event("customer.subscription.deleted", remote))).assert_ok()
    deleted = await Subscription.find(created.id)
    assert deleted.stripe_status == "canceled" and deleted.ended()
    (await deliver(client, event("customer.subscription.deleted", {"id": "sub_unknown"}))).assert_ok()
    (await deliver(client, event("customer.subscription.updated", {**remote, "status": "incomplete_expired"}))).assert_ok()
    assert await Subscription.find(created.id) is None and await SubscriptionItem.where("subscription_id", created.id).get() == []
    (await deliver(client, event("invoice.payment_action_required", {"id": "in_1"}))).assert_ok().assert_see("Webhook Received")
    assert received.count("customer.subscription.created") == 2 and "invoice.payment_action_required" in received and "invoice.payment_action_required" not in handled and "customer.subscription.deleted" in handled


async def test_webhooks_for_customers_and_payment_methods(client, ann, stripe):
    await ann.create_as_stripe_customer()
    await ann.add_payment_method("pm_card_visa")
    (await deliver(client, event("payment_method.automatically_updated", {"customer": ann.stripe_id, "card": {"brand": "visa", "last4": "1111"}}))).assert_ok()
    assert (await User.find(ann.id)).pm_last_four == "1111"
    (await deliver(client, event("payment_method.automatically_updated", {"customer": "cus_none", "card": {"last4": "9"}}))).assert_ok()
    (await deliver(client, event("customer.updated", {"id": ann.stripe_id, "invoice_settings": {"default_payment_method": "pm_card_visa"}}))).assert_ok()
    assert (await User.find(ann.id)).pm_last_four == "1111"
    (await deliver(client, event("customer.updated", {"id": ann.stripe_id, "invoice_settings": {"default_payment_method": None}}))).assert_ok()
    assert (await User.find(ann.id)).pm_last_four is None
    (await deliver(client, event("payment_method.automatically_updated", {"customer": ann.stripe_id, "card": {"last4": "7"}}))).assert_ok()
    assert (await User.find(ann.id)).pm_last_four is None                                                                  # no card on file locally: nothing to update
    subscription = await ann.new_subscription("default", "price_basic").create("pm_card_visa")
    (await deliver(client, event("customer.updated", {"id": "cus_unknown"}))).assert_ok()
    (await deliver(client, event("customer.deleted", {"id": "cus_unknown"}))).assert_ok()
    (await deliver(client, event("customer.deleted", {"id": ann.stripe_id}))).assert_ok()
    gone = await User.find(ann.id)
    assert gone.stripe_id is None and await Subscription.find(subscription.id) is None and await SubscriptionItem.where("subscription_id", subscription.id).get() == []


async def test_manager_configuration(app, stripe):
    manager = app.make("cashier")
    assert isinstance(manager, CashierManager) and manager.currency() == "usd" and manager.model() is User
    app.make("config").set("cashier.currency", "GBP")
    assert manager.currency() == "gbp"
    app.make("config").set("cashier.model", User)
    assert manager.model() is User and await manager.find_billable(None) is None and await manager.find_billable("cus_nobody") is None
    app.make("config").set("cashier.secret", None)
    manager.reset()
    with pytest.raises(ValueError, match="needs a secret key"):
        manager.client()
    assert manager.client is not None


async def test_errors_other_than_not_found_propagate(ann, stripe):
    await ann.create_as_stripe_customer()
    stripe.fail_next = (403, ("invalid_request_error", "Not allowed with this key"))
    with pytest.raises(StripeError, match="Not allowed with this key"):
        await ann.find_invoice("in_1")
    stripe.fail_next = (429, ("rate_limit_error", "Too many requests"))
    with pytest.raises(StripeError, match="Too many requests"):
        await ann.upcoming_invoice()


async def test_builder_quantity_for_a_named_price_and_provider_options(tmp_path, ann, stripe):
    builder = ann.new_subscription("x", ["price_a", "price_b"]).quantity(3, "price_b")
    assert builder.items == {"price_a": None, "price_b": 3}
    subscription = await ann.new_subscription("single", "price_a").create("pm_card_visa")
    assert (await subscription.update_quantity(2)).quantity == 2
    from kitsune.cashier import CashierServiceProvider
    from kitsune.foundation import Application

    preset = Application.configure(tmp_path / "preset").with_config({"session.driver": "array", "cashier.currency": "eur", "cashier.routes": False, "cashier.migrations": False}).create()
    preset.register(CashierServiceProvider)
    assert preset.make("config").get("cashier.currency") == "eur" and preset.migration_paths == [] and not preset.make("router").has_route("cashier.webhook")
    custom_path = Application.configure(tmp_path / "path").with_config({"session.driver": "array", "cashier.path": "/billing/hooks/"}).create()
    custom_path.register(CashierServiceProvider)
    assert custom_path.make("router").url("cashier.webhook") == "/billing/hooks/webhook"
    CashierServiceProvider.ignore_migrations = True
    try:
        skipped = Application.configure(tmp_path / "skipped").with_config({"session.driver": "array"}).create()
        skipped.register(CashierServiceProvider)
        assert skipped.migration_paths == []
    finally:
        CashierServiceProvider.ignore_migrations = False
