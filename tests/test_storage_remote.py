"""One conformance suite for every disk: local, S3 (moto), and later SFTP."""
import io
import secrets

import httpx
import pytest
from starlette.datastructures import UploadFile

from kitsune.storage import PathTraversalError
from kitsune.storage.remote import RemoteDisk
from kitsune.storage.s3 import S3Disk
from kitsune.support.aws import AwsClient, AwsError


async def make_bucket(aws, name):
    await AwsClient(aws, "s3").request("PUT", f"{aws['endpoint']}/{name}", double_encode=False)


@pytest.fixture(params=["local", "s3", "sftp"])
async def disk(request, app, tmp_path, aws, sftp_server):
    if request.param == "local":
        app.make("config").set("filesystems.disks.local.root", str(tmp_path / "disk"))
        app.forget_instance("filesystem")
        yield app.make("filesystem").disk("local")
        return
    if request.param == "sftp":
        import shutil
        from pathlib import Path

        for child in Path(sftp_server["root_dir"]).iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        app.make("config").set("filesystems.disks.cloud", {"driver": "sftp", **{k: v for k, v in sftp_server.items() if k != "root_dir"}})
        app.forget_instance("filesystem")
        yield app.make("filesystem").disk("cloud")
        return
    bucket = f"b{secrets.token_hex(6)}"
    await make_bucket(aws, bucket)
    app.make("config").set("filesystems.disks.cloud", {"driver": "s3", "bucket": bucket, **aws})
    app.forget_instance("filesystem")
    yield app.make("filesystem").disk("cloud")


async def test_reading_and_writing(disk):
    assert await disk.put("a/b.txt", "hello") == "a/b.txt"
    assert await disk.exists("a/b.txt") and await disk.missing("nope") and await disk.get("a/b.txt") == b"hello" and await disk.get_text("a/b.txt") == "hello"
    assert await disk.size("a/b.txt") == 5 and await disk.last_modified("a/b.txt") > 1e9
    await disk.append("a/b.txt", " world")
    await disk.prepend("a/b.txt", ">> ")
    await disk.append("new.txt", "x")
    await disk.prepend("new2.txt", "y")
    assert await disk.get_text("a/b.txt") == ">> hello world" and await disk.get("new.txt") == b"x" and await disk.get("new2.txt") == b"y"
    await disk.put("bin.dat", io.BytesIO(b"\x00\x01"))
    assert await disk.get("bin.dat") == b"\x00\x01"
    with pytest.raises(TypeError):
        await disk.put("x", 12345)
    with pytest.raises((FileNotFoundError, OSError)):
        await disk.get("never-written.txt")
    with pytest.raises(FileNotFoundError):
        await disk.size("never-written.txt")


async def test_copy_move_and_delete(disk):
    await disk.put("a/b.txt", "data")
    assert await disk.copy("a/b.txt", "c/copy.txt") and await disk.move("c/copy.txt", "d/moved.txt")
    assert await disk.exists("d/moved.txt") and await disk.missing("c/copy.txt") and await disk.get_text("a/b.txt") == "data"
    assert await disk.delete("d/moved.txt", ["a/b.txt"]) is True and await disk.delete("d/moved.txt") is False


async def test_listing_directories(disk):
    for path in ("top.txt", "docs/a.txt", "docs/b.txt", "docs/deep/c.txt", "other/d.txt"):
        await disk.put(path, path)
    assert await disk.files() == ["top.txt"] and await disk.files("docs") == ["docs/a.txt", "docs/b.txt"]
    assert await disk.all_files("docs") == ["docs/a.txt", "docs/b.txt", "docs/deep/c.txt"] and len(await disk.all_files()) == 5
    assert await disk.directories() == ["docs", "other"] and await disk.directories("docs") == ["docs/deep"]
    assert await disk.all_directories() == ["docs", "docs/deep", "other"]
    await disk.make_directory("empty/dir")
    assert "empty" in await disk.directories()
    assert await disk.delete_directory("docs") is True
    assert await disk.files("docs") == [] and await disk.exists("other/d.txt") and not await disk.exists("docs/a.txt")
    with pytest.raises(PathTraversalError):
        await disk.delete_directory("")


async def test_uploads_get_hashed_names_and_mime_types(disk):
    upload = UploadFile(io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"\0" * 32), filename="../../evil name.PNG")
    path = await disk.put_file("avatars", upload)
    assert path.startswith("avatars/") and path.endswith(".png") and ".." not in path and await disk.exists(path)
    assert (await disk.put_file("avatars", UploadFile(io.BytesIO(b"x"), filename="x.p!g"))).startswith("avatars/")
    assert await disk.put_file_as("avatars", UploadFile(io.BytesIO(b"x"), filename="x.txt"), "fixed.txt") == "avatars/fixed.txt"
    await disk.put("page.html", "<p>x</p>")
    await disk.put("noext", "x")
    assert await disk.mime_type("page.html") == "text/html" and await disk.mime_type("noext") in ("text/plain", "application/octet-stream")


