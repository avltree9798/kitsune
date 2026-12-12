"""JWT encoding/decoding: round trips, tampering, algorithm confusion and time claims."""
import base64
import json
import time

import pytest

from kitsune.support import jwt


@pytest.fixture(scope="module")
def keys():
    return jwt.generate_rsa_keys(2048)


def forge(header, claims, signature=b"x"):
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    return f"{enc(header)}.{enc(claims)}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


def test_rs256_round_trip_and_key_format(keys):
    private, public = keys
    assert private.startswith(b"-----BEGIN PRIVATE KEY-----") and public.startswith(b"-----BEGIN PUBLIC KEY-----")
    token = jwt.encode({"sub": "1", "scopes": ["a"], "exp": time.time() + 60}, private)
    assert jwt.decode(token, public)["sub"] == "1" and jwt.decode(token, public.decode())["scopes"] == ["a"]
    assert jwt.encode({"a": 1}, private.decode()).count(".") == 2


def test_hs256_round_trip_and_wrong_secrets():
    token = jwt.encode({"sub": "1"}, "secret", "HS256")
    assert jwt.decode(token, b"secret", "HS256")["sub"] == "1"
    with pytest.raises(jwt.InvalidToken, match="Invalid signature"):
        jwt.decode(token, "other", "HS256")
    with pytest.raises(ValueError, match="Unsupported algorithm"):
        jwt.encode({}, "k", "none")
    with pytest.raises(ValueError, match="Unsupported algorithm"):
        jwt.decode(forge({"alg": "ES256"}, {"sub": 1}), "k", "ES256")


def test_tampering_and_algorithm_confusion_are_rejected(keys):
    private, public = keys
    token = jwt.encode({"sub": "1", "admin": False}, private)
    head, body, sig = token.split(".")
    evil = base64.urlsafe_b64encode(json.dumps({"sub": "1", "admin": True}).encode()).rstrip(b"=").decode()
    for bad in (f"{head}.{evil}.{sig}", f"{head}.{body}.{sig[:-4]}AAAA", token + "x", "a.b", "", "....", forge({"alg": "none"}, {"sub": 1}, b""), forge({"alg": "HS256"}, {"sub": 1}),
                forge({"alg": "RS256"}, [1, 2]), forge([], {"sub": 1}), "A.A.A", "not.base64!.at-all", f"{head}.{body}.!!!"):
        with pytest.raises(jwt.InvalidToken):
            jwt.decode(bad, public)
    hs = jwt.encode({"sub": "1"}, public, "HS256")                                                      # the classic attack: HMAC-sign with the public key
    with pytest.raises(jwt.InvalidToken, match="Unexpected algorithm"):
        jwt.decode(hs, public)


def test_time_claims(keys):
    private, public = keys
    with pytest.raises(jwt.InvalidToken, match="expired"):
        jwt.decode(jwt.encode({"exp": time.time() - 1}, private), public)
    assert jwt.decode(jwt.encode({"exp": time.time() - 1}, private), public, leeway=5)["exp"]
    with pytest.raises(jwt.InvalidToken, match="not valid yet"):
        jwt.decode(jwt.encode({"nbf": time.time() + 60}, private), public)
    assert jwt.decode(jwt.encode({"nbf": time.time() + 3}, private), public, leeway=5) is not None
