"""The whole API against a real Samba server.

    sudo scripts/test-samba.sh start
    cd backend && SMB_TEST_PORT=4455 python -m pytest tests

Skipped when SMB_TEST_PORT is not set. The port is deliberately not 445: a
profile on another port has to work for every operation, not only the login.
"""
import io
import os
import time
import uuid
import zipfile

import pytest
from fastapi.testclient import TestClient

PORT = int(os.environ.get("SMB_TEST_PORT", "0"))
pytestmark = pytest.mark.skipif(not PORT, reason="SMB_TEST_PORT not set")


def profile(user=1, share="share", **extra):
    return {"host": "127.0.0.1", "port": PORT, "shareName": share,
            "username": f"smbtest{user}", "password": f"test-pass-{user}",
            "name": f"nas{user}-{share}", **extra}


@pytest.fixture()
def api(tmp_path, monkeypatch):
    from app import auth, crypto
    from app.main import app
    from app.services import smb, store
    for item in (store.servers_store, store.prefs_store, store.settings_store):
        monkeypatch.setattr(item, "path", tmp_path / item.path.name)
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr("app.main.AUTH_ENABLED", False)
    monkeypatch.setattr(crypto, "encrypt", lambda text: "enc:" + text)
    monkeypatch.setattr(crypto, "decrypt",
                        lambda text: text[4:] if text else None)
    yield TestClient(app)
    for sid in list(smb._sessions):
        smb.disconnect(sid)


@pytest.fixture()
def nas(api):
    return api.post("/api/servers", json=profile()).json()["id"]


@pytest.fixture()
def box(api, nas):
    """An empty folder of its own for each test."""
    name = "t-" + uuid.uuid4().hex[:8]
    made = api.post("/api/files/mkdir",
                    json={"serverId": nas, "parent": "/", "name": name})
    assert made.status_code == 200, made.text
    yield "/" + name
    api.post("/api/files/delete", json={"serverId": nas, "paths": ["/" + name]})


def put(api, sid, folder, name, data=b"hello", relative=""):
    reply = api.post("/api/files/upload",
                     data={"serverId": sid, "path": folder, "relative": relative},
                     files={"file": (name, io.BytesIO(data))})
    assert reply.status_code == 200, reply.text
    return reply.json()


def names(api, sid, folder, **query):
    reply = api.get("/api/files/list",
                    params={"serverId": sid, "path": folder, **query})
    assert reply.status_code == 200, reply.text
    return sorted(e["name"] for e in reply.json()["entries"])


def get(api, sid, path, headers=None, **query):
    return api.get("/api/files/download", headers=headers,
                   params={"serverId": sid, "path": path, **query})


def test_upload_list_download_on_a_custom_port(api, nas, box):
    put(api, nas, box, "report.pdf", b"one")
    again = put(api, nas, box, "report.pdf", b"two")
    assert again["name"] == "report 2.pdf"
    assert names(api, nas, box, showHidden=True) == ["report 2.pdf", "report.pdf"]
    assert get(api, nas, f"{box}/report.pdf").content == b"one"


def test_listing_reports_real_dates(api, nas, box):
    put(api, nas, box, "now.txt")
    entry = api.get("/api/files/list", params={"serverId": nas, "path": box}
                    ).json()["entries"][0]
    assert abs(entry["modified"] - time.time()) < 120
    assert entry["size"] == 5 and not entry["isDir"] and not entry["isLink"]


def test_ranges(api, nas, box):
    put(api, nas, box, "a.mp4", bytes(range(256)) * 10)
    part = get(api, nas, f"{box}/a.mp4", {"Range": "bytes=256-259"}, inline=True)
    assert part.status_code == 206
    assert part.content == bytes([0, 1, 2, 3])
    assert part.headers["content-range"] == "bytes 256-259/2560"
    tail = get(api, nas, f"{box}/a.mp4", {"Range": "bytes=-2"})
    assert tail.content == bytes([254, 255])
    assert get(api, nas, f"{box}/a.mp4",
               {"Range": "bytes=9999-"}).status_code == 416
    stale = get(api, nas, f"{box}/a.mp4",
                {"Range": "bytes=0-1", "If-Range": '"old"'})
    assert stale.status_code == 200 and len(stale.content) == 2560


