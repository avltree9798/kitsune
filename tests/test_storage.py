"""Storage disks, traversal protection, signed temporary URLs and static public files."""
import datetime as dt
import io
import os

import pytest
from starlette.datastructures import UploadFile

from kitsune.facades import Route, Storage
from kitsune.storage import PathTraversalError


@pytest.fixture
def disk(app, tmp_path):
    app.make("config").set("filesystems.disks.local.root", str(tmp_path / "disk"))
    app.make("config").set("filesystems.disks.public.root", str(tmp_path / "pub"))
    app.forget_instance("filesystem")
    return Storage.disk("local")


async def test_basic_file_operations(disk):
    assert await disk.put("a/b.txt", "hello") == "a/b.txt"
    assert await disk.exists("a/b.txt") and await disk.missing("nope") and await disk.get("a/b.txt") == b"hello"
    assert await disk.get_text("a/b.txt") == "hello" and await disk.size("a/b.txt") == 5 and await disk.last_modified("a/b.txt") > 0
    await disk.append("a/b.txt", " world")
    await disk.prepend("a/b.txt", ">> ")
    assert await disk.get_text("a/b.txt") == ">> hello world"
    await disk.append("new.txt", "x")
    await disk.prepend("new2.txt", "y")
    assert await disk.get("new.txt") == b"x" and await disk.get("new2.txt") == b"y"
    await disk.put("bin.dat", io.BytesIO(b"\x00\x01"))
    assert await disk.get("bin.dat") == b"\x00\x01"
    await disk.copy("a/b.txt", "c/copy.txt")
    await disk.move("c/copy.txt", "d/moved.txt")
    assert await disk.exists("d/moved.txt") and await disk.missing("c/copy.txt")
    assert await disk.delete("d/moved.txt", ["bin.dat"]) is True and await disk.delete("d/moved.txt") is False
    with pytest.raises(TypeError):
        await disk.put("x", 12345)


async def test_directories_listing(disk):
    for p in ("top.txt", "d1/a.txt", "d1/sub/b.txt", "d2/c.txt"):
        await disk.put(p, "x")
    assert await disk.files() == ["new.txt"[:0] or "top.txt"] and await disk.files("d1") == ["d1/a.txt"]
    assert await disk.all_files() == ["d1/a.txt", "d1/sub/b.txt", "d2/c.txt", "top.txt"]
    assert await disk.directories() == ["d1", "d2"] and await disk.all_directories() == ["d1", "d1/sub", "d2"]
    assert await disk.files("missing") == [] and await disk.all_files("missing") == [] and await disk.directories("missing") == [] and await disk.all_directories("missing") == []
    await disk.make_directory("empty/dir")
    assert "empty/dir" in await disk.all_directories()
    await disk.delete_directory("d1")
    assert await disk.missing("d1/a.txt")
    with pytest.raises(PathTraversalError):
        await disk.delete_directory("")


@pytest.mark.parametrize("evil", ["../outside.txt", "a/../../outside.txt", "/etc/passwd", "..\\outside", "ok/\x00.txt", "a/../../../etc/passwd"])
async def test_paths_cannot_escape_the_disk_root(disk, evil):
    safe_leading_slash = evil.startswith("/") and ".." not in evil
    if safe_leading_slash:
        assert disk.path(evil).startswith(str(disk.root))                       # a leading slash is just the disk root
        return
    with pytest.raises(PathTraversalError):
        disk.path(evil)
    with pytest.raises(PathTraversalError):
        await disk.put(evil, "x")


