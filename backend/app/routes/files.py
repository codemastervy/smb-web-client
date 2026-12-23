"""Browsing and file operations on a connected server."""
from __future__ import annotations

import asyncio
import mimetypes
import re
import urllib.parse
from typing import Iterator, Optional

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Query,
                     Request, Response, UploadFile)
from fastapi.responses import StreamingResponse

from ..auth import require_auth
from ..config import MAX_UPLOAD_BYTES
from ..models import DeleteRequest, MkdirRequest, RenameRequest, TransferRequest
from ..services import servers, smb, transfers
from ..services.failures import Failure

router = APIRouter(prefix="/api/files", tags=["files"],
                   dependencies=[Depends(require_auth)])


# Types a browser can display without running anything. Everything else is
# forced to download: HTML or SVG served inline from this origin would run
# script with the signed-in session, and the files come from a server other
# people can write to.
_INLINE_PREFIXES = ("image/", "video/", "audio/")
_INLINE_EXACT = {"application/pdf", "text/plain"}
_NEVER_INLINE = {"image/svg+xml"}


def _inline_safe(media_type: str) -> bool:
    if media_type in _NEVER_INLINE:
        return False
    return media_type in _INLINE_EXACT or media_type.startswith(_INLINE_PREFIXES)


def _fail(failure: Failure) -> HTTPException:
    return HTTPException(status_code=failure.http_status,
                         detail=failure.to_dict())


def _label(server_id: str) -> str:
    profile = servers.get(server_id)
    return profile["name"] if profile else server_id


@router.get("/list")
async def list_directory(serverId: str = Query(...), path: str = Query("/"),
                         showHidden: bool = Query(False)) -> dict:
    try:
        return await asyncio.to_thread(smb.listdir, serverId, path, showHidden)
    except Failure as failure:
        raise _fail(failure)


@router.get("/search")
async def search(serverId: str = Query(...), path: str = Query("/"),
                 q: str = Query(...), recursive: bool = Query(False),
                 showHidden: bool = Query(False)) -> dict:
    try:
        return await asyncio.to_thread(smb.search, serverId, path, q,
                                       recursive, showHidden)
    except Failure as failure:
        raise _fail(failure)


@router.get("/properties")
async def properties(serverId: str = Query(...), path: str = Query(...)) -> dict:
    try:
        return await asyncio.to_thread(smb.properties, serverId, path)
    except Failure as failure:
        raise _fail(failure)


@router.post("/mkdir")
async def mkdir(req: MkdirRequest) -> dict:
    try:
        return await asyncio.to_thread(smb.mkdir, req.server_id, req.parent,
                                       req.name)
    except Failure as failure:
        raise _fail(failure)


@router.post("/rename")
async def rename(req: RenameRequest) -> dict:
    try:
        return await asyncio.to_thread(smb.rename, req.server_id, req.path,
                                       req.new_name)
    except Failure as failure:
        raise _fail(failure)


@router.post("/copy")
async def copy(req: TransferRequest) -> dict:
    return await _run_transfer(req, move=False)


@router.post("/move")
async def move(req: TransferRequest) -> dict:
    return await _run_transfer(req, move=True)


async def _run_transfer(req: TransferRequest, move: bool) -> dict:
    label = _label(req.destination_server_id or req.server_id)
    name = f"{len(req.sources)} item(s)" if len(req.sources) != 1 \
        else req.sources[0].rsplit("/", 1)[-1]
    transfer_id = transfers.start(name, "move" if move else "copy", label)

    def progress(copied: int) -> None:
        transfers.progress(transfer_id, copied)

    try:
        result = await asyncio.to_thread(smb.transfer, req.server_id,
                                         req.sources, req.destination, move,
                                         req.destination_server_id, progress)
    except Failure as failure:
        transfers.fail(transfer_id, failure)
        raise _fail(failure)

    if result["failed"]:
        transfers.finish(transfer_id, "failed", result["failed"][0]["error"])
    else:
        transfers.finish(transfer_id, "completed")
    return result


@router.post("/delete")
async def delete(req: DeleteRequest) -> dict:
    try:
        return await asyncio.to_thread(smb.delete, req.server_id, req.paths)
    except Failure as failure:
        raise _fail(failure)


