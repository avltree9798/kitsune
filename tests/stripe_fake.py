"""A stateful fake of the Stripe API (customers, payment methods, intents, subscriptions, invoices, checkout, portal), served over real HTTP."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, urlparse

NOW = lambda: int(time.time())


def unflatten(pairs):
    """``items[0][price]=p`` -> {"items": [{"price": "p"}]}."""
    out = {}
    for key, value in pairs:
        parts = re.findall(r"[^\[\]]+", key)
        node = out
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            if last:
                node[part] = value
            else:
                node = node.setdefault(part, {})                           # lists are built as dicts keyed by index, converted by _lists()
    return _lists(out)


def _lists(node):
    if isinstance(node, dict):
        if node and all(k.isdigit() for k in node):
            return [_lists(node[k]) for k in sorted(node, key=int)]
        return {k: _lists(v) for k, v in node.items()}
    return node


class FakeStripe:
    def __init__(self):
        self.state_lock = threading.Lock()
        self.reset()
        handler = self._handler()
        self.server = HTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def reset(self):
        self.customers, self.payment_methods, self.subscriptions, self.invoices, self.intents, self.items, self.requests = {}, {}, {}, {}, {}, [], []
        self.counter = 0
        self.fail_next = None
        self.idempotent = {}

    def stop(self):
        self.server.shutdown()

    def next_id(self, prefix):
        self.counter += 1
        return f"{prefix}_{self.counter:06d}"

    # -- helpers ------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def error(status, type_, message, code=None, **extra):
        return status, {"error": {"type": type_, "message": message, **({"code": code} if code else {}), **extra}}

    def price_for(self, price_id):
        return {"id": price_id, "product": "prod_" + price_id.split("_", 1)[-1], "object": "price"}

    def build_subscription(self, customer, params, default_pm):
        sid = self.next_id("sub")
        trial_end = int(params["trial_end"]) if params.get("trial_end") not in (None, "now") else None
        items = [{"id": self.next_id("si"), "price": self.price_for(i["price"]), "quantity": int(i.get("quantity", 1))} for i in params["items"]]
        pm = default_pm or self.customers[customer].get("invoice_settings", {}).get("default_payment_method")
        status = "trialing" if trial_end and trial_end > NOW() else "active"
        invoice = None
        if status == "active":
            intent_status = "succeeded"
            if pm == "pm_card_chargeDeclined" or (pm is None):
                intent_status = "requires_payment_method"
            elif pm == "pm_card_authenticationRequired":
                intent_status = "requires_action"
            if intent_status != "succeeded":
                status = "incomplete"
            intent = {"id": self.next_id("pi"), "object": "payment_intent", "amount": 1000, "currency": "usd", "status": intent_status}
            invoice = {"id": self.next_id("in"), "object": "invoice", "customer": customer, "payment_intent": intent}
        subscription = {"id": sid, "object": "subscription", "customer": customer, "status": status, "items": {"object": "list", "data": items}, "metadata": params.get("metadata", {}),
                        "trial_end": trial_end, "cancel_at_period_end": False, "current_period_end": NOW() + 30 * 86400, "cancel_at": None, "ended_at": None,
                        "latest_invoice": invoice, "default_payment_method": pm}
        self.subscriptions[sid] = subscription
        return subscription

    def view(self, subscription, expand):
        shown = dict(subscription)
        if "latest_invoice.payment_intent" not in expand and isinstance(shown.get("latest_invoice"), dict):
            shown["latest_invoice"] = shown["latest_invoice"]["id"]
        return shown

    # -- routing ---------------------------------------------------------------------------------------------------------------------
    def route(self, method, path, params, headers):
        self.requests.append({"method": method, "path": path, "params": params, "headers": headers})
        if self.fail_next:
            status, error = self.fail_next
            self.fail_next = None
            return self.error(status, *error)
        key = headers.get("Idempotency-Key")
        if method == "POST" and key in self.idempotent:
            return self.idempotent[key]
        result = self.dispatch(method, path, params)
        if method == "POST" and key and result[0] < 500:
            self.idempotent[key] = result
        return result

    def dispatch(self, method, path, p):
        expand = p.get("expand", []) if isinstance(p.get("expand"), list) else []
        if (m := re.fullmatch(r"/v1/customers", path)) and method == "POST":
            cid = self.next_id("cus")
            self.customers[cid] = {"id": cid, "object": "customer", "email": p.get("email"), "name": p.get("name"), "balance": 0, "invoice_settings": {"default_payment_method": None}, "metadata": {},
                                   **{k: v for k, v in p.items() if k not in ("email", "name", "expand")}}
            return 200, self.customers[cid]
        if (m := re.fullmatch(r"/v1/customers/(\w+)", path)):
            cid = m.group(1)
            if cid not in self.customers:
                return self.error(404, "invalid_request_error", f"No such customer: '{cid}'", "resource_missing")
            customer = self.customers[cid]
            if method == "POST":
                for k, v in p.items():
                    if k == "invoice_settings":
                        customer["invoice_settings"]["default_payment_method"] = v["default_payment_method"]
                    elif k != "expand":
                        customer[k] = v
            if "invoice_settings.default_payment_method" in expand:
                shown = json.loads(json.dumps(customer))
                pm = customer["invoice_settings"]["default_payment_method"]
                shown["invoice_settings"]["default_payment_method"] = self.payment_methods.get(pm) if pm else None
                return 200, shown
            return 200, customer
        if (m := re.fullmatch(r"/v1/customers/(\w+)/balance_transactions", path)):
            self.customers[m.group(1)]["balance"] += int(p["amount"])
            return 200, {"id": self.next_id("cbtxn"), "amount": int(p["amount"])}
        if path == "/v1/setup_intents" and method == "POST":
            return 200, {"id": self.next_id("seti"), "object": "setup_intent", "client_secret": "seti_secret", "customer": p["customer"]}
        if (m := re.fullmatch(r"/v1/payment_methods/(\w+)", path)) and method == "GET":
            pm = self.payment_methods.get(m.group(1)) or self.make_pm(m.group(1))
            return (200, pm) if pm else self.error(404, "invalid_request_error", "No such PaymentMethod", "resource_missing")
        if (m := re.fullmatch(r"/v1/payment_methods/(\w+)/attach", path)):
            pm = self.payment_methods.get(m.group(1)) or self.make_pm(m.group(1))
            if not pm:
                return self.error(404, "invalid_request_error", "No such PaymentMethod", "resource_missing")
            pm["customer"] = p["customer"]
            return 200, pm
        if (m := re.fullmatch(r"/v1/payment_methods/(\w+)/detach", path)):
            pm = self.payment_methods[m.group(1)]
            pm["customer"] = None
            for customer in self.customers.values():
                if customer["invoice_settings"]["default_payment_method"] == pm["id"]:
                    customer["invoice_settings"]["default_payment_method"] = None
            return 200, pm
        if path == "/v1/payment_methods" and method == "GET":
            return 200, {"object": "list", "data": [pm for pm in self.payment_methods.values() if pm.get("customer") == p.get("customer") and pm["type"] == p.get("type", "card")]}
        if path == "/v1/payment_intents" and method == "POST":
            pm = p["payment_method"]
            if pm == "pm_card_chargeDeclined":
                return self.error(402, "card_error", "Your card was declined.", "card_declined", decline_code="generic_decline")
            status = "requires_action" if pm == "pm_card_authenticationRequired" else "succeeded"
            intent = {"id": self.next_id("pi"), "object": "payment_intent", "amount": int(p["amount"]), "currency": p["currency"], "status": status, "customer": p["customer"]}
            self.intents[intent["id"]] = intent
            return 200, intent
        if path == "/v1/refunds" and method == "POST":
            intent = self.intents.get(p["payment_intent"])
            if intent is None:
                return self.error(404, "invalid_request_error", "No such payment_intent", "resource_missing")
            return 200, {"id": self.next_id("re"), "object": "refund", "payment_intent": p["payment_intent"], "amount": int(p.get("amount", intent["amount"])), "status": "succeeded"}
        if path == "/v1/invoiceitems" and method == "POST":
            self.items.append({"customer": p["customer"], "amount": int(p["amount"]), "description": p["description"]})
            return 200, {"id": self.next_id("ii"), "object": "invoiceitem"}
        if path == "/v1/invoices" and method == "POST":
            pending = [i for i in self.items if i["customer"] == p["customer"]]
            self.items = [i for i in self.items if i["customer"] != p["customer"]]
            iid = self.next_id("in")
            self.invoices[iid] = {"id": iid, "object": "invoice", "customer": p["customer"], "total": sum(i["amount"] for i in pending), "status": "open", "lines": pending}
            return 200, self.invoices[iid]
        if (m := re.fullmatch(r"/v1/invoices/(\w+)/pay", path)):
            invoice = self.invoices[m.group(1)]
            pm = self.customers[invoice["customer"]]["invoice_settings"]["default_payment_method"]
            if pm is None:
                return self.error(400, "invalid_request_error", "This customer has no attached payment source or default payment method.")
            invoice["status"] = "paid"
            return 200, invoice
        if path == "/v1/invoices/upcoming" and method == "GET":
            if not any(s["customer"] == p["customer"] and s["status"] in ("active", "trialing") for s in self.subscriptions.values()):
                return self.error(404, "invalid_request_error", "No upcoming invoices for customer", "invoice_upcoming_none")
            return 200, {"object": "invoice", "customer": p["customer"], "total": 1000, "status": "draft"}
        if (m := re.fullmatch(r"/v1/invoices/(\w+)", path)) and method == "GET":
            invoice = self.invoices.get(m.group(1))
            return (200, invoice) if invoice else self.error(404, "invalid_request_error", "No such invoice", "resource_missing")
        if path == "/v1/invoices" and method == "GET":
            return 200, {"object": "list", "data": [i for i in self.invoices.values() if i["customer"] == p["customer"]]}
        if path == "/v1/subscriptions" and method == "POST":
            return 200, self.view(self.build_subscription(p["customer"], p, p.get("default_payment_method")), expand)
        if (m := re.fullmatch(r"/v1/subscriptions/(\w+)", path)):
            sid = m.group(1)
            subscription = self.subscriptions.get(sid)
            if subscription is None:
                return self.error(404, "invalid_request_error", f"No such subscription: '{sid}'", "resource_missing")
            if method == "DELETE":
                subscription.update(status="canceled", ended_at=NOW(), cancel_at=None, cancel_at_period_end=False)
                return 200, subscription
            if method == "POST":
                self.update_subscription(subscription, p)
            return 200, self.view(subscription, expand)
        if path == "/v1/checkout/sessions" and method == "POST":
            return 200, {"id": self.next_id("cs"), "object": "checkout.session", "url": "https://checkout.stripe.test/c/pay/" + self.next_id("sess"), "mode": p["mode"], "customer": p["customer"]}
        if path == "/v1/billing_portal/sessions" and method == "POST":
            return 200, {"id": self.next_id("bps"), "url": "https://billing.stripe.test/p/session/" + self.next_id("s"), "customer": p["customer"]}
        return self.error(404, "invalid_request_error", f"Unrecognized request URL ({method}: {path}).")

    def make_pm(self, pm_id):
        if not pm_id.startswith("pm_card_"):
            return None
        brand = {"pm_card_visa": "visa", "pm_card_mastercard": "mastercard"}.get(pm_id, "visa")
        self.payment_methods[pm_id] = {"id": pm_id, "object": "payment_method", "type": "card", "customer": None, "card": {"brand": brand, "last4": "4242" if brand == "visa" else "4444"}}
        return self.payment_methods[pm_id]

    def update_subscription(self, subscription, p):
        if "items" in p:
            for entry in p["items"]:
                if entry.get("deleted") in ("true", True):
                    subscription["items"]["data"] = [i for i in subscription["items"]["data"] if i["id"] != entry["id"]]
                elif "id" in entry:
                    for item in subscription["items"]["data"]:
                        if item["id"] == entry["id"]:
                            item["quantity"] = int(entry.get("quantity", item["quantity"]))
                else:
                    subscription["items"]["data"].append({"id": self.next_id("si"), "price": self.price_for(entry["price"]), "quantity": int(entry.get("quantity", 1))})
        if "cancel_at_period_end" in p:
            subscription["cancel_at_period_end"] = p["cancel_at_period_end"] in ("true", True)
        if "cancel_at" in p:
            subscription["cancel_at"] = int(p["cancel_at"])
        if "trial_end" in p:
            subscription["trial_end"] = None if p["trial_end"] == "now" else int(p["trial_end"])
            subscription["status"] = "trialing" if subscription["trial_end"] and subscription["trial_end"] > NOW() else "active"

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self, method):
                url = urlparse(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                params = unflatten(parse_qsl(body if method in ("POST",) else url.query, keep_blank_values=True))
                headers = {k: v for k, v in self.headers.items()}
                with fake.state_lock:
                    try:
                        status, payload = fake.route(method, url.path, params, headers)
                    except Exception:                                       # a bug in the fake must show up as a readable failure, not a dropped connection
                        import traceback

                        status, payload = 599, {"error": {"type": "fake_server_bug", "message": traceback.format_exc()}}
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

            def do_DELETE(self):
                self.handle_any("DELETE")

            def log_message(self, *args):
                pass

        return Handler
