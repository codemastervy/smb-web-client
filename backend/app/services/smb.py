"""The SMB client itself.

This module is the only place that talks SMB. It is a *client*: it connects
out to file servers, and it never listens, never exports a share, and never
touches the container's own disks.

Sessions
--------
Each saved profile owns a private smbprotocol connection cache. The library's
default pool is shared and keyed by host only, which would let two profiles on
the same host borrow each other's login, and would make disconnecting one of
them cut off the other. An idle reaper closes sessions that have gone unused,
so a NAS that spins its disks down is not held awake by a browser tab nobody
is looking at.

Paths
-----
The API speaks in POSIX-looking paths relative to the share root
(`/Documents/report.pdf`). They are converted to UNC (`\\\\host\\share\\...`)
here and nowhere else. Every path is checked for traversal before use -- a
saved profile pins the share, and a request must not be able to wander out of
it into `\\\\host\\C$`.
"""
from __future__ import annotations

import io
import logging
import posixpath
import stat as stat_module
import threading
import time
import zipfile
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

import smbclient
from smbclient import path as smb_path

from ..config import SMB_ENCRYPT, SMB_IDLE_SECONDS, SMB_TIMEOUT
from . import servers
from .failures import Failure, from_exception

log = logging.getLogger(__name__)

# Guards the two dicts below, and is only ever held for a moment. Network work
# happens under a per-server lock instead, so one unreachable server cannot
# freeze every other one for the length of its connection timeout.
_lock = threading.RLock()
_connect_locks: dict[str, threading.Lock] = {}

_ATTR_READONLY = 0x1
_ATTR_HIDDEN = 0x2
_ATTR_DIRECTORY = 0x10
_ATTR_REPARSE = 0x400

CHUNK = 1024 * 1024
MAX_QUERY = 255


@dataclass
class Session:
    server_id: str
    host: str
    port: int
    share: str
    username: str
    connected_at: float
    last_used: float = field(default_factory=time.monotonic)
    # What the SMB login used. `username` above is what the user typed; this
    # one has the domain folded in.
    login: Optional[str] = None
    password: Optional[str] = field(default=None, repr=False)
    cache: dict[str, Any] = field(default_factory=dict, repr=False)

    def smb(self) -> dict[str, Any]:
        """Arguments every smbclient call needs.

        Without the port, calls go to 445 whatever the profile says. Without
        the credentials, a dropped connection cannot be re-opened.
        """
        kwargs: dict[str, Any] = {
            "username": self.login, "password": self.password,
            "port": self.port, "connection_cache": self.cache,
            "connection_timeout": SMB_TIMEOUT,
        }
        if SMB_ENCRYPT:
            kwargs["encrypt"] = True
        return kwargs

    def touch(self) -> None:
        self.last_used = time.monotonic()


_sessions: dict[str, Session] = {}


# --------------------------------------------------------------------------
# Path handling
# --------------------------------------------------------------------------

def normalise(path: str) -> str:
    """Collapse a client path and refuse anything that escapes the share."""
    cleaned = (path or "/").replace("\\", "/")
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned

    parts: list[str] = []
    for segment in cleaned.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            # Refuse rather than pop: a request should never be *trying* to
            # climb out, and silently normalising hides a client bug or an
            # attempt to reach another share on the same host.
            raise Failure("permission_denied", "",
                          "path may not contain '..'")
        if "\x00" in segment:
            raise Failure("invalid_configuration", "", "path contains a null byte")
        parts.append(segment)
    return "/" + "/".join(parts)


def _unc(session: Session, path: str) -> str:
    relative = normalise(path).lstrip("/").replace("/", "\\")
    base = rf"\\{session.host}\{session.share}"
    return f"{base}\\{relative}" if relative else base


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------