async def test_paths_cannot_escape(disk):
    for bad in ("../x", "a/../../x", "a\x00b"):
        with pytest.raises(PathTraversalError):
            await disk.put(bad, "x")
        with pytest.raises(PathTraversalError):
            await disk.get(bad)


async def test_urls_and_responses(disk, app):
    await disk.put("pub/file.txt", "served")
    if isinstance(disk, RemoteDisk):
        if isinstance(disk, S3Disk):
            assert "pub/file.txt" in disk.url("pub/file.txt")
            async with httpx.AsyncClient() as client:
                assert (await client.get(disk.temporary_url("pub/file.txt", 300))).text == "served"
        else:
            with pytest.raises(RuntimeError, match="no public URL"):
                disk.url("pub/file.txt")
            app.make("config").set("filesystems.disks.cloud.serve", True)
            assert "/storage-serve/cloud/pub/file.txt" in disk.temporary_url("pub/file.txt", 300) and "signature" in disk.temporary_url("pub/file.txt", 300)
        response = await disk.response("pub/file.txt")
        assert response.body == b"served" and response.headers["content-type"].startswith("text/plain")
        download = await disk.download("pub/file.txt", 'we"ird.txt')
        assert download.headers["content-disposition"] == 'attachment; filename="weird.txt"'
    else:
        assert disk.response("pub/file.txt") is not None


async def test_s3_specifics(app, aws):
    bucket = f"b{secrets.token_hex(6)}"
    await make_bucket(aws, bucket)
    disk = S3Disk("cloud", {"bucket": bucket, "root": "tenant/1", "visibility": "public", "options": {"x-amz-meta-source": "kitsune"}, "url": "https://cdn.example.test/files", **aws}, app)
    await disk.put("a.txt", "x")
    assert await disk.get("a.txt") == b"x" and disk.url("a.txt") == "https://cdn.example.test/files/a.txt" and await disk.files() == ["a.txt"]
    raw = await AwsClient(aws, "s3").request("GET", f"{aws['endpoint']}/{bucket}/tenant/1/a.txt", double_encode=False)
    assert raw.content == b"x" and raw.headers["x-amz-meta-source"] == "kitsune"
    plain = S3Disk("cloud", {"bucket": bucket, **aws}, app)
    assert plain.url("k/a b.txt") == f"{aws['endpoint']}/{bucket}/k/a%20b.txt"
    for config, expected in (({"bucket": "b", "region": "eu-west-1", "key": "k", "secret": "s"}, "https://b.s3.eu-west-1.amazonaws.com/x"),
                             ({"bucket": "my.dotted", "region": "eu-west-1", "key": "k", "secret": "s"}, "https://s3.eu-west-1.amazonaws.com/my.dotted/x")):
        assert S3Disk("n", config, app).url("x") == expected
    with pytest.raises(ValueError, match="needs a 'bucket'"):
        S3Disk("n", {"key": "k", "secret": "s"}, app)
    missing_bucket = S3Disk("n", {"bucket": "no-such-bucket-xyz", **aws}, app)
    with pytest.raises(AwsError) as error:
        await missing_bucket.put("a", "x")
    assert error.value.status == 404 and error.value.code == "NoSuchBucket"
    with pytest.raises(AwsError):
        await missing_bucket.get("a")


async def test_pagination_of_large_listings(app, aws):
    bucket = f"b{secrets.token_hex(6)}"
    await make_bucket(aws, bucket)
    disk = S3Disk("cloud", {"bucket": bucket, **aws}, app)
    import asyncio

    for start in range(0, 1005, 50):
        await asyncio.gather(*(disk.put(f"p/{i:04d}.txt", "x") for i in range(start, min(start + 50, 1005))))
    assert len(await disk.files("p")) == 1005                                                      # S3 returns 1000 keys per page


# ---- SFTP specifics --------------------------------------------------------------------------------------------------------------------------------
def sftp_config(server, **overrides):
    base = {k: v for k, v in server.items() if k not in ("root_dir", "client_key_pem", "host_public_key")}
    return {**base, **overrides}


async def test_sftp_requires_host_verification_and_a_host(app, sftp_server):
    from kitsune.storage.sftp import SftpDisk

    with pytest.raises(ValueError, match="needs a 'host'"):
        SftpDisk("n", {"known_hosts": "x"}, app)
    with pytest.raises(ValueError, match="must verify the server"):
        SftpDisk("n", {"host": "h", "username": "u"}, app)
    SftpDisk("n", {"host": "h", "insecure_skip_host_check": True}, app)


