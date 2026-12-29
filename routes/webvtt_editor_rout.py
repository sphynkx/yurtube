import os
import re
import json
import hashlib
import time
import asyncio
import logging
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Request, Form, HTTPException, Query
from fastapi.responses import RedirectResponse, HTMLResponse, Response, JSONResponse

from config.config import settings
from utils.security_ut import get_current_user
from db import get_conn, release_conn
from db.videos_db import get_owned_video
from db.assets_db import get_thumbs_vtt_asset
from utils.url_ut import build_storage_url

# --- Storage abstraction ---
from services.ytstorage.base_srv import StorageClient

router = APIRouter(tags=["webvtt"])
log = logging.getLogger("webvtt.editor")

# video_id -> {"job_id", "server", "rel_vtt", "ts"}: the last normalization job started from the editor
_NORM_JOBS: Dict[str, Dict[str, Any]] = {}
_NORM_TTL_SEC = 6 * 3600

# the same for "Correct terms" (glossary correction by ytcms)
_GLOS_JOBS: Dict[str, Dict[str, Any]] = {}


async def _job_is_running(jobs: Dict[str, Dict[str, Any]], video_id: str) -> bool:
    """Is there a queued / running ytcms job of the given kind for the video (asked on the server)."""
    from services.ytcms.ytcms_client_srv import get_status as ytcms_get_status

    prev = jobs.get(video_id)
    if not prev or prev.get("finished") or time.time() - float(prev.get("ts", 0)) >= _NORM_TTL_SEC:
        return False
    try:
        st = await asyncio.to_thread(ytcms_get_status, job_id=prev["job_id"], server_addr=prev["server"])
        return st.State.Name(st.state).lower() in ("queued", "running")
    except Exception:
        return False

_VTT_NAME_RE = re.compile(r'^[A-Za-z0-9_\-./]+\.vtt$')


def _is_vtt_file(filename: str) -> bool:
    if not filename:
        return False
    if not filename.lower().endswith(".vtt"):
        return False
    return bool(_VTT_NAME_RE.match(filename))


async def _ensure_owned_storage_rel(request: Request, video_id: str) -> Optional[str]:
    user = get_current_user(request)
    if not user:
        return None
    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return None
        storage_rel = (owned.get("storage_path") or "").strip().rstrip("/")
        return storage_rel or None
    finally:
        await release_conn(conn)


def _safe_join_rel(storage_rel: str, rel_path: str) -> str:
    """
    Safely generates a relative path within storage_rel (without escaping above).
    Returns the normalized relative path "<storage_rel>/<...>".
    """
    base = storage_rel.strip().strip("/")

    # Normaloize rel path
    p = (rel_path or "").strip()
    p = p.lstrip("/")  # permit abs
    joined = os.path.normpath(os.path.join(base, p))

    base_norm = os.path.normpath(base)
    if not (joined == base_norm or joined.startswith(base_norm + os.sep)):
        raise HTTPException(status_code=400, detail="invalid_path")

    return joined


async def _storage_read_text(storage: StorageClient, rel: str, encoding: str = "utf-8") -> str:
    """
    Reads text file from storage (local/remote).
    """
    reader_ctx = storage.open_reader(rel)
    if hasattr(reader_ctx, "__await__"):
        reader_ctx = await reader_ctx

    # Try to get whole file
    data = bytearray()
    try:
        if hasattr(reader_ctx, "__aiter__") or hasattr(reader_ctx, "__anext__"):
            async for chunk in reader_ctx:
                if chunk:
                    data.extend(chunk)
        else:
            for chunk in reader_ctx:
                if chunk:
                    data.extend(chunk)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="vtt_not_found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"read_failed: {e}")

    try:
        return data.decode(encoding, errors="replace")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"decode_failed: {e}")


async def _storage_read_bytes(storage: StorageClient, rel: str) -> bytes:
    reader_ctx = storage.open_reader(rel)
    if hasattr(reader_ctx, "__await__"):
        reader_ctx = await reader_ctx

    buf = bytearray()
    try:
        if hasattr(reader_ctx, "__aiter__") or hasattr(reader_ctx, "__anext__"):
            async for chunk in reader_ctx:
                if chunk:
                    buf.extend(chunk)
        else:
            for chunk in reader_ctx:
                if chunk:
                    buf.extend(chunk)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="vtt_not_found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"read_failed: {e}")

    return bytes(buf)