def _open(session: Session) -> None:
    """Sign in and prove the share itself can be opened.

    Registering the session only proves the server accepted the login. Opening
    the share root makes a wrong share name surface here as share_not_found,
    and a forbidden share as permission_denied, not on the first listing.

    scandir, not isdir: isdir() returns False for a missing path, which would
    hide which of those it was.
    """
    # `encrypt` is only ever passed to turn encryption on (see Session.smb):
    # encrypt=False raises once a connection has negotiated it.
    smbclient.register_session(session.host, **session.smb())
    if session.share:
        with smbclient.scandir(_unc(session, "/"), **session.smb()) as entries:
            next(entries, None)


def _login_name(username: str, domain: str) -> Optional[str]:
    # smbprotocol wants the domain folded into the username when present.
    return (f"{domain}\\{username}" if domain and username else username) or None


def _close(session: Session) -> None:
    try:
        smbclient.reset_connection_cache(fail_on_error=False,
                                         connection_cache=session.cache)
    except Exception as exc:  # noqa: BLE001 - it is going away regardless
        log.debug("error closing session to %s: %s", session.host, exc)


def connect(server_id: str, one_off_password: Optional[str] = None) -> Session:
    """Open (or reuse) a session for a saved profile."""
    profile = servers.raw(server_id)
    if not profile:
        raise Failure("invalid_configuration", "", "no such saved server")

    host = profile["host"]
    port = profile.get("port", 445)
    share = (profile.get("share_name") or "").strip("/\\")
    target = profile.get("name") or host

    if not share:
        raise Failure("invalid_configuration", target,
                      "no share name is set for this server")

    username, saved_password, domain = servers.credentials(server_id)
    password = one_off_password or saved_password or ""

    if profile.get("password_enc") and saved_password is None \
            and not one_off_password:
        # Stored but undecryptable: ADMIN_PASSWORD changed. Say so plainly
        # rather than presenting it as a rejected password.
        raise Failure(
            "authentication_failed", target,
            underlying="saved credential could not be decrypted with the "
                       "current ADMIN_PASSWORD",
            override_message=(
                f"The saved password for {target} can no longer be read. This "
                f"happens when ADMIN_PASSWORD changes, because the encryption "
                f"key is derived from it. Choose Edit Connection and enter the "
                f"password again — the server has not rejected anything."),
        )

    with _lock:
        gate = _connect_locks.setdefault(server_id, threading.Lock())

    with gate:
        with _lock:
            existing = _sessions.get(server_id)
        if existing and not one_off_password:
            existing.touch()
            return existing

        session = Session(server_id, host, port, share, username, time.time(),
                          login=_login_name(username, domain),
                          password=password or None)
        try:
            _open(session)
        except Exception as exc:  # noqa: BLE001 - translated below
            _close(session)
            failure = _as_share_failure(exc, target)
            log.info("connect to %s failed: %s (%s)", target, failure.kind,
                     failure.underlying)
            raise failure

        with _lock:
            previous = _sessions.pop(server_id, None)
            _sessions[server_id] = session
        if previous:
            _close(previous)
        log.info("connected to %s as %s", target, username or "guest")
        return session


def require(server_id: str) -> Session:
    with _lock:
        session = _sessions.get(server_id)
    if session is None:
        # Reconnect transparently -- a browser refresh should not force the
        # user to click Connect again when credentials are saved.
        return connect(server_id)
    session.touch()
    return session


def disconnect(server_id: str) -> bool:
    with _lock:
        session = _sessions.pop(server_id, None)
    if session is None:
        return False
    _close(session)
    return True


def status(server_id: str) -> dict[str, Any]:
    with _lock:
        session = _sessions.get(server_id)
    if session is None:
        return {"state": "idle"}
    return {"state": "connected",
            "connectedAt": session.connected_at,
            "username": session.username}


def all_status() -> dict[str, dict[str, Any]]:
    return {sid: status(sid) for sid in
            [s["id"] for s in servers.list_servers()]}