async def test_sftp_host_key_verification_modes(app, sftp_server, tmp_path):
    from kitsune.storage.sftp import HostKeyError, SftpDisk

    wrong = SftpDisk("n", sftp_config(sftp_server, host_fingerprint="SHA256:" + "A" * 43), app)
    with pytest.raises(HostKeyError):
        await wrong.exists("x")
    known = tmp_path / "known_hosts"
    known.write_text(f"[127.0.0.1]:{sftp_server['port']} {sftp_server['host_public_key']}")
    by_file = SftpDisk("n", sftp_config(sftp_server, host_fingerprint=None, known_hosts=str(known)), app)
    await by_file.put("via-known-hosts.txt", "ok")
    assert await by_file.get_text("via-known-hosts.txt") == "ok"
    other = tmp_path / "other_known_hosts"
    other.write_text("[127.0.0.1]:1 " + sftp_server["host_public_key"])
    with pytest.raises(HostKeyError):
        await SftpDisk("n", sftp_config(sftp_server, host_fingerprint=None, known_hosts=str(other)), app).exists("x")
    skipped = SftpDisk("n", sftp_config(sftp_server, host_fingerprint=None, insecure_skip_host_check=True), app)
    assert await skipped.exists("via-known-hosts.txt")


async def test_sftp_key_authentication_roots_and_visibility(app, sftp_server, tmp_path):
    from pathlib import Path

    from kitsune.storage.sftp import SftpDisk

    key_file = tmp_path / "id_ed25519"
    key_file.write_text(sftp_server["client_key_pem"])
    by_file = SftpDisk("n", sftp_config(sftp_server, password=None, private_key=str(key_file), root="/tenant"), app)
    by_text = SftpDisk("n", sftp_config(sftp_server, password=None, private_key=sftp_server["client_key_pem"], root="/tenant", visibility="public"), app)
    await by_file.put("a/b.txt", "private")
    await by_text.put("pub.txt", "public")
    assert (Path(sftp_server["root_dir"]) / "tenant" / "a" / "b.txt").read_text() == "private"
    assert (Path(sftp_server["root_dir"]) / "tenant" / "a" / "b.txt").stat().st_mode & 0o777 == 0o600
    assert (Path(sftp_server["root_dir"]) / "tenant" / "pub.txt").stat().st_mode & 0o777 == 0o644
    assert await by_file.files() == ["pub.txt"]
    assert await by_file.all_files() == ["a/b.txt", "pub.txt"] and await by_file.directories() == ["a"]
    assert await by_file.exists("a") is True and await by_file.exists("zzz") is False         # like a local disk, a directory "exists"


async def test_sftp_disks_are_served_through_the_signed_route(app, client, sftp_server):
    app.make("config").set("filesystems.disks.remote", {"driver": "sftp", "serve": True, **sftp_config(sftp_server)})
    app.forget_instance("filesystem")
    from kitsune.storage import StorageServiceProvider

    app.register(StorageServiceProvider).boot()
    disk = app.make("filesystem").disk("remote")
    await disk.put("served.txt", "through the framework")
    url = disk.temporary_url("served.txt", 120).replace("http://localhost:8000", "")
    response = await client.get(url)
    response.assert_ok().assert_see("through the framework")
    (await client.get("/storage-serve/remote/served.txt")).assert_forbidden()
    (await client.get(disk.temporary_url("missing.txt", 120).replace("http://localhost:8000", ""))).assert_not_found()


async def test_listing_markers_and_missing_directories(disk):
    await disk.make_directory("marked/inner")
    await disk.put("marked/inner/f.txt", "x")
    assert await disk.all_directories() == ["marked", "marked/inner"]
    assert await disk.delete_directory("never-existed") is True


async def test_s3_surfaces_unexpected_errors(app, aws, monkeypatch):
    disk = S3Disk("n", {"bucket": "b", **aws}, app)

    async def broken(*args, **kwargs):
        raise AwsError(500, "InternalError", "boom")

    monkeypatch.setattr(disk.aws, "request", broken)
    with pytest.raises(AwsError):
        await disk.exists("x")


async def test_sftp_files_are_not_directories(app, sftp_server):
    from kitsune.storage.sftp import SftpDisk

    disk = SftpDisk("n", sftp_config(sftp_server), app)
    await disk.put("plain.txt", "x")
    assert await disk._stat(disk.path("plain.txt") + "/") is None and await disk._stat(disk.path("plain.txt")) is not None


async def test_a_directory_marker_is_not_listed_as_its_own_child(disk):
    await disk.make_directory("solo")
    assert await disk.files("solo") == [] and await disk.directories("solo") == [] and await disk.all_directories("solo") == []