async def _storage_write_text(storage: StorageClient, rel: str, content: str, encoding: str = "utf-8") -> None:
    dir_rel = os.path.dirname(rel)
    if dir_rel:
        mkdirs_res = storage.mkdirs(dir_rel, exist_ok=True)
        if hasattr(mkdirs_res, "__await__"):
            await mkdirs_res

    w = storage.open_writer(rel, overwrite=True)
    if hasattr(w, "__await__"):
        w = await w

    data = content.encode(encoding)

    if hasattr(w, "__aenter__"):
        async with w as f:
            wr = f.write(data)
            if hasattr(wr, "__await__"):
                await wr
    else:
        with w as f:
            f.write(data)


def _text_hash(text: str) -> str:
    """Short hash of the text of a file as it is served to the editor (to notice a stale editor page)."""
    return hashlib.sha1((text or "").replace("\r\n", "\n").encode("utf-8", "replace")).hexdigest()[:16]


async def _is_stale(storage: StorageClient, rel_path: str, base: Optional[str]) -> bool:
    """
    True when the editor page was loaded from an OLDER version of the file than the one stored now (another tab, a job
    that finished, a page restored by the browser): writing its text would silently throw away the newer text.
    Pages without "base" (old ones) and an unreadable file are not blocked.
    """
    base = (base or "").strip()
    if not base:
        return False
    try:
        cur = await _storage_read_text(storage, rel_path, encoding="utf-8")
    except Exception:
        return False
    return _text_hash(cur) != base


@router.get("/manage/video/{video_id}/vtt/edit")
async def webvtt_edit(
    request: Request,
    video_id: str,
    rel_vtt: str,
    t: int = Query(0),
) -> HTMLResponse:
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        raise HTTPException(status_code=401, detail="login_required_or_not_owner")

    if not _is_vtt_file(rel_vtt):
        raise HTTPException(status_code=400, detail="invalid_vtt_name")

    storage_client: StorageClient = request.app.state.storage

    # Safely build rel path in storage_rel
    rel_path = _safe_join_rel(storage_rel, rel_vtt)

    # Read file from storage (local/remote)
    content = await _storage_read_text(storage_client, rel_path, encoding="utf-8")

    # video src (original.webm) — give the URL w/o checking local file
    original_rel = os.path.join(storage_rel, "original.webm")
    video_src_url = build_storage_url(original_rel)

    # sprites vtt for thumbnails preview (if any)
    conn = await get_conn()
    try:
        sprites_vtt_rel = await get_thumbs_vtt_asset(conn, video_id)
    finally:
        await release_conn(conn)
    sprites_vtt_url = build_storage_url(sprites_vtt_rel) if sprites_vtt_rel else None

    # current captions track for player
    subtitles: List[Dict[str, str]] = []
    if rel_vtt:
        base = os.path.basename(rel_vtt)
        lang_guess = "auto"
        name_no_ext = base.rsplit(".", 1)[0]
        parts = name_no_ext.split("_")
        if parts and len(parts[-1]) in (2, 3):
            lang_guess = parts[-1]
        subtitles.append({
            "label": "Captions",
            "lang": lang_guess,
            "src": f"/manage/video/{video_id}/vtt/download?rel_vtt={rel_vtt}",
            "default": True,
        })

    player_options = {"autoplay": False, "muted": False, "loop": False, "start": max(0, int(t or 0))}

    from fastapi.templating import Jinja2Templates
    templates = Jinja2Templates(directory="templates")
    return templates.TemplateResponse(
        "manage/webvtt_editor.html",
        {
            "request": request,
            "current_user": user,
            "video_id": video_id,
            "rel_vtt": rel_vtt,
            "content": content,
            "content_hash": _text_hash(content),
            "video_src_url": video_src_url,
            "subtitles": subtitles,
            "sprites_vtt_url": sprites_vtt_url,
            "player_options": player_options,
            "csrf_token": getattr(settings, "CSRF_TOKEN", ""),
            "brand_logo_url": settings.BRAND_LOGO_URL,
            "brand_tagline": settings.BRAND_TAGLINE,
            "favicon_url": settings.FAVICON_URL,
            "apple_touch_icon_url": settings.APPLE_TOUCH_ICON_URL,
            "player_name": settings.VIDEO_PLAYER,
            "storage_public_base_url": getattr(settings, "STORAGE_PUBLIC_BASE_URL", None),
        },
    )