def reap_idle() -> None:
    """Close sessions nobody has used for a while."""
    now = time.monotonic()
    stale = []
    with _lock:
        for sid, session in list(_sessions.items()):
            if now - session.last_used > SMB_IDLE_SECONDS:
                stale.append(sid)
    for sid in stale:
        log.info("closing idle session %s", sid)
        disconnect(sid)


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------

def _as_share_failure(exc: BaseException, target: str) -> Failure:
    """Translate an error raised while opening the SHARE ROOT.

    Context changes the right message. A server that answers
    STATUS_OBJECT_NAME_NOT_FOUND for `\\\\host\\Typo` means "no such share",
    not "that file is gone" -- and the useful action is Edit Connection, so
    the generic not_found is remapped here where we know what was opened.
    """
    failure = from_exception(exc, target)
    if failure.kind == "not_found":
        return Failure("share_not_found", target, failure.underlying)
    return failure


# After one of these the connection itself is suspect, so it is dropped and
# the next request signs in afresh.
_CONNECTION_KINDS = {"timed_out", "host_unreachable", "connection_refused",
                     "authentication_failed"}


def _translate(exc: BaseException, session: Session) -> Failure:
    failure = from_exception(exc, _target(session))
    if failure.kind in _CONNECTION_KINDS:
        with _lock:
            if _sessions.get(session.server_id) is session:
                _sessions.pop(session.server_id)
        _close(session)
    return failure


def _target(session: Session) -> str:
    profile = servers.raw(session.server_id) or {}
    return profile.get("name") or session.host


def _describe(entry, parent_virtual: str) -> dict[str, Any]:
    # Everything needed arrived with the listing itself. Calling entry.stat()
    # would cost one more round trip per file, which is seconds in a big
    # folder over Wi-Fi.
    info = entry.smb_info
    try:
        is_dir = entry.is_dir()
    except Exception:  # noqa: BLE001 - a link to somewhere unreachable
        is_dir = False

    name = entry.name
    return {
        "name": name,
        "path": posixpath.join(parent_virtual, name),
        "isDir": is_dir,
        "size": None if is_dir else info.end_of_file,
        "modified": info.last_write_time.timestamp(),
        "created": info.creation_time.timestamp(),
        "hidden": name.startswith(".")
        or bool(info.file_attributes & _ATTR_HIDDEN),
        "readOnly": bool(info.file_attributes & _ATTR_READONLY),
        "isLink": bool(info.file_attributes & _ATTR_REPARSE),
    }


def listdir(server_id: str, path: str, show_hidden: bool = False
            ) -> dict[str, Any]:
    session = require(server_id)
    virtual = normalise(path)
    try:
        entries = []
        for entry in smbclient.scandir(_unc(session, virtual), **session.smb()):
            described = _describe(entry, virtual)
            if not show_hidden and described["hidden"]:
                continue
            entries.append(described)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)

    return {"serverId": server_id, "path": virtual, "entries": entries}


def search(server_id: str, path: str, query: str, recursive: bool = False,
           show_hidden: bool = False, limit: int = 500) -> dict[str, Any]:
    """Filter the current folder, or walk the tree when recursive.

    Bounded by a result limit and a wall-clock deadline: a recursive search
    over a large share is a lot of round trips, and an unbounded one would
    hang the request.
    """
    session = require(server_id)
    virtual = normalise(path)
    needle = query.strip().lower()
    if len(needle) > MAX_QUERY:
        raise Failure("invalid_configuration", "", "search text is too long",
                      override_message="That search text is too long.")
    if not needle:
        return {"serverId": server_id, "path": virtual, "entries": [],
                "truncated": False}

    results: list[dict[str, Any]] = []
    truncated = False
    skipped = 0
    deadline = time.monotonic() + 25.0
    queue = deque([virtual])

    while queue and not truncated:
        if time.monotonic() > deadline:
            truncated = True
            break
        current = queue.popleft()
        try:
            for entry in smbclient.scandir(_unc(session, current),
                                           **session.smb()):
                described = _describe(entry, current)
                if not show_hidden and described["hidden"]:
                    continue
                if needle in described["name"].lower():
                    results.append(described)
                    if len(results) >= limit:
                        truncated = True
                        break
                # Links are listed but not walked: one that points at its own
                # parent would never end.
                if recursive and described["isDir"] and not described["isLink"]:
                    queue.append(described["path"])
        except Exception as exc:  # noqa: BLE001
            failure = _translate(exc, session)
            # One locked or vanished subfolder must not throw away everything
            # found elsewhere. A dead connection, or the starting folder
            # itself failing, is still an error.
            if current == virtual or failure.kind not in {
                    "permission_denied", "not_found"}:
                raise failure
            skipped += 1

    return {"serverId": server_id, "path": virtual, "entries": results,
            "truncated": truncated, "skippedFolders": skipped, "query": query}


