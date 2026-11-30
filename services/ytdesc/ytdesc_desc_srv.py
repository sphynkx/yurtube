"""
Work with the video's description/ folder in the storage:
  - read manifest, compute the tree hash (same algorithm as in the ytdesc service),
  - upload the folder to the service when it is not cached there,
  - generate(): the real generator - sends captions to the service, receives a zip and unpacks it into description/,
  - PROTOTYPE generator: build a simple description from captions.vtt (kept as a fallback).

Tree hash (must match ytdesc/utils/hash_ut.py):
  line(path) = f"{path}\\0{sha256_hex(file bytes)}\\n"; tree_hash = sha256_hex(concatenation of the sorted lines).
  Hidden files/folders (name starts with ".") are ignored.
"""
from __future__ import annotations

import hashlib
import inspect
import io
import json
import os
import re
import zipfile
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from services.ytdesc import ytdesc_client_srv as client

DESC_DIR = "description"
_FILE, _DIR = 1, 2

# signature of the folder (path,size,mtime...) -> tree hash; avoids re-reading unchanged files
_hash_cache: Dict[str, Tuple[tuple, str]] = {}


async def _aw(v):
    return await v if inspect.isawaitable(v) else v


def desc_rel(storage_rel: str) -> str:
    return os.path.join(storage_rel.strip("/"), DESC_DIR)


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


async def _list(storage, rel_dir: str) -> List[Dict[str, Any]]:
    res = await _aw(storage.listdir(rel_dir))
    entries = res.get("entries", []) if isinstance(res, dict) else list(res or [])
    out = []
    for e in entries:
        if isinstance(e, dict):
            out.append({"name": e.get("name", ""), "type": int(e.get("file_type", 0)),
                        "size": int(e.get("size_bytes", 0)), "mtime": int(e.get("updated_at_ms", 0))})
        else:
            out.append({"name": str(e), "type": _FILE, "size": 0, "mtime": 0})
    return out


async def list_files(storage, storage_rel: str) -> List[Dict[str, Any]]:
    """All files of description/ recursively: [{path, size, mtime}], sorted by path. [] when no folder."""
    root = desc_rel(storage_rel)
    if not await _aw(storage.exists(root)):
        return []
    out: List[Dict[str, Any]] = []

    async def walk(rel_dir: str, prefix: str) -> None:
        for e in await _list(storage, rel_dir):
            name = e["name"]
            if not name or name.startswith("."):
                continue
            if e["type"] == _DIR:
                await walk(os.path.join(rel_dir, name), prefix + name + "/")
            else:
                out.append({"path": prefix + name, "size": e["size"], "mtime": e["mtime"]})

    await walk(root, "")
    out.sort(key=lambda x: x["path"])
    return out


async def read_manifest(storage, storage_rel: str) -> Optional[Dict[str, Any]]:
    rel = os.path.join(desc_rel(storage_rel), "manifest.json")
    try:
        if not await _aw(storage.exists(rel)):
            return None
        m = json.loads((await _read_all(storage, rel)).decode("utf-8", "replace") or "{}")
        return m if isinstance(m, dict) else None
    except Exception:
        return None


async def is_ready(storage, storage_rel: str) -> bool:
    m = await read_manifest(storage, storage_rel)
    return bool(m and m.get("status") == "ready")


async def tree_hash(storage, storage_rel: str, files: Optional[List[Dict[str, Any]]] = None) -> str:
    files = files if files is not None else await list_files(storage, storage_rel)
    sig = tuple((f["path"], f["size"], f["mtime"]) for f in files)
    key = storage_rel
    cached = _hash_cache.get(key)
    if cached and cached[0] == sig and all(f["mtime"] for f in files):
        return cached[1]
    base = desc_rel(storage_rel)
    lines = []
    for f in files:
        data = await _read_all(storage, os.path.join(base, f["path"]))
        lines.append("%s\0%s\n" % (f["path"], hashlib.sha256(data).hexdigest()))
    lines.sort()
    h = hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()
    _hash_cache[key] = (sig, h)
    return h


