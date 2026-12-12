"""A small AWS client: Signature Version 4 signing (headers and presigned URLs) over ``httpx``.

It is what the S3 disk, the SES mail transport, the SQS queue driver and the DynamoDB cache store are built on, so Kitsune needs no AWS SDK.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import os
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class AwsError(Exception):
    """An AWS API answered with an error status."""

    def __init__(self, status: int, code: str, message: str, body: str = "") -> None:
        super().__init__(f"{code or status}: {message}".strip(": "))
        self.status, self.code, self.message, self.body = status, code, message, body


class Credentials:
    def __init__(self, key: str, secret: str, token: str | None = None) -> None:
        self.key, self.secret, self.token = key, secret, token

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "Credentials":
        key = config.get("key") or os.environ.get("AWS_ACCESS_KEY_ID")
        secret = config.get("secret") or os.environ.get("AWS_SECRET_ACCESS_KEY")
        if not key or not secret:
            raise ValueError("AWS credentials are missing: set 'key' and 'secret' in the configuration, or AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY.")
        return cls(key, secret, config.get("token") or os.environ.get("AWS_SESSION_TOKEN"))


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def _quote(value: str) -> str:
    return quote(value, safe="-_.~")


def canonical_query(params: dict[str, Any] | list[tuple[str, Any]]) -> str:
    pairs = params.items() if isinstance(params, dict) else params
    return "&".join(f"{_quote(str(k))}={_quote(str(v))}" for k, v in sorted((str(k), str(v)) for k, v in pairs))


def signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    return _hmac(_hmac(_hmac(_hmac(("AWS4" + secret).encode(), date), region), service), "aws4_request")


def sign(method: str, url: str, headers: dict[str, str], payload_hash: str, credentials: Credentials, region: str, service: str,
         now: _dt.datetime | None = None, double_encode: bool = True) -> dict[str, str]:
    """Return ``headers`` plus ``x-amz-date`` and ``Authorization`` (and the session token header when there is one)."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    stamp, date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    parts = urlsplit(url)
    signed = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    signed["host"] = signed.get("host") or parts.netloc
    signed["x-amz-date"] = stamp
    if credentials.token:
        signed["x-amz-security-token"] = credentials.token
    names = sorted(signed)
    path = parts.path or "/"
    canonical_path = quote(path, safe="/-_.~") if double_encode else path           # the path as sent is already encoded once; only S3 signs it as-is
    pairs = [p.split("=", 1) if "=" in p else [p, ""] for p in parts.query.split("&") if p]
    query = canonical_query([(_unquote(k), _unquote(v)) for k, v in pairs])
    canonical = "\n".join([method.upper(), canonical_path, query, "".join(f"{n}:{signed[n]}\n" for n in names), ";".join(names), payload_hash])
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    signature = hmac.new(signing_key(credentials.secret, date, region, service), to_sign.encode(), hashlib.sha256).hexdigest()
    out = dict(headers)
    out["x-amz-date"] = stamp
    if credentials.token:
        out["x-amz-security-token"] = credentials.token
    out["Authorization"] = f"AWS4-HMAC-SHA256 Credential={credentials.key}/{scope}, SignedHeaders={';'.join(names)}, Signature={signature}"
    return out


def _unquote(value: str) -> str:
    from urllib.parse import unquote

    return unquote(value)


def presign(method: str, url: str, expires: int, credentials: Credentials, region: str, service: str, now: _dt.datetime | None = None,
            extra_query: dict[str, str] | None = None) -> str:
    """A presigned URL (query-string authentication): anyone holding it may make that one request until it expires."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    stamp, date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    parts = urlsplit(url)
    scope = f"{date}/{region}/{service}/aws4_request"
    query: dict[str, str] = {k: _unquote(v) for k, v in (p.split("=", 1) if "=" in p else (p, "") for p in parts.query.split("&") if p)}
    query.update(extra_query or {})
    query.update({"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{credentials.key}/{scope}", "X-Amz-Date": stamp,
                  "X-Amz-Expires": str(int(expires)), "X-Amz-SignedHeaders": "host"})
    if credentials.token:
        query["X-Amz-Security-Token"] = credentials.token
    canonical_path = parts.path or "/"                      # presigning is used for S3 only: its path is signed as sent
    canonical = "\n".join([method.upper(), canonical_path, canonical_query(query), f"host:{parts.netloc}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    query["X-Amz-Signature"] = hmac.new(signing_key(credentials.secret, date, region, service), to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{parts.scheme}://{parts.netloc}{parts.path or '/'}?{canonical_query(query)}"


class AwsClient:
    """Signs and sends requests for one service in one region. ``endpoint`` overrides the host (LocalStack, MinIO, moto, VPC endpoints)."""

    def __init__(self, config: dict[str, Any], service: str, endpoint: str | None = None, timeout: float = 30) -> None:
        self.config, self.service = config, service
        self.region = config.get("region") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
        self.endpoint = (endpoint or config.get("endpoint") or "").rstrip("/") or None
        self.credentials = Credentials.from_config(config)
        self.timeout = timeout

    def host_url(self, default_host: str) -> str:
        return self.endpoint or f"https://{default_host}"

    async def request(self, method: str, url: str, *, headers: dict[str, str] | None = None, body: bytes = b"", params: dict[str, Any] | None = None,
                      double_encode: bool = True, expected: tuple[int, ...] = (200, 201, 202, 204, 206)) -> httpx.Response:
        if params:
            url = f"{url}?{canonical_query(params)}"
        payload_hash = hashlib.sha256(body).hexdigest()
        send_headers = {**(headers or {}), "x-amz-content-sha256": payload_hash} if self.service == "s3" else dict(headers or {})
        signed = sign(method, url, send_headers, payload_hash, self.credentials, self.region, self.service, double_encode=double_encode)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.request(method, url, headers=signed, content=body)
        if response.status_code not in expected:
            raise self.error_from(response)
        return response

    @staticmethod
    def error_from(response: httpx.Response) -> AwsError:
        import re

        text = response.text
        code = (re.search(r"<Code>([^<]*)</Code>", text) or re.search(r'"__type"\s*:\s*"([^"]*)"', text) or re.search(r'"code"\s*:\s*"([^"]*)"', text))
        message = re.search(r"<Message>([^<]*)</Message>", text) or re.search(r'"[Mm]essage"\s*:\s*"([^"]*)"', text)
        return AwsError(response.status_code, code.group(1).split("#")[-1] if code else "", message.group(1) if message else response.reason_phrase, text)