def stat(server_id: str, path: str) -> dict[str, Any]:
    session = require(server_id)
    virtual = normalise(path)
    try:
        info = smbclient.stat(_unc(session, virtual), **session.smb())
        is_dir = stat_module.S_ISDIR(info.st_mode)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)
    return {"path": virtual, "name": posixpath.basename(virtual),
            "isDir": is_dir, "size": None if is_dir else info.st_size,
            "modified": info.st_mtime}


def mkdir(server_id: str, parent: str, name: str) -> dict[str, Any]:
    _reject_bad_name(name)
    session = require(server_id)
    virtual = posixpath.join(normalise(parent), name)
    try:
        smbclient.mkdir(_unc(session, virtual), **session.smb())
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)
    return {"path": virtual, "name": name, "isDir": True}


def rename(server_id: str, path: str, new_name: str) -> dict[str, Any]:
    _reject_bad_name(new_name)
    session = require(server_id)
    source = normalise(path)
    if source == "/":
        raise Failure("permission_denied", _target(session),
                      "refusing to rename the share root")
    destination = posixpath.join(posixpath.dirname(source), new_name)
    try:
        # Windows and most NAS shares ignore case, so `Photo.JPG` "exists" when
        # the wish is only to change it to `photo.jpg`.
        case_only = source.lower() == destination.lower() and source != destination
        if not case_only and _exists(session, destination):
            raise Failure("already_exists", _target(session))
        smbclient.rename(_unc(session, source), _unc(session, destination),
                         **session.smb())
    except Failure:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)
    return {"path": destination, "name": new_name}


def _reject_bad_name(name: str) -> None:
    if not name or name in {".", ".."}:
        raise Failure("invalid_configuration", "", "invalid name")
    if any(c in name for c in '\\/:*?"<>|') or "\x00" in name:
        raise Failure("invalid_configuration", "",
                      'a name may not contain \\ / : * ? " < > |')


def _exists(session: Session, path: str) -> bool:
    return smb_path.lexists(_unc(session, path), **session.smb())


def numbered(name: str, counter: int, is_dir: bool = False) -> str:
    """`report.pdf` -> `report 2.pdf`, matching the native app's behaviour.

    A folder has no extension (`v1.2` -> `v1.2 2`), and neither does a dotfile
    (`.env` -> `.env 2`).
    """
    stem, dot, suffix = name.rpartition(".")
    if is_dir or not dot or not stem:
        return f"{name} {counter}"
    return f"{stem} {counter}.{suffix}"


def unique_name(session: Session, directory: str, name: str,
                is_dir: bool = False) -> str:
    candidate, counter = name, 2
    while _exists(session, posixpath.join(directory, candidate)):
        candidate = numbered(name, counter, is_dir)
        counter += 1
    return candidate


Progress = Callable[[int], None]


def _attributes(session: Session, path: str) -> int:
    """Attributes of the item itself, never of what a link points to."""
    return smbclient.lstat(_unc(session, path),
                           **session.smb()).st_file_attributes