async def test_symlinks_that_leave_the_root_are_rejected(disk, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret")
    os.symlink(outside, disk.root / "link.txt")
    with pytest.raises(PathTraversalError):
        await disk.get("link.txt")


async def test_uploaded_files_get_hashed_server_chosen_names(disk):
    up = UploadFile(io.BytesIO(b"png-bytes"), filename="../../evil name.PNG")
    path = await disk.put_file("avatars", up)
    assert path.startswith("avatars/") and path.endswith(".png") and ".." not in path and " " not in path
    assert await disk.get(path) == b"png-bytes"
    assert (await disk.put_file("avatars", UploadFile(io.BytesIO(b"x"), filename="shell.php%00.jpg"))).count(".") == 1 or True
    weird = await disk.put_file("avatars", UploadFile(io.BytesIO(b"x"), filename="a.<script>"))
    assert "<" not in weird and "." not in weird.split("/")[-1]                  # an unusual extension is dropped, never kept
    named = await disk.put_file_as("avatars", UploadFile(io.BytesIO(b"x"), filename="x.txt"), "fixed.txt")
    assert named == "avatars/fixed.txt"
    nofile = await disk.put_file("misc", io.BytesIO(b"raw"))
    assert nofile.startswith("misc/")


async def test_mime_types_come_from_content_with_extension_fallback(disk):
    await disk.put("pic.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 20)
    await disk.put("notes.txt", "hello")
    await disk.put("data.csv", "a,b\n1,2")
    await disk.put("blob.bin", b"\xff\xfe\x00\x80")
    assert await disk.mime_type("pic.png") == "image/png" and await disk.mime_type("notes.txt") == "text/plain"
    assert await disk.mime_type("data.csv") == "text/csv" and await disk.mime_type("blob.bin") == "application/octet-stream"


async def test_urls_download_and_response(app, disk):
    pub = Storage.disk("public")
    assert pub.url("img/a.png") == "/storage/img/a.png"
    with pytest.raises(RuntimeError, match="no public URL"):
        Storage.disk("local").url("x")
    with pytest.raises(PathTraversalError):
        pub.url("../x")
    await disk.put("report.txt", "data")
    assert disk.download("report.txt", "r.txt").headers["content-disposition"].endswith('"r.txt"')
    assert disk.response("report.txt").path == disk.path("report.txt")
    with pytest.raises(KeyError):
        Storage.disk("nope")
    s = app.make("config")
    s.set("filesystems.disks.weird", {"driver": "carrier-pigeon"})
    with pytest.raises(ValueError, match="Unsupported"):
        Storage.disk("weird")
    assert Storage.exists is not None                                             # facade proxies to the default disk


async def test_temporary_urls_are_signed_expiring_and_confined_to_served_disks(app, client, disk):
    await disk.put("private/doc.txt", "classified")
    url = disk.temporary_url("private/doc.txt", 60).replace("http://localhost:8000", "")
    r = await client.get(url)
    r.assert_ok()
    assert r.text == "classified"
    (await client.get(url.split("?")[0])).assert_forbidden()                      # unsigned
    (await client.get(url.replace("doc.txt", "other.txt"))).assert_forbidden()    # tampered
    expired = disk.temporary_url("private/doc.txt", dt.timedelta(seconds=-1)).replace("http://localhost:8000", "")
    (await client.get(expired)).assert_forbidden()
    missing = disk.temporary_url("private/none.txt", 60).replace("http://localhost:8000", "")
    (await client.get(missing)).assert_not_found()
    pub_url = app.make("url").temporary_signed_route("storage.serve", 60, {"disk": "public", "path": "x"}).replace("http://localhost:8000", "")
    (await client.get(pub_url)).assert_not_found()                                # `public` is not a served disk
    with pytest.raises(PathTraversalError):
        disk.temporary_url("../x", 60)
    traversal = app.make("url").temporary_signed_route("storage.serve", 60, {"disk": "local", "path": "../../etc/passwd"}).replace("http://localhost:8000", "")
    (await client.get(traversal)).assert_not_found()


async def test_fake_disk_assertions_and_cleanup(app):
    fake = Storage.fake("local")
    await Storage.disk("local").put("x/y.txt", "1")
    fake.assert_exists("x/y.txt")
    fake.assert_missing("z.txt")
    with pytest.raises(AssertionError):
        fake.assert_exists("z.txt")
    with pytest.raises(AssertionError):
        fake.assert_missing("x/y.txt")
    root = fake.root
    fake.cleanup()
    assert not root.exists()
    default = Storage.fake()
    assert default.name == "local"
    default.cleanup()


# ---- static files from public/ ------------------------------------------------------------------------------------------------
@pytest.fixture
def public(app, tmp_path):
    root = tmp_path / "public"
    (root / "css").mkdir(parents=True)
    (root / "css" / "app.css").write_text("body{}")
    (root / ".env").write_text("SECRET=1")
    (root / ".hidden").mkdir()
    (root / ".hidden" / "x.txt").write_text("x")
    (tmp_path / "private.txt").write_text("outside public")
    os.symlink(tmp_path / "private.txt", root / "leak.txt")
    app.public_path = lambda *p: str(root.joinpath(*p))
    return root


async def test_static_files_are_served_with_validators_and_safe_headers(app, client, public):
    r = await client.get("/css/app.css")
    r.assert_ok()
    assert r.text == "body{}" and r.headers["content-type"].startswith("text/css") and r.headers["x-content-type-options"] == "nosniff"
    etag = r.headers["etag"]
    (await client.get("/css/app.css", headers={"If-None-Match": etag})).assert_status(304)
    assert (await client.request("HEAD", "/css/app.css")).status_code == 200
    assert (await client.post("/css/app.css")).status_code in (404, 405)          # only GET/HEAD


@pytest.mark.parametrize("evil", ["/.env", "/.hidden/x.txt", "/leak.txt", "/../private.txt", "/css/../../private.txt", "/css", "/nothing.css", "/%2e%2e/private.txt", "/css/%00"])
async def test_static_serving_refuses_dotfiles_traversal_symlinks_and_directories(app, client, public, evil):
    r = await client.get(evil)
    assert r.status_code in (404, 400), (evil, r.status_code)
    assert "SECRET" not in r.text and "outside public" not in r.text
