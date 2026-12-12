"""Stripe encoding, retries with idempotency, errors and webhook signatures."""
import json
import time

import httpx
import pytest

from kitsune.cashier.stripe import StripeClient, StripeError, WebhookSignatureError, encode, sign_payload, verify_signature


def test_nested_form_encoding():
    assert encode({"a": 1, "b": {"c": "x", "d": [1, 2]}, "items": [{"price": "p", "quantity": 2}], "flag": True, "off": False, "gone": None}) == [
        ("a", "1"), ("b[c]", "x"), ("b[d][0]", "1"), ("b[d][1]", "2"), ("items[0][price]", "p"), ("items[0][quantity]", "2"), ("flag", "true"), ("off", "false")]
    assert encode({}) == [] and encode({"empty": []}) == [] and encode(("x",), "k") == [("k[0]", "x")]


async def test_requests_carry_auth_version_and_idempotency_keys():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "cus_1"})

    stripe = StripeClient("sk_test_x", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert (await stripe.post("/v1/customers", {"email": "a@b.co", "metadata": {"k": "v"}}))["id"] == "cus_1"
    post = seen[0]
    assert post.headers["authorization"] == "Bearer sk_test_x" and post.headers["stripe-version"] and len(post.headers["idempotency-key"]) == 32
    assert dict(httpx.QueryParams(post.content.decode())) == {"email": "a@b.co", "metadata[k]": "v"}
    await stripe.post("/v1/customers", {}, idempotency_key="fixed")
    assert seen[1].headers["idempotency-key"] == "fixed"
    await stripe.get("/v1/customers", {"limit": 3, "expand": ["data.x"]})
    assert "idempotency-key" not in seen[2].headers and seen[2].url.params["limit"] == "3" and seen[2].url.params["expand[0]"] == "data.x"
    await stripe.delete("/v1/customers/cus_1")
    assert seen[3].method == "DELETE"


async def test_api_errors_become_typed_exceptions():
    body = {"error": {"type": "card_error", "code": "card_declined", "message": "Your card was declined.", "param": "source", "decline_code": "generic_decline", "payment_intent": {"id": "pi_1"}}}
    stripe = StripeClient("sk", client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(402, json=body))))
    with pytest.raises(StripeError, match="Your card was declined.") as caught:
        await stripe.post("/v1/payment_intents", {})
    e = caught.value
    assert (e.status, e.type, e.code, e.param, e.decline_code, e.payment_intent["id"]) == (402, "card_error", "card_declined", "source", "generic_decline", "pi_1") and e.raw == body["error"]
    for response in (httpx.Response(400, json={}), httpx.Response(400, json=[1]), httpx.Response(404)):
        with pytest.raises(StripeError, match="Stripe error"):
            await StripeClient("sk", client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r, _x=response: _x))).get("/v1/x")


async def test_server_errors_and_network_failures_are_retried_with_the_same_idempotency_key():
    keys = []
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        keys.append(request.headers["idempotency-key"])
        if calls["n"] == 1:
            raise httpx.ConnectError("reset")
        if calls["n"] == 2:
            return httpx.Response(503, json={"error": {"type": "api_error"}})
        return httpx.Response(200, json={"id": "ok"})

    stripe = StripeClient("sk", client=httpx.AsyncClient(transport=httpx.MockTransport(flaky)), retries=2)
    assert (await stripe.post("/v1/charges", {}))["id"] == "ok" and calls["n"] == 3 and len(set(keys)) == 1
    always_down = StripeClient("sk", client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")))), retries=1)
    with pytest.raises(ConnectionError, match="Could not reach Stripe"):
        await always_down.get("/v1/x")
    exhausted = StripeClient("sk", client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500, json={"error": {"message": "boom"}}))), retries=1)
    with pytest.raises(StripeError, match="boom"):
        await exhausted.get("/v1/x")
    with pytest.raises(ValueError, match="needs a secret key"):
        StripeClient("")


async def test_default_client_over_a_real_socket():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"auth": self.headers["Authorization"]}).encode())

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert (await StripeClient("sk_live", base=f"http://127.0.0.1:{server.server_port}").get("/v1/x"))["auth"] == "Bearer sk_live"
    finally:
        server.shutdown()


def test_webhook_signatures():
    payload, secret = b'{"id":"evt_1"}', "whsec_test"
    verify_signature(payload, sign_payload(payload, secret), secret)
    header = sign_payload(payload, secret)
    stamp = header.split(",")[0]
    for bad, message in (("", "missing"), ("v1=abc", "no valid timestamp"), ("t=abc,v1=x", "no valid timestamp"), (f"{stamp},v1=deadbeef", "matching the expected"), (stamp, "matching the expected"),
                         (sign_payload(payload, "other"), "matching the expected"), (sign_payload(b"tampered", secret), "matching the expected"),
                         (sign_payload(payload, secret, int(time.time()) - 3600), "tolerance"), (sign_payload(payload, secret, int(time.time()) + 3600), "tolerance")):
        with pytest.raises(WebhookSignatureError, match=message):
            verify_signature(payload, bad, secret)
    multiple = f"{stamp},v1=old,{header.split(',')[1]}"
    verify_signature(payload, multiple, secret)                                                          # during secret rotation Stripe sends several v1 values
    verify_signature(payload, sign_payload(payload, secret, int(time.time()) - 3600), secret, tolerance=0)   # tolerance 0 disables the age check