@router.post("/manage/video/{video_id}/vtt/save")
async def webvtt_save(
    request: Request,
    video_id: str,
    rel_vtt: str = Form(...),
    content: str = Form(...),
    t: Optional[int] = Form(None),
    base: Optional[str] = Form(None),
    csrf_token: Optional[str] = Form(None),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        raise HTTPException(status_code=401, detail="login_required_or_not_owner")

    if not _is_vtt_file(rel_vtt):
        raise HTTPException(status_code=400, detail="invalid_vtt_name")

    if content is None:
        raise HTTPException(status_code=400, detail="empty_content")

    storage_client: StorageClient = request.app.state.storage
    rel_path = _safe_join_rel(storage_rel, rel_vtt)

    if await _is_stale(storage_client, rel_path, base):
        return HTMLResponse(
            "<p>Not saved: the file on the server is newer than the text in this editor page "
            "(another tab, a finished job, or a page restored by the browser). Your text is still in the editor: "
            "copy it first, then reload the page.</p><p><a href=\"javascript:history.back()\">Back to the editor</a></p>",
            status_code=409)

    # Write via StorageClient (fix for local/remote)
    await _storage_write_text(storage_client, rel_path, content, encoding="utf-8")

    suffix = f"&t={int(t)}" if t is not None else ""
    return RedirectResponse(
        url=f"/manage/video/{video_id}/vtt/edit?rel_vtt={rel_vtt}{suffix}",
        status_code=303,
    )


@router.get("/manage/video/{video_id}/vtt/download")
async def webvtt_download(request: Request, video_id: str, rel_vtt: str):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        raise HTTPException(status_code=401, detail="login_required_or_not_owner")

    if not _is_vtt_file(rel_vtt):
        raise HTTPException(status_code=400, detail="invalid_vtt_name")

    storage_client: StorageClient = request.app.state.storage
    rel_path = _safe_join_rel(storage_rel, rel_vtt)

    data = await _storage_read_bytes(storage_client, rel_path)

    headers = {
        "Content-Type": "text/vtt; charset=utf-8",
        "Content-Disposition": f'attachment; filename="{os.path.basename(rel_vtt)}"',
    }
    return Response(content=data, headers=headers)


# ---------------------------------------------------------------------------
# Normalization of hand-edited captions (done by ytcms, see submit_normalize_job)
# ---------------------------------------------------------------------------

@router.post("/manage/video/{video_id}/vtt/normalize")
async def webvtt_normalize(
    request: Request,
    video_id: str,
    rel_vtt: str = Form(...),
    content: str = Form(...),
    base: Optional[str] = Form(None),
    csrf_token: Optional[str] = Form(None),
):
    """Saves the text from the editor (as "Save" does) and starts the normalization job on it."""
    from services.ytcms.ytcms_client_srv import submit_normalize_job, get_status as ytcms_get_status

    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)
    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        return JSONResponse({"ok": False, "error": "not_owner"}, status_code=401)
    if not _is_vtt_file(rel_vtt):
        return JSONResponse({"ok": False, "error": "invalid_vtt_name"}, status_code=400)
    if not (content or "").lstrip("\ufeff").lstrip().startswith("WEBVTT"):
        return JSONResponse({"ok": False, "error": "not_a_webvtt_text"}, status_code=400)

    if await _job_is_running(_GLOS_JOBS, video_id):
        return JSONResponse({"ok": False, "error": "glossary_job_running"}, status_code=409)

    prev = _NORM_JOBS.get(video_id)
    if prev and time.time() - float(prev.get("ts", 0)) < _NORM_TTL_SEC and not prev.get("finished"):
        try:
            st = await asyncio.to_thread(ytcms_get_status, job_id=prev["job_id"], server_addr=prev["server"])
            if st.State.Name(st.state).lower() in ("queued", "running"):
                return JSONResponse({"ok": False, "error": "already_running"}, status_code=409)
        except Exception:
            pass

    storage_client: StorageClient = request.app.state.storage
    rel_path = _safe_join_rel(storage_rel, rel_vtt)
    if await _is_stale(storage_client, rel_path, base):
        return JSONResponse({"ok": False, "error": "stale_text"}, status_code=409)
    await _storage_write_text(storage_client, rel_path, content, encoding="utf-8")

    try:
        job_id, server = await asyncio.to_thread(
            submit_normalize_job, video_id=video_id, storage_rel=storage_rel, vtt_rel=rel_path)
    except Exception as e:
        log.exception("normalize submit failed: video=%s", video_id)
        return JSONResponse({"ok": False, "error": f"submit_failed: {str(e)[:200]}"}, status_code=502)
    _NORM_JOBS[video_id] = {"job_id": job_id, "server": server, "rel_vtt": rel_vtt, "rel_path": rel_path, "ts": time.time()}
    return {"ok": True, "state": "queued"}