def _is_real_dir(attributes: int) -> bool:
    """A folder, and not a symlink or junction leading somewhere else."""
    return bool(attributes & _ATTR_DIRECTORY) and not attributes & _ATTR_REPARSE


def _temp_name(name: str) -> str:
    return f".{name}.part"


def _quiet_remove(session: Session, path: str) -> None:
    try:
        smbclient.remove(_unc(session, path), **session.smb())
    except Exception:  # noqa: BLE001 - cleanup is best effort
        pass


def _copy_file(src: Session, source: str, dst: Session, destination: str,
               on_bytes: Progress) -> None:
    """Copy under a temporary name, so a broken copy never looks complete."""
    parent, name = posixpath.split(destination)
    temp = posixpath.join(parent, _temp_name(name))
    try:
        # share_access: without it the open demands exclusive use, and fails
        # on any file somebody else is reading.
        with smbclient.open_file(_unc(src, source), mode="rb",
                                 share_access="r", **src.smb()) as reader, \
                smbclient.open_file(_unc(dst, temp), mode="wb",
                                    **dst.smb()) as writer:
            while chunk := reader.read(CHUNK):
                writer.write(chunk)
                src.touch()
                dst.touch()
                on_bytes(len(chunk))
        smbclient.rename(_unc(dst, temp), _unc(dst, destination), **dst.smb())
    except BaseException:
        _quiet_remove(dst, temp)
        raise
    try:
        info = smbclient.stat(_unc(src, source), **src.smb())
        smbclient.utime(_unc(dst, destination),
                        times=(info.st_atime, info.st_mtime), **dst.smb())
    except Exception as exc:  # noqa: BLE001 - the data is safe; dates are a bonus
        log.debug("could not keep the date of %s: %s", destination, exc)


def _copy_tree(src: Session, source: str, dst: Session, destination: str,
               on_bytes: Progress, skipped: list[str]) -> None:
    smbclient.mkdir(_unc(dst, destination), **dst.smb())
    for entry in list(smbclient.scandir(_unc(src, source), **src.smb())):
        child_src = posixpath.join(source, entry.name)
        child_dst = posixpath.join(destination, entry.name)
        attributes = entry.smb_info.file_attributes
        if _is_real_dir(attributes):
            _copy_tree(src, child_src, dst, child_dst, on_bytes, skipped)
        elif attributes & _ATTR_DIRECTORY or entry.is_symlink():
            skipped.append(child_src)
        else:
            _copy_file(src, child_src, dst, child_dst, on_bytes)


def _inside(folder: str, path: str) -> bool:
    """Is `path` that folder or anything below it? SMB names ignore case."""
    folder, path = folder.lower().rstrip("/"), path.lower().rstrip("/")
    return path == folder or path.startswith(folder + "/")