@router.post("/upload")
async def upload(request: Request, serverId: str = Form(...),
                 path: str = Form("/"),
                 relative: str = Form("", max_length=4096),
                 file: UploadFile = File(...)) -> dict:
    filename = (file.filename or "upload").replace("\\", "/").rsplit("/", 1)[-1]

    # Cheap early reject on the declared size, so an obviously-too-big upload
    # is refused before a byte reaches the share. Advisory only -- the header
    # is client-supplied, so write_file enforces the real limit while
    # streaming.
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        raise _fail(Failure("too_large", _label(serverId)))

    transfer_id = transfers.start(filename, "upload", _label(serverId),
                                  file.size)

    def progress(written: int) -> None:
        transfers.progress(transfer_id, written)

    try:
        result = await asyncio.to_thread(smb.write_file, serverId, path,
                                         filename, file.file, progress,
                                         MAX_UPLOAD_BYTES, relative)
    except Failure as failure:
        transfers.fail(transfer_id, failure)
        raise _fail(failure)
    finally:
        await file.close()

    transfers.finish(transfer_id, "completed")
    return result


def parse_range(header: Optional[str], size: int
                ) -> Optional[tuple[int, int]]:
    """(first, last) for a single `bytes=` range, or None to send it all.

    Raises ValueError when the range lies outside the file. Several ranges at
    once are legal but nobody needs them here; a full reply is a valid answer.
    """
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", (header or "").strip())
    if not match or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    if first == "":
        if int(last) == 0 or size == 0:
            raise ValueError("unsatisfiable")
        return max(0, size - int(last)), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size:
        raise ValueError("unsatisfiable")
    return (start, end) if start <= end else None


def _tracked(transfer_id: str, chunks: Iterator[bytes]) -> Iterator[bytes]:
    """Pass chunks through, keeping the transfer entry honest whatever ends
    it: the last byte, an error, a cancel, or the browser hanging up."""
    sent = 0
    state = "cancelled"
    error = None
    try:
        for chunk in chunks:
            sent += len(chunk)
            transfers.progress(transfer_id, sent)
            yield chunk
        state = "completed"
    except Failure as failure:
        if failure.kind != "cancelled":
            state, error = "failed", failure.message
        raise
    except Exception as exc:  # noqa: BLE001
        state, error = "failed", str(exc)
        raise
    finally:
        transfers.finish(transfer_id, state, error)


def _disposition(kind: str, name: str) -> str:
    return f"{kind}; filename*=UTF-8''{urllib.parse.quote(name)}"


@router.get("/download")
async def download(request: Request, serverId: str = Query(...),
                   path: str = Query(...), inline: bool = Query(False)):
    try:
        info = await asyncio.to_thread(smb.stat, serverId, path)
    except Failure as failure:
        raise _fail(failure)
    if info["isDir"]:
        raise HTTPException(status_code=400,
                            detail="cannot download a folder directly; use "
                                   "/api/files/zip")

    name, size = info["name"], info["size"]
    etag = f'"{int(info["modified"] * 1000):x}-{size:x}"'
    wanted = request.headers.get("range")
    # A resumed download must not be stitched onto a file that has changed.
    if request.headers.get("if-range", etag) != etag:
        wanted = None
    try:
        span = parse_range(wanted, size)
    except ValueError:
        return Response(status_code=416,
                        headers={"Content-Range": f"bytes */{size}"})

    start, end = span or (0, size - 1)
    length = max(0, end - start + 1)
    body = smb.read_file(serverId, path, start=start, length=length)
    # A video player asks for dozens of small ranges. Those are playback, not
    # downloads, and would bury the real ones in the Transfers panel.
    if not inline:
        body = _tracked(transfers.start(name, "download", _label(serverId),
                                        length), body)

    media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    show_inline = inline and _inline_safe(media_type)
    headers = {
        "Content-Disposition":
            _disposition("inline" if show_inline else "attachment", name),
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "Content-Length": str(length),
    }
    if span:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if media_type != "application/pdf":
        # Even if a browser rendered this as a document it gets no script and
        # a sandboxed origin. PDFs are exempt: the built-in viewer refuses a
        # sandbox.
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
            "img-src 'self' data:; media-src 'self'")
    if not show_inline and media_type.startswith("text/"):
        media_type = "application/octet-stream"

    return StreamingResponse(body, status_code=206 if span else 200,
                             media_type=media_type, headers=headers)


@router.post("/zip")
async def download_zip(serverId: str = Form(...),
                       paths: list[str] = Form(..., max_length=5000)):
    """Folders, or several items, as one .zip built while it downloads.

    A form post, so the browser saves it like any other download and a long
    selection does not have to fit in a URL.
    """
    try:
        # Fails here, as a proper error, rather than halfway into a zip.
        for path in paths:
            await asyncio.to_thread(smb.stat, serverId, path)
        name = smb.zip_name(_label(serverId), paths)
    except Failure as failure:
        raise _fail(failure)

    body = _tracked(transfers.start(name, "download", _label(serverId)),
                    smb.zip_stream(serverId, paths))
    return StreamingResponse(body, media_type="application/zip", headers={
        "Content-Disposition": _disposition("attachment", name),
        "X-Content-Type-Options": "nosniff",
    })
