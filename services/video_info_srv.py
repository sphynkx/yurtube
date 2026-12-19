"""
Short technical info about an uploaded video (shown in the left menu of the management pages).

At upload the probe result is kept next to the video as source_info.json (original file name, size of the picture,
codecs). Old videos have no such file: their info is only what the database and the storage know (duration, size, date).
Nothing here may break a page: every failure just leaves the field out.
"""
import inspect
import json
import os
from typing import Any, Dict, Optional

INFO_NAME = "source_info.json"
ORIGINAL_NAME = "original.webm"


async def _aw(v):
    return await v if inspect.isawaitable(v) else v


def _rel(storage_rel: str, name: str) -> str:
    return os.path.join((storage_rel or "").strip("/"), name)


async def _read_all(storage, rel: str) -> bytes:
    r = await _aw(storage.open_reader(rel))
    data = b""
    if hasattr(r, "__aiter__"):
        async for ch in r:
            if ch:
                data += ch
    else:
        for ch in r:
            if ch:
                data += ch
    return data


async def _write_bytes(storage, rel: str, data: bytes) -> None:
    w = await _aw(storage.open_writer(rel, overwrite=True))
    if hasattr(w, "__aenter__"):
        async with w as f:
            await _aw(f.write(data))
    else:
        with w as f:
            f.write(data)


async def save_source_info(storage, storage_rel: str, src_info: Dict[str, Any], filename: Optional[str]) -> None:
    keep = {k: src_info.get(k) for k in ("width", "height", "vcodec", "acodec", "bitrate", "duration_sec")}
    name = os.path.basename((filename or "").replace("\\", "/")).strip()[:200]
    if name:
        keep["filename"] = name
    await _write_bytes(storage, _rel(storage_rel, INFO_NAME), json.dumps(keep, ensure_ascii=False).encode("utf-8"))


async def _size_of(storage, rel: str) -> Optional[int]:
    try:
        st = await _aw(storage.stat(rel))
        if isinstance(st, dict):
            n = int(st.get("size_bytes") or 0)
        else:
            n = int(st[0])
        return n if n > 0 else None
    except Exception:
        return None


async def load_info(storage, video: Dict[str, Any]) -> Dict[str, Any]:
    """video: a row of `videos` (dict). Returns plain JSON-able fields."""
    srel = str(video.get("storage_path") or "")
    created = video.get("created_at")
    out: Dict[str, Any] = {
        "title": video.get("title") or "",
        "duration_sec": int(video.get("duration_sec") or 0),
        "created_at": created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else None),
        "processing_status": video.get("processing_status") or "",
        "status": video.get("status") or "",
    }
    if not srel:
        return out
    try:
        rel = _rel(srel, INFO_NAME)
        if await _aw(storage.exists(rel)):
            d = json.loads((await _read_all(storage, rel)).decode("utf-8", "replace") or "{}")
            if isinstance(d, dict):
                for k in ("filename", "width", "height", "vcodec", "acodec"):
                    if d.get(k):
                        out[k] = d[k]
    except Exception:
        pass
    size = await _size_of(storage, _rel(srel, ORIGINAL_NAME))
    if size:
        out["size_bytes"] = size
    return out
