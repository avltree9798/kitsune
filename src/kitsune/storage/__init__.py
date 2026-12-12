from __future__ import annotations

import inspect


from kitsune.foundation.provider import ServiceProvider
from kitsune.http.exceptions import NotFoundHttpException
from kitsune.storage.disk import FakeDisk, FilesystemManager, LocalDisk, PathTraversalError


class StorageServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("filesystem", lambda c: FilesystemManager(c))
        self.app.alias("filesystem", FilesystemManager)

    def boot(self) -> None:
        """Disks with ``serve: True`` get a signed route, which is what makes ``temporary_url()`` work."""
        disks = self.app.make("config").get("filesystems.disks", {})
        if not any(d.get("serve") for d in disks.values()):
            return
        router = self.app.make("router")
        manager = self.app.make("filesystem")

        async def serve(disk: str, path: str):
            if not disks.get(disk, {}).get("serve"):
                raise NotFoundHttpException()
            target = manager.disk(disk)
            try:
                if await target.missing(path):
                    raise NotFoundHttpException()
            except PathTraversalError:
                raise NotFoundHttpException()
            response = target.response(path)
            return await response if inspect.isawaitable(response) else response

        route = router.get("/storage-serve/{disk}/{path}", serve).middleware("signed").name("storage.serve")
        route.where("path", ".*")


__all__ = ["FakeDisk", "FilesystemManager", "LocalDisk", "PathTraversalError", "StorageServiceProvider"]
