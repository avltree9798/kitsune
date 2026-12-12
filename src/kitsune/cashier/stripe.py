"""A small Stripe client (form-encoded requests, idempotency keys, typed errors) and webhook signature verification: no SDK needed."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

import httpx

API_BASE = "https://api.stripe.com"
API_VERSION = "2024-06-20"


class StripeError(Exception):
    """An error returned by the Stripe API (``type``: card_error, invalid_request_error, api_error, ...)."""

    def __init__(self, status: int, error: dict[str, Any]) -> None:
        super().__init__(error.get("message") or f"Stripe error ({status})")
        self.status, self.type, self.code = status, error.get("type"), error.get("code")
        self.param, self.decline_code, self.payment_intent = error.get("param"), error.get("decline_code"), error.get("payment_intent")
        self.raw = error


class WebhookSignatureError(Exception):
    pass


def encode(params: Any, prefix: str = "") -> list[tuple[str, str]]:
    """Stripe's nested form encoding: ``{"items": [{"price": "p"}]}`` -> ``items[0][price]=p``; booleans become ``true``/``false``; ``None`` is dropped."""
    pairs: list[tuple[str, str]] = []
    if isinstance(params, dict):
        for key, value in params.items():
            pairs.extend(encode(value, f"{prefix}[{key}]" if prefix else str(key)))
    elif isinstance(params, (list, tuple)):
        for index, value in enumerate(params):
            pairs.extend(encode(value, f"{prefix}[{index}]"))
    elif params is not None:
        pairs.append((prefix, "true" if params is True else "false" if params is False else str(params)))
    return pairs


class StripeClient:
    def __init__(self, secret: str, api_version: str = API_VERSION, base: str = API_BASE, client: httpx.AsyncClient | None = None, retries: int = 2, timeout: float = 30) -> None:
        if not secret:
            raise ValueError("Stripe needs a secret key: set cashier.secret (STRIPE_SECRET).")
        self.secret, self.api_version, self.base, self._client, self.retries, self.timeout = secret, api_version, base.rstrip("/"), client, retries, timeout

    async def request(self, method: str, path: str, params: dict[str, Any] | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.secret}", "Stripe-Version": self.api_version, "User-Agent": "Kitsune-Cashier"}
        pairs = encode(params or {})
        kwargs: dict[str, Any] = {"params": pairs} if method.upper() in ("GET", "DELETE") else {"data": dict(pairs)}      # encoded keys are unique
        if method.upper() == "POST":
            headers["Idempotency-Key"] = idempotency_key or secrets.token_hex(16)         # makes the automatic retries below safe
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                if self._client is not None:
                    response = await self._client.request(method, self.base + path, headers=headers, **kwargs)
                else:
                    async with httpx.AsyncClient(timeout=self.timeout) as client:
                        response = await client.request(method, self.base + path, headers=headers, **kwargs)
            except httpx.TransportError as exc:
                last = exc
                continue
            if response.status_code >= 500 and attempt < self.retries:
                continue
            body = response.json() if response.content else {}
            if response.status_code >= 400:
                raise StripeError(response.status_code, body.get("error", {}) if isinstance(body, dict) else {})
            return body
        raise ConnectionError(f"Could not reach Stripe: {last}")

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.request("GET", path, params)

    async def post(self, path: str, params: dict[str, Any] | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        return await self.request("POST", path, params, idempotency_key)

    async def delete(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.request("DELETE", path, params)


def sign_payload(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    """Build a ``Stripe-Signature`` header (what Stripe sends; used by tests and ``stripe trigger``-style tooling)."""
    stamp = int(timestamp if timestamp is not None else time.time())
    digest = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={digest}"


def verify_signature(payload: bytes, header: str, secret: str, tolerance: int = 300) -> None:
    """Raise :class:`WebhookSignatureError` unless one ``v1`` signature matches (constant-time) and the timestamp is within ``tolerance`` seconds."""
    if not header:
        raise WebhookSignatureError("The Stripe-Signature header is missing.")
    fields: dict[str, list[str]] = {}
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        fields.setdefault(key, []).append(value)
    try:
        stamp = int(fields["t"][0])
    except (KeyError, ValueError):
        raise WebhookSignatureError("The Stripe-Signature header has no valid timestamp.")
    expected = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in fields.get("v1", [])):
        raise WebhookSignatureError("No signatures found matching the expected signature for payload.")
    if tolerance and abs(time.time() - stamp) > tolerance:
        raise WebhookSignatureError("Timestamp outside the tolerance zone.")