async def ensure_uploaded(storage, storage_rel: str, video_id: str) -> str:
    """Makes sure the service has the current description. Returns its hash."""
    files = await list_files(storage, storage_rel)
    if not files:
        raise client.YTDescError("no_description", "this video has no description", 404)
    if not await is_ready(storage, storage_rel):
        raise client.YTDescError("not_ready", "description is not ready", 409)
    h = await tree_hash(storage, storage_rel, files)
    if await client.has_description(video_id, h):
        return h

    base = desc_rel(storage_rel)

    async def items():
        for f in files:
            yield "file", f["path"]
            r = await _aw(storage.open_reader(os.path.join(base, f["path"])))
            if hasattr(r, "__aiter__"):
                async for ch in r:
                    if ch:
                        yield "data", ch
            else:
                for ch in r:
                    if ch:
                        yield "data", ch

    res = await client.put_description(video_id, h, items())
    return res["description_hash"]


# ------------------------------------------------------------------ PROTOTYPE generator

_TIMING = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})")
_SPK = re.compile(r"<c\.spk(\d+)>")
_TAG = re.compile(r"<[^>]+>")


def fmt_tc(sec: float) -> str:
    s = int(sec)
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return "%d:%02d:%02d" % (h, m, ss) if h else "%02d:%02d" % (m, ss)


def parse_cues(vtt: str) -> List[Dict[str, Any]]:
    cues: List[Dict[str, Any]] = []
    text = (vtt or "").replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    for block in re.split(r"\n{2,}", text):
        lines = block.strip("\n").split("\n")
        for i, ln in enumerate(lines[:2]):
            m = _TIMING.match(ln)
            if not m:
                continue
            g = m.groups()
            start = int(g[0] or 0) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000.0
            end = int(g[4] or 0) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000.0
            payload = "\n".join(lines[i + 1:])
            sm = _SPK.search(payload)
            body = re.sub(r"\s+", " ", _TAG.sub("", payload)).strip()
            if body:
                cues.append({"start": start, "end": end, "speaker": ("Speaker %s" % sm.group(1)) if sm else "", "text": body})
            break
    return cues


def build_demo_files(video: Dict[str, Any], vtt: str, lang: str = "") -> Dict[str, bytes]:
    cues = parse_cues(vtt)
    duration = float(video.get("duration_sec") or 0) or (max((c["end"] for c in cues), default=0.0))
    speakers = sorted({c["speaker"] for c in cues if c["speaker"]})

    # merge neighbouring cues of one speaker into one timeline line
    lines: List[str] = []
    cur = None
    for c in cues:
        if cur and cur["speaker"] == c["speaker"] and c["start"] - cur["end"] < 2.0 and len(cur["text"]) < 400:
            cur["text"] += " " + c["text"]
            cur["end"] = c["end"]
        else:
            if cur:
                lines.append(cur)
            cur = dict(c)
    if cur:
        lines.append(cur)
    tl = "\n".join("[%s] %s%s" % (fmt_tc(c["start"]), (c["speaker"] + ": ") if c["speaker"] else "", c["text"]) for c in lines)

    summary = [
        "# %s" % (video.get("title") or video.get("video_id")),
        "",
        "(Prototype description built automatically from the captions; no visual analysis and no real summary yet.)",
        "",
        "Video description by the author: %s" % ((video.get("description") or "").strip() or "(none)"),
        "Duration: %s. Speech segments: %d. Speakers: %s." % (
            fmt_tc(duration), len(lines), ", ".join(speakers) if speakers else "not labelled"),
        "The full timecoded transcript is in timeline.md.",
    ]
    manifest = {
        "schema": 1, "status": "ready", "video_id": video.get("video_id"), "title": video.get("title") or "",
        "duration_sec": duration, "lang": lang or "", "generator": "captions-prototype",
    }
    return {
        "summary.md": "\n".join(summary).encode("utf-8"),
        "timeline.md": tl.encode("utf-8"),
        "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),  # written last
    }


async def write_demo_description(storage, storage_rel: str, video: Dict[str, Any]) -> Dict[str, Any]:
    cap = os.path.join(storage_rel.strip("/"), "captions", "captions.vtt")
    if not await _aw(storage.exists(cap)):
        raise client.YTDescError("no_captions", "generate captions first", 409)
    vtt = (await _read_all(storage, cap)).decode("utf-8", "replace")
    files = build_demo_files(video, vtt, str(video.get("captions_lang") or ""))
    base = desc_rel(storage_rel)
    await _aw(storage.mkdirs(base, exist_ok=True))
    for name in ("summary.md", "timeline.md", "manifest.json"):   # manifest.json last: it marks the folder as ready
        await _write_bytes(storage, os.path.join(base, name), files[name])
    return {"files": list(files), "duration_sec": json.loads(files["manifest.json"])["duration_sec"]}


