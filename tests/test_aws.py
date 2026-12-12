"""SigV4 against AWS's published test vector, plus presigned URL structure."""
import datetime as dt

import httpx

from kitsune.support.aws import AwsClient, AwsError, Credentials, canonical_query, presign, sign, signing_key

CREDENTIALS = Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
WHEN = dt.datetime(2015, 8, 30, 12, 36, 0, tzinfo=dt.timezone.utc)


def test_the_documented_signing_key_and_get_request_vector():
    assert signing_key(CREDENTIALS.secret, "20150830", "us-east-1", "iam").hex() == "c4afb1cc5771d871763a393e44b703571b55cc28424d1a5e86da6ed3c154a4b9"
    headers = sign("GET", "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08", {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "Host": "iam.amazonaws.com"},
                   "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", CREDENTIALS, "us-east-1", "iam", WHEN, double_encode=True)
    assert headers["Authorization"] == ("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, SignedHeaders=content-type;host;x-amz-date, "
                                        "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")
    assert headers["x-amz-date"] == "20150830T123600Z"


def test_session_tokens_are_signed_and_forwarded():
    headers = sign("GET", "https://example.amazonaws.com/", {}, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", Credentials("K", "S", "TOKEN"), "us-east-1", "s3", WHEN)
    assert headers["x-amz-security-token"] == "TOKEN" and "x-amz-security-token" in headers["Authorization"]


def test_presigned_urls_carry_every_required_parameter():
    url = presign("GET", "https://bucket.s3.amazonaws.com/a%20b/c.txt?versionId=1", 600, Credentials("K", "S", "TOK"), "eu-west-2", "s3", WHEN)
    for needle in ("X-Amz-Algorithm=AWS4-HMAC-SHA256", "X-Amz-Credential=K%2F20150830%2Feu-west-2%2Fs3%2Faws4_request", "X-Amz-Date=20150830T123600Z", "X-Amz-Expires=600",
                   "X-Amz-SignedHeaders=host", "X-Amz-Security-Token=TOK", "versionId=1", "X-Amz-Signature="):
        assert needle in url
    assert url.startswith("https://bucket.s3.amazonaws.com/a%20b/c.txt?")


def test_canonical_query_sorts_and_encodes():
    assert canonical_query({"b": "2 3", "a": "1/"}) == "a=1%2F&b=2%203" and canonical_query([("z", "~"), ("y", "*")]) == "y=%2A&z=~"


def test_credentials_and_client_configuration(monkeypatch):
    import pytest

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    with pytest.raises(ValueError, match="credentials are missing"):
        Credentials.from_config({})
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "EK")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ES")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "ET")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")
    client = AwsClient({"endpoint": "http://localhost:4566/"}, "sqs")
    assert (client.credentials.key, client.credentials.token, client.region, client.endpoint) == ("EK", "ET", "ap-southeast-2", "http://localhost:4566")
    assert client.host_url("x.amazonaws.com") == "http://localhost:4566" and AwsClient({"key": "k", "secret": "s", "region": "eu-west-1"}, "s3").host_url("h") == "https://h"


def test_error_parsing_for_xml_and_json_apis():
    xml = AwsClient.error_from(httpx.Response(404, text="<Error><Code>NoSuchKey</Code><Message>gone</Message></Error>"))
    assert (xml.status, xml.code, xml.message) == (404, "NoSuchKey", "gone") and str(xml) == "NoSuchKey: gone" and isinstance(xml, AwsError)
    js = AwsClient.error_from(httpx.Response(400, text='{"__type":"com.amazon.coral#ValidationException","message":"bad"}'))
    assert (js.code, js.message) == ("ValidationException", "bad")
    assert AwsClient.error_from(httpx.Response(500, text="boom")).code == ""