@router.post("/manage/video/{video_id}/vtt/normalize/cancel")
async def webvtt_normalize_cancel(request: Request, video_id: str, csrf_token: Optional[str] = Form(None)):
    """Cancels the running / queued normalization. The text that was saved by "Normalize" stays as it is."""
    from services.ytcms.ytcms_client_srv import cancel_job

    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)
    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        return JSONResponse({"ok": False, "error": "not_owner"}, status_code=401)

    st = _NORM_JOBS.get(video_id)
    if not st or st.get("finished") or time.time() - float(st.get("ts", 0)) > _NORM_TTL_SEC:
        _NORM_JOBS.pop(video_id, None)
        return {"ok": True, "state": "idle"}          # nothing is running: the page is just unlocked
    try:
        ok, state = await asyncio.to_thread(cancel_job, job_id=st["job_id"], server_addr=st["server"])
    except Exception as e:
        log.exception("normalize cancel failed: video=%s", video_id)
        return JSONResponse({"ok": False, "error": f"cancel_failed: {str(e)[:200]}"}, status_code=502)
    if not ok and state in ("DONE", "ERROR", "CANCELED", "NOT_FOUND"):
        _NORM_JOBS.pop(video_id, None)               # it has ended (or is gone) already: free the editor
        return {"ok": True, "state": "idle"}
    if ok:
        st["canceled"] = True                        # the status shows "canceled" as soon as the server says so
    return {"ok": True, "state": "canceling" if state == "PROCESSING" else "canceled"}


@router.get("/manage/video/{video_id}/vtt/normalize/status")
async def webvtt_normalize_status(request: Request, video_id: str):
    from services.ytcms.ytcms_client_srv import get_status as ytcms_get_status

    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)
    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        return JSONResponse({"ok": False, "error": "not_owner"}, status_code=401)

    st = _NORM_JOBS.get(video_id)
    if not st or time.time() - float(st.get("ts", 0)) > _NORM_TTL_SEC:
        return {"ok": True, "active": False}
    if st.get("result"):
        return st["result"]
    try:
        js = await asyncio.to_thread(ytcms_get_status, job_id=st["job_id"], server_addr=st["server"])
        name = js.State.Name(js.state).lower()
        pct = int(js.percent) if isinstance(getattr(js, "percent", None), (int, float)) else -1
    except Exception as e:
        return {"ok": True, "active": True, "state": "unknown", "percent": -1, "message": str(e)[:200]}

    if name == "canceled":
        st["finished"] = True
        _NORM_JOBS.pop(video_id, None)
        return {"ok": True, "active": True, "state": "canceled", "percent": -1}
    if name == "failed":
        st["finished"] = True
        st["result"] = {"ok": True, "active": True, "state": "failed", "percent": -1,
                        "message": getattr(js, "message", "") or "job failed"}
        return st["result"]
    if name != "done":
        state = "running" if name == "running" else "queued"
        if st.get("canceled"):
            state = "canceling"
        return {"ok": True, "active": True, "state": state, "percent": pct}

    report: Dict[str, Any] = {}
    try:
        stem = st["rel_path"][:-4]
        raw = await _storage_read_text(request.app.state.storage, f"{stem}.normalize.json")
        report = (json.loads(raw) or {}).get("normalize") or {}
    except Exception:
        report = {}
    st["finished"] = True
    st["result"] = {"ok": True, "active": True, "state": "done", "percent": 100, "report": report}
    return st["result"]



# ---------------------------------------------------------------------------------------------------------------------
# "Correct terms": the glossary of the ytcms server (text only)
# ---------------------------------------------------------------------------------------------------------------------
@router.post("/manage/video/{video_id}/vtt/glossary")
async def webvtt_glossary(
    request: Request,
    video_id: str,
    rel_vtt: str = Form(...),
    content: str = Form(...),
    base: Optional[str] = Form(None),
    csrf_token: Optional[str] = Form(None),
):
    """Saves the text from the editor (as "Save" does) and starts the glossary correction on it."""
    from services.ytcms.ytcms_client_srv import submit_glossary_job

    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)
    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        return JSONResponse({"ok": False, "error": "not_owner"}, status_code=401)
    if not _is_vtt_file(rel_vtt):
        return JSONResponse({"ok": False, "error": "invalid_vtt_name"}, status_code=400)
    if not (content or "").lstrip("\ufeff").lstrip().startswith("WEBVTT"):
        return JSONResponse({"ok": False, "error": "not_a_webvtt_text"}, status_code=400)

    if await _job_is_running(_GLOS_JOBS, video_id):
        return JSONResponse({"ok": False, "error": "already_running"}, status_code=409)
    if await _job_is_running(_NORM_JOBS, video_id):
        return JSONResponse({"ok": False, "error": "normalize_job_running"}, status_code=409)

    title = ""
    conn = await get_conn()
    try:
        title = str(await conn.fetchval("SELECT title FROM videos WHERE video_id = $1", video_id) or "")
    except Exception:
        title = ""
    finally:
        await release_conn(conn)

    storage_client: StorageClient = request.app.state.storage
    rel_path = _safe_join_rel(storage_rel, rel_vtt)
    if await _is_stale(storage_client, rel_path, base):
        return JSONResponse({"ok": False, "error": "stale_text"}, status_code=409)
    await _storage_write_text(storage_client, rel_path, content, encoding="utf-8")

    try:
        job_id, server = await asyncio.to_thread(
            submit_glossary_job, video_id=video_id, storage_rel=storage_rel, vtt_rel=rel_path, title=title)
    except Exception as e:
        log.exception("glossary submit failed: video=%s", video_id)
        return JSONResponse({"ok": False, "error": f"submit_failed: {str(e)[:200]}"}, status_code=502)
    _GLOS_JOBS[video_id] = {"job_id": job_id, "server": server, "rel_vtt": rel_vtt, "rel_path": rel_path, "ts": time.time()}
    return {"ok": True, "state": "queued"}