# ------------------------------------------------------------------ real generator (done by the service)

_NAME_OK = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,100}(/[A-Za-z0-9_][A-Za-z0-9_.\-]{0,100}){0,3}$")
_EXT_OK = {".md", ".txt", ".vtt", ".json"}
_MAX_UNPACK_FILES = 200
_MAX_UNPACK_BYTES = 40 * 1024 * 1024


def _safe_zip_members(z: zipfile.ZipFile) -> List[zipfile.ZipInfo]:
    members = [i for i in z.infolist() if not i.is_dir()]
    if len(members) > _MAX_UNPACK_FILES or sum(i.file_size for i in members) > _MAX_UNPACK_BYTES:
        raise client.YTDescError("bad_result", "generated description is too big", 502)
    for i in members:
        n = i.filename
        if not _NAME_OK.match(n) or ".." in n or os.path.splitext(n)[1].lower() not in _EXT_OK:
            raise client.YTDescError("bad_result", "unexpected file in the generated description: %r" % n[:80], 502)
    return members


async def unpack_result(storage, storage_rel: str, zdata: bytes) -> List[str]:
    """Unpacks the zip received from the service into description/ (manifest.json is written last)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(zdata))
    except zipfile.BadZipFile:
        raise client.YTDescError("bad_result", "the service returned a broken archive", 502)
    members = _safe_zip_members(z)
    names = [i.filename for i in members]
    if "manifest.json" not in names:
        raise client.YTDescError("bad_result", "no manifest.json in the generated description", 502)
    try:
        mf = json.loads(z.read("manifest.json").decode("utf-8"))
    except Exception:
        raise client.YTDescError("bad_result", "manifest.json is not valid", 502)
    if not isinstance(mf, dict) or mf.get("status") != "ready":
        raise client.YTDescError("bad_result", "generated description is not marked ready", 502)
    base = desc_rel(storage_rel)
    await _aw(storage.mkdirs(base, exist_ok=True))
    for n in sorted(names, key=lambda x: (x == "manifest.json", x)):
        if "/" in n:
            await _aw(storage.mkdirs(os.path.join(base, os.path.dirname(n)), exist_ok=True))
        await _write_bytes(storage, os.path.join(base, n), z.read(n))
    return names


async def generate(storage, storage_rel: str, video: Dict[str, Any], model: str = "") -> AsyncIterator[Dict[str, Any]]:
    """
    Yields progress events (dicts) and a final {"type":"done"} / {"type":"error"}.
    Inputs are prepared HERE (the engine is the primary side): today captions/captions.vtt.
    """
    cap = os.path.join(storage_rel.strip("/"), "captions", "captions.vtt")
    # no captions yet: the engine makes them first (the request waits), then goes on
    from services.ytdesc import ytdesc_captions_srv as captions_srv   # heavy imports (DB, ytcms) only when needed
    async for ev in captions_srv.ensure_captions(storage, storage_rel, video):
        if ev["type"] == "error":
            yield ev
            return
        if ev["type"] == "progress":
            yield ev
    if not await _aw(storage.exists(cap)):
        yield {"type": "error", "code": "no_captions", "message": "subtitles are not available"}
        return
    vtt = await _read_all(storage, cap)
    yield {"type": "progress", "stage": "inputs", "done": 1, "total": 1, "message": "transcript %d bytes" % len(vtt)}
    zbuf = bytearray()
    got_done = False
    async for ev in client.generate_description(
            str(video.get("video_id") or ""), str(video.get("title") or ""), str(video.get("description") or ""),
            str(video.get("captions_lang") or ""), float(video.get("duration_sec") or 0),
            [("transcript.vtt", vtt)], model):
        t = ev["type"]
        if t == "chunk":
            zbuf += ev["data"]
            if len(zbuf) > _MAX_UNPACK_BYTES:
                yield {"type": "error", "code": "bad_result", "message": "generated description is too big"}
                return
        elif t == "done":
            got_done = True
            try:
                names = await unpack_result(storage, storage_rel, bytes(zbuf))
            except client.YTDescError as e:
                yield {"type": "error", "code": e.code, "message": e.message}
                return
            yield {"type": "done", "files": names, "windows": ev.get("windows"), "model": ev.get("model"),
                   "seconds": ev.get("seconds")}
        else:
            yield ev
            if t == "error":
                return
    if not got_done:
        yield {"type": "error", "code": "interrupted", "message": "the service closed the stream before the end"}
