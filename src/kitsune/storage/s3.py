"""Amazon S3 (and S3-compatible: MinIO, Cloudflare R2, Backblaze, DigitalOcean Spaces, LocalStack) disks."""

from __future__ import annotations

import datetime as _dt
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

from kitsune.cache.repository import seconds
from kitsune.storage.remote import RemoteDisk
from kitsune.support.aws import AwsClient, AwsError, presign

_NS = re.compile(r"\{[^}]*\}")


class S3Disk(RemoteDisk):
    def __init__(self, name: str, config: dict[str, Any], app: Any = None) -> None:
        super().__init__(name, app, config.get("root", ""), config.get("url"), config.get("visibility", "private"))
        if not config.get("bucket"):
            raise ValueError(f"The [{name}] S3 disk needs a 'bucket'.")
        self.bucket = config["bucket"]
        self.aws = AwsClient(config, "s3")
        self.path_style = bool(config.get("use_path_style_endpoint", False)) or self.aws.endpoint is not None or "." in self.bucket
        self.throw = bool(config.get("throw", False))
        self.options = dict(config.get("options", {}))

    # -- addressing ----------------------------------------------------------------------------------------------------------------
    def _object_url(self, key: str = "") -> str:
        encoded = quote(key, safe="/-_.~")
        if self.aws.endpoint:
            return f"{self.aws.endpoint}/{self.bucket}/{encoded}"
        if self.path_style:
            return f"https://s3.{self.aws.region}.amazonaws.com/{self.bucket}/{encoded}"
        return f"https://{self.bucket}.s3.{self.aws.region}.amazonaws.com/{encoded}"

    def _url(self, key: str) -> str:
        return self._object_url(key)

    def _temporary_url(self, key: str, expiration: Any) -> str:
        return presign("GET", self._object_url(key), max(1, seconds(expiration) or 1), self.aws.credentials, self.aws.region, "s3")

    # -- primitives ----------------------------------------------------------------------------------------------------------------
    async def _read(self, key: str) -> bytes:
        try:
            return (await self.aws.request("GET", self._object_url(key), double_encode=False)).content
        except AwsError as exc:
            if exc.code == "NoSuchKey":
                raise FileNotFoundError(f"Unable to find a file at path [{self._rel(key)}].") from exc
            raise

    async def _write(self, key: str, data: bytes, content_type: str | None) -> None:
        headers = {"Content-Type": content_type or "application/octet-stream"}
        if self.visibility == "public":
            headers["x-amz-acl"] = "public-read"
        headers.update({k: str(v) for k, v in self.options.items()})
        await self.aws.request("PUT", self._object_url(key), headers=headers, body=data, double_encode=False)

    async def _stat(self, key: str) -> dict[str, Any] | None:
        try:
            response = await self.aws.request("HEAD", self._object_url(key), double_encode=False)
        except AwsError as exc:
            if exc.status == 404:
                return None
            raise
        modified = response.headers.get("last-modified")
        return {"size": int(response.headers.get("content-length", 0)), "mime": response.headers.get("content-type"),
                "mtime": parsedate_to_datetime(modified).timestamp() if modified else _dt.datetime.now().timestamp()}

    async def _remove(self, key: str) -> None:
        await self.aws.request("DELETE", self._object_url(key), double_encode=False)

    async def _copy_object(self, source: str, target: str) -> None:
        await self.aws.request("PUT", self._object_url(target), headers={"x-amz-copy-source": quote(f"/{self.bucket}/{source}", safe="/-_.~")}, double_encode=False)

    async def _list(self, prefix: str, recursive: bool) -> tuple[list[str], list[str]]:
        files: list[str] = []
        directories: set[str] = set()
        token: str | None = None
        base = prefix.rstrip("/") + "/" if prefix else ""
        while True:
            params: dict[str, Any] = {"list-type": "2", "prefix": base}
            if not recursive:
                params["delimiter"] = "/"
            if token:
                params["continuation-token"] = token
            root = ET.fromstring((await self.aws.request("GET", self._object_url(""), params=params, double_encode=False)).content)
            for element in root:
                tag = _NS.sub("", element.tag)
                if tag == "Contents":
                    key = next(c.text for c in element if _NS.sub("", c.tag) == "Key") or ""
                    if key.endswith("/"):
                        if key != base:
                            directories.add(key.rstrip("/"))
                    else:
                        files.append(key)
                        parent = key.rsplit("/", 1)[0] if "/" in key else ""
                        while recursive and parent and parent != base.rstrip("/") and len(parent) > len(base):
                            directories.add(parent)
                            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
                elif tag == "CommonPrefixes":
                    directories.add(next(c.text for c in element if _NS.sub("", c.tag) == "Prefix").rstrip("/"))
            truncated = next((e.text for e in root if _NS.sub("", e.tag) == "IsTruncated"), "false") == "true"
            token = next((e.text for e in root if _NS.sub("", e.tag) == "NextContinuationToken"), None)
            if not (truncated and token):
                return files, sorted(directories)