def test_an_empty_file_downloads(api, nas, box):
    put(api, nas, box, "empty.txt", b"")
    reply = get(api, nas, f"{box}/empty.txt")
    assert reply.status_code == 200 and reply.content == b""


def test_a_file_can_be_read_twice_at_once(api, nas, box):
    from app.services import smb
    put(api, nas, box, "film.mp4", b"x" * 100)
    first = smb.read_file(nas, f"{box}/film.mp4", chunk_size=10)
    next(first)
    assert get(api, nas, f"{box}/film.mp4").content == b"x" * 100
    first.close()


def test_folder_upload_and_zip(api, nas, box):
    put(api, nas, box, "a.txt", b"A", relative="trip/day 1")
    put(api, nas, box, "b.txt", b"B", relative="trip")
    reply = api.post("/api/files/zip",
                     data={"serverId": nas, "paths": [f"{box}/trip"]})
    assert reply.status_code == 200
    assert "trip.zip" in reply.headers["content-disposition"]
    archive = zipfile.ZipFile(io.BytesIO(reply.content))
    assert archive.testzip() is None
    assert archive.read("trip/day 1/a.txt") == b"A"
    assert archive.read("trip/b.txt") == b"B"


def test_folder_upload_cannot_climb_out(api, nas, box):
    reply = api.post("/api/files/upload",
                     data={"serverId": nas, "path": box, "relative": "../x"},
                     files={"file": ("a.txt", b"")})
    assert reply.status_code == 400


def test_copying_a_folder_into_itself_is_refused(api, nas, box):
    put(api, nas, box, "a.txt", relative="loop")
    for verb in ("copy", "move"):
        reply = api.post(f"/api/files/{verb}", json={
            "serverId": nas, "sources": [f"{box}/loop"],
            "destination": f"{box}/LOOP"}).json()
        assert "into itself" in reply["failed"][0]["error"]
    assert names(api, nas, f"{box}/loop") == ["a.txt"]


def test_duplicate_and_move(api, nas, box):
    put(api, nas, box, "a.txt", relative="v1.2")
    api.post("/api/files/copy", json={"serverId": nas, "destination": box,
                                      "sources": [f"{box}/v1.2"]})
    assert names(api, nas, box) == ["v1.2", "v1.2 2"]
    assert names(api, nas, f"{box}/v1.2 2") == ["a.txt"]
    # Cut and paste where it already is changes nothing.
    api.post("/api/files/move", json={"serverId": nas, "destination": box,
                                      "sources": [f"{box}/v1.2"]})
    assert names(api, nas, box) == ["v1.2", "v1.2 2"]


def test_copy_keeps_the_date(api, nas, box):
    from app.services import smb
    import smbclient
    put(api, nas, box, "old.txt")
    session = smb.require(nas)
    smbclient.utime(smb._unc(session, f"{box}/old.txt"),
                    times=(10**9, 10**9), **session.smb())
    api.post("/api/files/copy", json={"serverId": nas, "destination": box,
                                      "sources": [f"{box}/old.txt"]})
    listing = api.get("/api/files/list", params={"serverId": nas, "path": box})
    assert {e["modified"] for e in listing.json()["entries"]} == {10**9}


def test_two_accounts_on_one_host(api, nas, box):
    from app.services import smb
    second = api.post("/api/servers", json=profile(2)).json()["id"]
    put(api, nas, box, "one.txt")
    # The folder belongs to the first user, so the second may not write in it.
    # If they shared a login, this would work.
    reply = api.post("/api/files/mkdir", json={"serverId": second,
                                               "parent": box, "name": "no"})
    assert reply.status_code == 403
    smb.disconnect(second)
    assert nas in smb._sessions
    assert names(api, nas, box) == ["one.txt"]


