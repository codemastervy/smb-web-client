"""Login, sign-out, and what is reachable without either."""
import pytest
from fastapi.testclient import TestClient

from app import auth
from app.services import servers, smb, store
from app.services.failures import Failure


@pytest.fixture()
def client(tmp_path, monkeypatch):
    for item in (store.servers_store, store.prefs_store, store.settings_store):
        monkeypatch.setattr(item, "path", tmp_path / item.path.name)
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "ADMIN_PASSWORD", "correct horse")
    monkeypatch.setattr("app.main.AUTH_ENABLED", True)
    monkeypatch.setattr("app.main.ADMIN_PASSWORD", "correct horse")
    auth._failures.clear()
    from app.main import app
    yield TestClient(app)
    auth._failures.clear()


def login(client, password="correct horse"):
    return client.post("/api/auth/login", json={"password": password})


@pytest.mark.parametrize("path", [
    "/api/servers", "/api/transfers", "/api/preferences", "/api/docs",
    "/api/openapi.json", "/api/files/list?serverId=x",
    "/api/files/properties?serverId=x&path=/", "/api/servers/x/usage"])
def test_everything_needs_a_login(client, path):
    assert client.get(path).status_code == 401


def test_posts_need_a_login(client):
    form = {"serverId": "x", "paths": ["/a"]}
    assert client.post("/api/files/zip", data=form).status_code == 401
    assert client.post("/api/transfers/abc/cancel").status_code == 401


def test_login_opens_the_api(client):
    assert login(client).status_code == 200
    assert client.get("/api/servers").json() == {"servers": []}
    assert client.get("/api/openapi.json").status_code == 200


def test_signing_out_kills_a_copied_cookie(client):
    login(client)
    stolen = client.cookies[auth.COOKIE_NAME]
    assert auth.session_valid(stolen)
    client.post("/api/auth/logout")
    assert not auth.session_valid(stolen)


def test_signing_out_leaves_other_browsers_alone(client):
    login(client)
    phone = client.cookies[auth.COOKIE_NAME]
    client.cookies.clear()
    login(client)
    client.post("/api/auth/logout")
    assert auth.session_valid(phone)


def test_changing_the_password_signs_everyone_out(client, monkeypatch):
    login(client)
    cookie = client.cookies[auth.COOKIE_NAME]
    monkeypatch.setattr(auth, "ADMIN_PASSWORD", "a new one")
    assert not auth.session_valid(cookie)


def test_guessing_is_throttled(client):
    for _ in range(auth._MAX_FAILURES):
        assert login(client, "nope").status_code == 401
    assert login(client).status_code == 429


def test_old_failures_are_forgotten(client, monkeypatch):
    for n in range(50):
        auth.record_failure(f"10.0.0.{n}")
    now = auth.time.monotonic()
    monkeypatch.setattr(auth.time, "monotonic", lambda: now + auth._WINDOW + 1)
    assert not auth.throttled("10.0.0.1")
    assert auth._failures == {}


# ---------------------------------------------------------------- profiles

@pytest.fixture()
def saved(client, monkeypatch):
    monkeypatch.setattr(servers.crypto, "encrypt", lambda t: "enc:" + t)
    monkeypatch.setattr(servers.crypto, "decrypt", lambda t: t and t[4:])
    login(client)
    return client.post("/api/servers", json={
        "host": "nas.local", "username": "me", "password": "pw"}).json()["id"]


@pytest.mark.parametrize("change", [{"host": "evil.lan"}, {"port": 4455}])
def test_a_saved_password_does_not_follow_a_new_address(client, saved, change):
    reply = client.patch(f"/api/servers/{saved}", json=change)
    assert reply.status_code == 400
    assert "enter the password again" in reply.json()["detail"]
    assert servers.raw(saved)["host"] == "nas.local"


def test_other_edits_keep_the_saved_password(client, saved):
    reply = client.patch(f"/api/servers/{saved}", json={
        "name": "NAS", "host": "NAS.local", "port": 445, "password": ""})
    assert reply.status_code == 200 and reply.json()["hasSavedPassword"]
    moved = client.patch(f"/api/servers/{saved}",
                         json={"host": "new.local", "password": "again"})
    assert moved.status_code == 200
    assert servers.credentials(saved)[1] == "again"


# ------------------------------------------------------------------- links

class Entry:
    def __init__(self, name, attributes):
        self.name = name
        self.smb_info = type("Info", (), {"file_attributes": attributes})


def test_deleting_a_folder_never_follows_a_junction(monkeypatch):
    """A junction inside a folder points at things nobody chose to delete."""
    scanned, removed = [], []
    tree = {r"\\h\s\old": [Entry("a.txt", 0x20), Entry("photos", 0x410)]}

    def scandir(path, **_):
        scanned.append(path)
        return tree[path]

    monkeypatch.setattr(smb.smbclient, "scandir", scandir)
    monkeypatch.setattr(smb.smbclient, "remove", lambda p, **_: removed.append(p))
    monkeypatch.setattr(smb.smbclient, "rmdir", lambda p, **_: removed.append(p))
    session = smb.Session("x", "h", 445, "s", "u", 0)
    smb._remove(session, "/old", 0x10)
    assert scanned == [r"\\h\s\old"]
    assert removed == [r"\\h\s\old\a.txt", r"\\h\s\old\photos", r"\\h\s\old"]


def test_the_password_is_not_in_the_session_repr():
    session = smb.Session("x", "h", 445, "s", "u", 0, password="hunter2")
    assert "hunter2" not in repr(session)


@pytest.mark.parametrize("name,is_dir,expected", [
    ("report.pdf", False, "report 2.pdf"), (".env", False, ".env 2"),
    ("README", False, "README 2"), ("v1.2", True, "v1.2 2")])
def test_numbered(name, is_dir, expected):
    assert smb.numbered(name, 2, is_dir) == expected


@pytest.mark.parametrize("header,expected", [
    (None, None), ("bytes=0-", (0, 99)), ("bytes=10-19", (10, 19)),
    ("bytes=90-500", (90, 99)), ("bytes=-5", (95, 99)), ("bytes=-500", (0, 99)),
    ("bytes=0-1,5-6", None), ("items=0-1", None), ("bytes=9-2", None)])
def test_parse_range(header, expected):
    from app.routes.files import parse_range
    assert parse_range(header, 100) == expected


def test_a_cancelled_transfer_stops_at_the_next_chunk():
    from app.services import transfers
    tid = transfers.start("a", "copy", "nas")
    transfers.progress(tid, 1)
    assert transfers.cancel(tid)
    with pytest.raises(Failure) as exc:
        transfers.progress(tid, 2)
    transfers.fail(tid, exc.value)
    assert transfers.listing()[0]["state"] == "cancelled"
    assert not transfers.cancel(tid)