@router.post("/manage/video/{video_id}/vtt/glossary/cancel")
async def webvtt_glossary_cancel(request: Request, video_id: str, csrf_token: Optional[str] = Form(None)):
    from services.ytcms.ytcms_client_srv import cancel_job

    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)
    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        return JSONResponse({"ok": False, "error": "not_owner"}, status_code=401)

    st = _GLOS_JOBS.get(video_id)
    if not st or st.get("finished") or time.time() - float(st.get("ts", 0)) > _NORM_TTL_SEC:
        _GLOS_JOBS.pop(video_id, None)
        return {"ok": True, "state": "idle"}
    try:
        ok, state = await asyncio.to_thread(cancel_job, job_id=st["job_id"], server_addr=st["server"])
    except Exception as e:
        log.exception("glossary cancel failed: video=%s", video_id)
        return JSONResponse({"ok": False, "error": f"cancel_failed: {str(e)[:200]}"}, status_code=502)
    if not ok and state in ("DONE", "ERROR", "CANCELED", "NOT_FOUND"):
        _GLOS_JOBS.pop(video_id, None)
        return {"ok": True, "state": "idle"}
    if ok:
        st["canceled"] = True
    return {"ok": True, "state": "canceling" if state == "PROCESSING" else "canceled"}


@router.get("/manage/video/{video_id}/vtt/glossary/status")
async def webvtt_glossary_status(request: Request, video_id: str):
    from services.ytcms.ytcms_client_srv import get_status as ytcms_get_status

    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)
    storage_rel = await _ensure_owned_storage_rel(request, video_id)
    if not storage_rel:
        return JSONResponse({"ok": False, "error": "not_owner"}, status_code=401)

    st = _GLOS_JOBS.get(video_id)
    if not st or time.time() - float(st.get("ts", 0)) > _NORM_TTL_SEC:
        return {"ok": True, "active": False}
    if st.get("result"):
        return st["result"]
    try:
        js = await asyncio.to_thread(ytcms_get_status, job_id=st["job_id"], server_addr=st["server"])
        name = js.State.Name(js.state).lower()
        pct = int(js.percent) if isinstance(getattr(js, "percent", None), (int, float)) else -1
    except Exception as e:
        return {"ok": True, "active": True, "state": "unknown", "percent": -1, "message": str(e)[:200]}

    if name == "canceled":
        st["finished"] = True
        _GLOS_JOBS.pop(video_id, None)
        return {"ok": True, "active": True, "state": "canceled", "percent": -1}
    if name == "failed":
        st["finished"] = True
        st["result"] = {"ok": True, "active": True, "state": "failed", "percent": -1,
                        "message": getattr(js, "message", "") or "job failed"}
        return st["result"]
    if name != "done":
        state = "running" if name == "running" else "queued"
        if st.get("canceled"):
            state = "canceling"
        return {"ok": True, "active": True, "state": state, "percent": pct}

    report: Dict[str, Any] = {}
    try:
        stem = st["rel_path"][:-4]
        raw = await _storage_read_text(request.app.state.storage, f"{stem}.glossary.json")
        report = (json.loads(raw) or {}).get("glossary") or {}
    except Exception:
        report = {}
    st["finished"] = True
    st["result"] = {"ok": True, "active": True, "state": "done", "percent": 100, "report": report}
    return st["result"]
