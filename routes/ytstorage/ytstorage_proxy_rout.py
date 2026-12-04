from typing import AsyncIterator, Optional, Tuple
from fastapi import APIRouter, Request, Query, HTTPException, Path
from fastapi.responses import StreamingResponse
import os
import re
from email.utils import formatdate

from services.ytstorage.base_srv import StorageClient

router = APIRouter(prefix="/internal/storage", tags=["storage"])

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


def _content_type_for(path: str) -> str:
    low = path.lower()
    if low.endswith(".png"): return "image/png"
    if low.endswith(".jpg") or low.endswith(".jpeg"): return "image/jpeg"
    if low.endswith(".webp"): return "image/webp"
    if low.endswith(".gif"): return "image/gif"
    if low.endswith(".vtt"): return "text/vtt; charset=utf-8"
    if low.endswith(".webm"): return "video/webm"
    if low.endswith(".mp4"): return "video/mp4"
    return "application/octet-stream"


def _cache_control_for(content_type: str) -> Optional[str]:
    """
    Cache policy:
    - For videos: keep downstream caching (unchanged).
    - For non-video assets (images, VTT, others): disable caching to ensure updates are visible immediately.
    """
    if content_type.startswith("video/"):
        return None  # let downstream (e.g. nginx) apply its own caching for videos
    # Disable caching for images/tracks/other small assets to avoid stale content
    return "no-store"


async def _get_meta(storage: StorageClient, rel: str) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """(size, mtime_ms, etag) of the file; any of them may be None."""
    try:
        st = storage.stat(rel)
        if hasattr(st, "__await__"):  # async
            st = await st
        mt: Optional[int] = None
        et: Optional[str] = None
        # st is a dict for remote, or tuple(size, mtime) for local
        if isinstance(st, dict):
            sz = int(st.get("size_bytes", -1))
            try:
                mt = int(st.get("updated_at_ms") or 0) or None
            except Exception:
                mt = None
            et = (st.get("etag") or None)
        elif isinstance(st, tuple) and len(st) >= 1:
            sz = int(st[0])
            if len(st) >= 2:
                try:
                    mt = int(float(st[1]) * 1000) or None
                except Exception:
                    mt = None
        else:
            sz = -1
        return (sz if sz >= 0 else None), mt, et
    except Exception:
        return None, None, None


def _validators(ct: str, size: Optional[int], mtime_ms: Optional[int], etag: Optional[str]) -> dict:
    """
    ETag + Last-Modified for videos. Without them a browser cannot tell that the pieces of the file it keeps in its
    cache (Range requests are cached piece by piece) belong to another version of the file: after the file is
    replaced/re-encoded under the same URL playback stalls at some offset until the site data is cleared.
    No Cache-Control here on purpose: nginx would stop caching the video.
    """
    if not ct.startswith("video/") or size is None or not mtime_ms:
        return {}
    tag = str(etag).strip('"') if etag else "%x-%x" % (size, mtime_ms)
    return {"ETag": '"%s"' % tag, "Last-Modified": formatdate(mtime_ms / 1000.0, usegmt=True)}


def _parse_range(hval: Optional[str], size: Optional[int]) -> Optional[Tuple[int, int]]:
    """
    Parse Range: bytes=start-end. Returns (start, end) inclusive.
    Validates against total size when provided. Returns None if header missing/invalid.
    """
    if not hval:
        return None
    m = _RANGE_RE.match(hval.strip())
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return None
    if size is None:
        # Can't validate, but return something only if start provided
        if start_s != "":
            s = int(start_s)
            e = int(end_s) if end_s != "" else s
            return (max(0, s), max(s, e))
        return None
    # With size known
    if start_s != "":
        s = max(0, int(start_s))
        e = int(end_s) if end_s != "" else (size - 1)
        e = min(e, size - 1)
        if s > e:
            return None
        return (s, e)
    else:
        # suffix range: bytes=-N
        n = int(end_s)
        if n <= 0:
            return None
        s = max(size - n, 0)
        e = size - 1
        return (s, e)


async def _stream_full(storage: StorageClient, rel: str, ct: str, size: Optional[int], extra: Optional[dict] = None) -> StreamingResponse:
    async def _aiter() -> AsyncIterator[bytes]:
        # Support both async and sync readers
        try:
            reader = await storage.open_reader(rel)  # async
            async for chunk in reader:
                if chunk:
                    yield chunk
        except TypeError:
            reader = storage.open_reader(rel)        # sync
            while True:
                chunk = reader.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
            try:
                reader.close()
            except Exception:
                pass
    headers = {}
    if size is not None:
        headers["Content-Length"] = str(size)
    headers["Accept-Ranges"] = "bytes"
    cc = _cache_control_for(ct)
    if cc:
        headers["Cache-Control"] = cc
    if extra:
        headers.update(extra)
    return StreamingResponse(_aiter(), media_type=ct, headers=headers, status_code=200)


async def _stream_range(storage: StorageClient, rel: str, ct: str, size: int, rng: Tuple[int, int], extra: Optional[dict] = None) -> StreamingResponse:
    start, end = rng
    length = end - start + 1

    async def _aiter() -> AsyncIterator[bytes]:
        try:
            reader = await storage.open_reader(rel, offset=start, length=length)  # async
            async for chunk in reader:
                if chunk:
                    yield chunk
        except TypeError:
            reader = storage.open_reader(rel)        # sync (no offset/length for local)
            try:
                reader.seek(start)
            except Exception:
                pass
            remaining = length
            while remaining > 0:
                chunk = reader.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
            try:
                reader.close()
            except Exception:
                pass

    headers = {
        "Content-Type": ct,
        "Content-Length": str(length),
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Accept-Ranges": "bytes",
    }
    cc = _cache_control_for(ct)
    if cc:
        headers["Cache-Control"] = cc
    if extra:
        headers.update(extra)
    return StreamingResponse(_aiter(), media_type=ct, headers=headers, status_code=206)


async def _serve(request: Request, raw_path: str) -> StreamingResponse:
    if not raw_path:
        raise HTTPException(status_code=400, detail="missing_path")
    rel = raw_path.strip().lstrip("/")
    storage: StorageClient = request.app.state.storage
    ct = _content_type_for(rel)

    size, mtime_ms, etag = await _get_meta(storage, rel)
    extra = _validators(ct, size, mtime_ms, etag)
    # Parse Range if present and we know size
    rng_hdr = request.headers.get("range") or request.headers.get("Range")
    rng = _parse_range(rng_hdr, size)

    if rng and size is not None:
        return await _stream_range(storage, rel, ct, size, rng, extra)

    # Fallback: full stream
    return await _stream_full(storage, rel, ct, size, extra)


@router.get("/file")
async def storage_file_query(request: Request, path: str = Query(...)) -> StreamingResponse:
    """
    Form-1: /internal/storage/file?path=Fx/Fx8.../original.webm
    """
    return await _serve(request, path)

@router.get("/file/{path:path}")
async def storage_file_path(request: Request, path: str = Path(...)) -> StreamingResponse:
    """
    Form-2: /internal/storage/file/Fx/Fx8.../sprites/sprite_0001.jpg
    """
    return await _serve(request, path)