def test_copy_and_move_between_servers(api, nas, box):
    other = api.post("/api/servers", json=profile(1, "other")).json()["id"]
    put(api, nas, box, "a.txt", b"A", relative="d")
    body = {"serverId": nas, "destinationServerId": other,
            "sources": [f"{box}/d"], "destination": "/"}
    copied = api.post("/api/files/copy", json=body).json()["copied"][0]["name"]
    moved = api.post("/api/files/move", json=body).json()["moved"][0]["name"]
    assert get(api, other, f"/{copied}/a.txt").content == b"A"
    assert get(api, other, f"/{moved}/a.txt").content == b"A"
    assert names(api, nas, box) == []
    api.post("/api/files/delete", json={"serverId": other,
                                        "paths": [f"/{copied}", f"/{moved}"]})


def test_cancel_stops_a_copy_and_cleans_up(api, nas, box, monkeypatch):
    from app.services import smb, transfers
    put(api, nas, box, "big.bin", b"x" * 5000)
    monkeypatch.setattr(smb, "CHUNK", 1000)
    real = transfers.progress

    def cancel_at_once(transfer_id, done, total=None):
        transfers.cancel(transfer_id)
        real(transfer_id, done, total)

    monkeypatch.setattr(transfers, "progress", cancel_at_once)
    reply = api.post("/api/files/copy", json={
        "serverId": nas, "sources": [f"{box}/big.bin"], "destination": box})
    assert reply.json()["detail"]["kind"] == "cancelled"
    assert transfers.listing()[0]["state"] == "cancelled"
    assert names(api, nas, box, showHidden=True) == ["big.bin"]


def test_rename_may_change_only_the_case(api, nas, box):
    put(api, nas, box, "Photo.JPG")
    put(api, nas, box, "taken.jpg")
    path = {"serverId": nas, "path": f"{box}/Photo.JPG"}
    assert api.post("/api/files/rename",
                    json={**path, "newName": "taken.jpg"}).status_code == 409
    assert api.post("/api/files/rename",
                    json={**path, "newName": "photo.jpg"}).status_code == 200
    assert names(api, nas, box) == ["photo.jpg", "taken.jpg"]


def test_search_properties_and_usage(api, nas, box):
    put(api, nas, box, "needle.txt", b"12345", relative="x/y")
    found = api.get("/api/files/search", params={
        "serverId": nas, "path": box, "q": "NEEDLE", "recursive": True}).json()
    assert [e["path"] for e in found["entries"]] == [f"{box}/x/y/needle.txt"]
    info = api.get("/api/files/properties",
                   params={"serverId": nas, "path": box}).json()
    assert (info["files"], info["folders"], info["size"]) == (1, 2, 5)
    space = api.get(f"/api/servers/{nas}/usage").json()
    assert 0 < space["free"] <= space["total"]


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to lock a folder")
def test_a_locked_subfolder_does_not_sink_the_search(api, nas, box):
    root = os.environ.get("SMB_TEST_ROOT", "/tmp/smb-web-client-samba")
    put(api, nas, box, "find-me.txt", relative="open")
    locked = f"{root}/share{box}/locked"
    os.mkdir(locked, 0o700)
    found = api.get("/api/files/search", params={
        "serverId": nas, "path": box, "q": "find", "recursive": True}).json()
    assert [e["name"] for e in found["entries"]] == ["find-me.txt"]
    assert found["skippedFolders"] == 1
    os.rmdir(locked)


def test_wrong_password_while_connected_is_not_masked(api, nas, box):
    reply = api.post("/api/servers/test",
                     json={**profile(), "password": "wrong"}).json()
    assert reply["failure"]["kind"] == "authentication_failed"
    assert names(api, nas, box) == []


def test_wrong_share(api):
    reply = api.post("/api/servers/test", json=profile(share="nope")).json()
    assert reply["failure"]["kind"] == "share_not_found"


def test_a_dropped_connection_comes_back(api, nas, box):
    from app.services import smb
    for connection in smb.require(nas).cache.values():
        connection.transport.close()
    statuses = [api.get("/api/files/list", params={"serverId": nas, "path": box}
                        ).status_code for _ in range(2)]
    assert statuses[-1] == 200