def transfer(server_id: str, sources: list[str], destination: str,
             move: bool, destination_server_id: Optional[str] = None,
             on_progress: Optional[Progress] = None) -> dict[str, Any]:
    """Copy or move, within a share or from one saved server to another.

    Partial success is reported, not hidden.
    """
    src_session = require(server_id)
    across = destination_server_id not in (None, "", server_id)
    dst_session = require(destination_server_id) if across else src_session
    dest_dir = normalise(destination)
    done, failed, skipped = [], [], []
    total = 0

    def on_bytes(count: int) -> None:
        nonlocal total
        total += count
        if on_progress:
            on_progress(total)

    for source in sources:
        try:
            src = normalise(source)
            if src == "/":
                raise Failure("permission_denied", _target(src_session),
                              "refusing to copy or move the share root")
            attributes = _attributes(src_session, src)
            is_dir = bool(attributes & _ATTR_DIRECTORY)
            if is_dir and not across and _inside(src, dest_dir):
                verb = "move" if move else "copy"
                raise Failure(
                    "invalid_configuration", _target(src_session),
                    f"cannot {verb} a folder into itself",
                    override_message=f"You can't {verb} a folder into itself.")

            name = posixpath.basename(src)
            if move and not across and \
                    posixpath.dirname(src).lower() == dest_dir.lower():
                # Cut and paste into the same folder: already where it should
                # be, and definitely not to be renamed to "name 2".
                done.append({"source": src, "name": name})
                continue

            target_name = unique_name(dst_session, dest_dir, name, is_dir)
            target = posixpath.join(dest_dir, target_name)

            if move and not across:
                smbclient.rename(_unc(src_session, src),
                                 _unc(src_session, target), **src_session.smb())
            else:
                before = len(skipped)
                if is_dir:
                    _copy_tree(src_session, src, dst_session, target, on_bytes,
                               skipped)
                else:
                    _copy_file(src_session, src, dst_session, target, on_bytes)
                if move:
                    if len(skipped) > before:
                        raise Failure(
                            "other", _target(src_session),
                            "links were not copied",
                            override_message=(
                                f"{name} was copied, but it contains links "
                                f"that can't be moved to another server, so "
                                f"the original was kept."))
                    # Only once every byte has arrived.
                    _remove(src_session, src)
            done.append({"source": src, "name": target_name})
        except Failure as failure:
            if failure.kind == "cancelled":
                raise
            failed.append({"source": source, "error": failure.message})
        except Exception as exc:  # noqa: BLE001
            failure = _translate(exc, src_session)
            if failure.kind == "out_of_space":
                failure = Failure(failure.kind, _target(dst_session))
            failed.append({"source": source, "error": failure.message})

    return {"moved" if move else "copied": done, "failed": failed,
            "skippedLinks": skipped}


def delete(server_id: str, paths: list[str]) -> dict[str, Any]:
    session = require(server_id)
    deleted, failed = [], []

    for path in paths:
        try:
            virtual = normalise(path)
            if virtual == "/":
                raise Failure("permission_denied", _target(session),
                              "refusing to delete the share root")
            _remove(session, virtual)
            deleted.append(virtual)
        except Failure as failure:
            failed.append({"path": path, "error": failure.message})
        except Exception as exc:  # noqa: BLE001
            failed.append({"path": path,
                           "error": _translate(exc, session).message})

    return {"deleted": deleted, "failed": failed}


def _remove(session: Session, path: str,
            attributes: Optional[int] = None) -> None:
    """Delete one item. A link or junction is removed, never followed: the
    things it points to were not what the user asked to delete."""
    if attributes is None:
        attributes = _attributes(session, path)
    unc = _unc(session, path)
    if not attributes & _ATTR_DIRECTORY:
        smbclient.remove(unc, **session.smb())
        return
    if _is_real_dir(attributes):
        # SMB rmdir requires an empty directory, so recurse depth-first.
        for entry in list(smbclient.scandir(unc, **session.smb())):
            _remove(session, posixpath.join(path, entry.name),
                    entry.smb_info.file_attributes)
        session.touch()
    smbclient.rmdir(unc, **session.smb())


def properties(server_id: str, path: str) -> dict[str, Any]:
    """Size and contents of an item. Adding up a folder is time-limited."""
    session = require(server_id)
    virtual = normalise(path)
    files = folders = size = 0
    partial = False
    deadline = time.monotonic() + 20.0
    try:
        info = smbclient.stat(_unc(session, virtual), **session.smb())
        is_dir = stat_module.S_ISDIR(info.st_mode)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)

    queue = deque([virtual] if is_dir else [])
    if not is_dir:
        size = info.st_size
    while queue:
        if time.monotonic() > deadline:
            partial = True
            break
        current = queue.popleft()
        try:
            for entry in smbclient.scandir(_unc(session, current),
                                           **session.smb()):
                if _is_real_dir(entry.smb_info.file_attributes):
                    folders += 1
                    queue.append(posixpath.join(current, entry.name))
                else:
                    files += 1
                    size += entry.smb_info.end_of_file
        except Exception as exc:  # noqa: BLE001
            failure = _translate(exc, session)
            if failure.kind not in {"permission_denied", "not_found"}:
                raise failure
            partial = True

    return {"path": virtual, "name": posixpath.basename(virtual) or "/",
            "isDir": is_dir, "size": size, "files": files, "folders": folders,
            "partial": partial, "modified": info.st_mtime,
            "created": info.st_ctime}


def usage(server_id: str) -> dict[str, Any]:
    """Total and free space on the volume behind the share."""
    session = require(server_id)
    try:
        volume = smbclient.stat_volume(_unc(session, "/"), **session.smb())
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)
    return {"serverId": server_id, "total": volume.total_size,
            "free": volume.caller_available_size}


def read_file(server_id: str, path: str, chunk_size: int = 512 * 1024,
              start: int = 0, length: Optional[int] = None) -> Iterator[bytes]:
    """Yield a file, or `length` bytes of it from `start`."""
    session = require(server_id)
    virtual = normalise(path)
    remaining = length
    try:
        with smbclient.open_file(_unc(session, virtual), mode="rb",
                                 share_access="r", **session.smb()) as handle:
            if start:
                handle.seek(start)
            while remaining is None or remaining > 0:
                want = chunk_size if remaining is None \
                    else min(chunk_size, remaining)
                chunk = handle.read(want)
                if not chunk:
                    break
                if remaining is not None:
                    remaining -= len(chunk)
                session.touch()
                yield chunk
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)


class _Sink(io.RawIOBase):
    """A write-only, unseekable buffer that zipfile streams into."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:  # type: ignore[override]
        self._parts.append(bytes(data))
        return len(data)

    def drain(self) -> bytes:
        data = b"".join(self._parts)
        self._parts.clear()
        return data


def zip_name(session_name: str, paths: list[str]) -> str:
    if len(paths) == 1:
        return (posixpath.basename(normalise(paths[0])) or session_name) + ".zip"
    parent = posixpath.basename(posixpath.dirname(normalise(paths[0])))
    return f"{parent or session_name}.zip"


def zip_stream(server_id: str, paths: list[str]) -> Iterator[bytes]:
    """Zip files and folders on the fly: nothing is stored on this machine.

    Entries are stored, not compressed. Most big things on a share (photos,
    video) do not compress, and trying would only slow the download down.
    Links are left out.
    """
    session = require(server_id)
    roots = [normalise(p) for p in paths]
    sink = _Sink()
    used: set[str] = set()

    def walk(path: str, arcname: str,
             attributes: int) -> Iterator[tuple[str, str, bool]]:
        if attributes & _ATTR_REPARSE and attributes & _ATTR_DIRECTORY:
            return
        if not attributes & _ATTR_DIRECTORY:
            yield path, arcname, False
            return
        yield path, arcname + "/", True
        for entry in list(smbclient.scandir(_unc(session, path),
                                            **session.smb())):
            if entry.is_symlink():
                continue
            yield from walk(posixpath.join(path, entry.name),
                            f"{arcname}/{entry.name}",
                            entry.smb_info.file_attributes)

    try:
        with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as archive:
            for root in roots:
                base = posixpath.basename(root) or _target(session)
                base = base.replace("/", "_")
                name, counter = base, 2
                while name.lower() in used:
                    name, counter = numbered(base, counter), counter + 1
                used.add(name.lower())
                attributes = _ATTR_DIRECTORY if root == "/" \
                    else _attributes(session, root)
                for path, arcname, is_dir in walk(root, name, attributes):
                    if is_dir:
                        archive.writestr(zipfile.ZipInfo(arcname), b"")
                    else:
                        info = smbclient.stat(_unc(session, path),
                                              **session.smb())
                        when = time.localtime(info.st_mtime)[:6]
                        # The zip format cannot express anything before 1980.
                        item = zipfile.ZipInfo(
                            arcname, max(when, (1980, 1, 1, 0, 0, 0)))
                        with archive.open(item, "w", force_zip64=True) as out:
                            for chunk in read_file(server_id, path):
                                out.write(chunk)
                                yield sink.drain()
                    yield sink.drain()
        yield sink.drain()
    except Failure:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, session)


def make_folders(session: Session, parent: str, relative: str) -> str:
    """Create `a/b/c` under `parent` where missing; used by folder upload."""
    current = parent
    for segment in relative.replace("\\", "/").split("/"):
        if not segment:
            continue
        _reject_bad_name(segment)
        current = posixpath.join(current, segment)
        if not smb_path.isdir(_unc(session, current), **session.smb()):
            try:
                smbclient.mkdir(_unc(session, current), **session.smb())
            except Exception as exc:  # noqa: BLE001
                # Two uploads into one new folder race to create it.
                if from_exception(exc, "").kind != "already_exists":
                    raise
    return current


def copy_limited(stream, sink, max_bytes: Optional[int], target: str,
                 on_progress: Optional[Progress] = None) -> int:
    """Copy a stream, stopping before the chunk that would break the limit."""
    written = 0
    while chunk := stream.read(CHUNK):
        written += len(chunk)
        if max_bytes is not None and written > max_bytes:
            raise Failure("too_large", target,
                          underlying=f"upload exceeded MAX_UPLOAD_BYTES "
                                     f"({max_bytes} bytes)")
        sink.write(chunk)
        if on_progress:
            on_progress(written)
    return written


def write_file(server_id: str, parent: str, filename: str, stream,
               on_progress=None, max_bytes: Optional[int] = None,
               relative: str = "") -> dict[str, Any]:
    """Stream an upload straight through to the server.

    Written to a temporary name and renamed into place, so an interrupted
    upload never leaves a half-file that looks complete.

    `max_bytes` is enforced HERE, while streaming, because that is the only
    place it can be trusted: a Content-Length header is client-supplied and a
    chunked upload has none at all. Exceeding it aborts mid-stream and deletes
    the partial file, so a phone cannot fill the share by lying about a size.
    """
    _reject_bad_name(filename)
    session = require(server_id)
    temp_path = None

    def progress(written: int) -> None:
        session.touch()
        if on_progress:
            on_progress(written)

    try:
        parent_dir = make_folders(session, normalise(parent), relative)
        final_name = unique_name(session, parent_dir, filename)
        final_path = posixpath.join(parent_dir, final_name)
        temp_path = posixpath.join(parent_dir, _temp_name(final_name))
        with smbclient.open_file(_unc(session, temp_path), mode="wb",
                                 **session.smb()) as handle:
            written = copy_limited(stream, handle, max_bytes, _target(session),
                                   progress)
        smbclient.rename(_unc(session, temp_path), _unc(session, final_path),
                         **session.smb())
    except Exception as exc:  # noqa: BLE001
        if temp_path:
            _quiet_remove(session, temp_path)
        # Failure is already translated; translating it again would relabel a
        # size rejection as a generic connection problem.
        if isinstance(exc, Failure):
            raise
        raise _translate(exc, session)

    return {"path": final_path, "name": final_name, "size": written}


def probe(host: str, port: int, username: str, password: str, domain: str,
          share: str) -> dict[str, Any]:
    """Test a connection without saving anything. Used by 'Test connection'.

    It gets a connection cache of its own. smbprotocol reuses a cached session
    for the same (server, user) *without re-authenticating*, so sharing one
    would report success for a wrong password on a host already connected.
    """
    session = Session("", host, port, share.strip("/\\"), username, time.time(),
                      login=_login_name(username, domain),
                      password=password or None)
    try:
        _open(session)
        return {"ok": True}
    except Failure as failure:
        return {"ok": False, "failure": failure.to_dict()}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "failure": _as_share_failure(exc, host).to_dict()}
    finally:
        _close(session)
