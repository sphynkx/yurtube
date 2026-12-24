from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from typing import Any, AsyncIterator, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Request, UploadFile, File
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask
from fastapi.templating import Jinja2Templates

from config.config import settings
from db import get_conn, release_conn
from db.ytdesc.ytdesc_db import get_video_for_ask
from services.ytdesc import claude_chat_srv as claude
from services.ytdesc import claude_local_srv as local
from services.ytdesc import ytdesc_client_srv as ytd
from services.ytdesc import ytdesc_desc_srv as ydesc
from services.ytdesc import ytdesc_jobs_srv as yjobs
from services.ytstorage.base_srv import StorageClient
from utils.csrf_ut import extract_supplied_token, read_cookie_token, validate_csrf
from utils.security_ut import get_current_user

log = logging.getLogger("ytdesc.rout")

router = APIRouter(tags=["ytdesc"])
templates = Jinja2Templates(directory="templates")
templates.env.globals["sitename"] = settings.SITENAME

_MAX_TEXT = 8000
_CHUNK = 256 * 1024


# ------------------------------------------------------------------ helpers

def _err(code: str, message: str, http: int) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "message": message}, status_code=http, headers={"Cache-Control": "no-store"})


def _ytd_err(e: ytd.YTDescError) -> JSONResponse:
    return _err(e.code, e.message, e.http)


async def _csrf_ok(request: Request) -> bool:
    return validate_csrf(read_cookie_token(request, settings), await extract_supplied_token(request))


def _can_view(video: Optional[Dict[str, Any]], user_uid: str) -> bool:
    """The same rights as for watching the video: owner always, others - public/unlisted and processed."""
    if not video:
        return False
    if str(video.get("author_uid")) == user_uid:
        return True
    return (str(video.get("status") or "").lower() in ("public", "unlisted")
            and str(video.get("processing_status") or "").lower() == "ready")


async def _load_video(video_id: str) -> Optional[Dict[str, Any]]:
    conn = await get_conn()
    try:
        return await get_video_for_ask(conn, video_id)
    finally:
        await release_conn(conn)


async def _ctx(request: Request, video_id: str):
    """-> (user, video, error_response). Checks login, feature switch and access to the video."""
    user = get_current_user(request)
    if not user:
        return None, None, _err("login_required", "please log in", 401)
    if not ytd.is_enabled():
        return user, None, _err("disabled", "Ask question is not configured on this server", 503)
    video = await _load_video(video_id)
    if not _can_view(video, user["user_uid"]):
        return user, None, _err("not_found", "video not found", 404)
    return user, video, None


async def _session_ctx(request: Request, session_id: str):
    """-> (user, session, video, error_response). The video of the session must still be viewable."""
    user = get_current_user(request)
    if not user:
        return None, None, None, _err("login_required", "please log in", 401)
    if not ytd.is_enabled():
        return user, None, None, _err("disabled", "Ask question is not configured on this server", 503)
    try:
        if local.is_local(session_id):          # a chat made while the service was unavailable (kept in memory)
            sess = local.get_session(user["user_uid"], session_id)
        else:
            sess = await ytd.get_session(user["user_uid"], session_id)
    except ytd.YTDescError as e:
        return user, None, None, _ytd_err(e)
    video = await _load_video(sess["video_id"])
    if not _can_view(video, user["user_uid"]):
        return user, None, None, _err("not_found", "video not found", 404)
    return user, sess, video, None


# ------------------------------------------------------------------ page

@router.get("/ask", response_class=HTMLResponse)
async def ask_page(request: Request, v: str = "") -> Any:
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)
    video = await _load_video(v) if v else None
    if not _can_view(video, user["user_uid"]):
        return HTMLResponse("Video not found", status_code=404)
    return templates.TemplateResponse(
        "ask.html",
        {
            "request": request,
            "current_user": user,
            "video_id": v,
            "video_title": video.get("title") or v,
            "is_owner": str(video.get("author_uid")) == user["user_uid"],
            "csrf_token": read_cookie_token(request, settings),
            "csrf_cookie_name": getattr(settings, "CSRF_COOKIE_NAME", "yt_csrf"),
            "brand_logo_url": settings.BRAND_LOGO_URL,
            "brand_tagline": settings.BRAND_TAGLINE,
            "favicon_url": settings.FAVICON_URL,
            "apple_touch_icon_url": settings.APPLE_TOUCH_ICON_URL,
            "static_version": request.app.state.static_version,
        },
        headers={"Cache-Control": "no-store"},
    )


# ------------------------------------------------------------------ state / sessions

@router.get("/ask/api/available")
async def ask_available(request: Request, v: str = "") -> Any:
    """Fast check for the "Ask" button of the watch page: only the manifest in the storage is read, the ytdesc service
    is not called (it can be slow or far away). The full state (models, chats) is /ask/api/state."""
    user, video, err = await _ctx(request, v)
    if err:
        return err
    storage: StorageClient = request.app.state.storage
    ready = False
    try:
        manifest = await ydesc.read_manifest(storage, video["storage_path"])
        ready = bool(manifest and manifest.get("status") == "ready")
    except Exception:
        ready = False
    return JSONResponse({"ok": True, "video_id": v, "ready": ready}, headers={"Cache-Control": "no-store"})


@router.get("/ask/api/state")
async def ask_state(request: Request, v: str = "") -> Any:
    user, video, err = await _ctx(request, v)
    if err:
        return err
    storage: StorageClient = request.app.state.storage
    rel = video["storage_path"]
    out: Dict[str, Any] = {"ok": True, "video_id": v, "is_owner": str(video.get("author_uid")) == user["user_uid"]}
    down = await local.is_active()      # Claude is configured and the service does not answer: the reduced chat (see claude_local_srv)
    try:
        manifest = await ydesc.read_manifest(storage, rel)
        out["description"] = {"present": manifest is not None, "ready": bool(manifest and manifest.get("status") == "ready"),
                              "generator": (manifest or {}).get("generator", "")}
        out["can_make_demo"] = bool(out["is_owner"]) and await storage.exists(f"{rel.strip('/')}/captions/captions.vtt")
        # captions are generated automatically if they are missing, so only the owner and a processed video are needed
        out["can_describe"] = bool(out["is_owner"]) and video.get("processing_status") == "ready" and not down
        if out["is_owner"] and not down:
            try:
                pv = yjobs.prep_view(v)
                if pv and pv["state"] == "running":
                    out["job"] = {k: pv[k] for k in ("job_id", "state", "stage", "percent", "done", "total", "message", "queue_ahead")}
                jobs = [j for j in await ytd.list_jobs(v) if j["state"] in ("queued", "running")]
                if jobs and "job" not in out:
                    out["job"] = {k: jobs[-1][k] for k in ("job_id", "state", "stage", "percent", "done", "total", "message", "queue_ahead")}
            except Exception:
                pass
        if out["description"]["ready"]:
            if down:
                out["models"], out["sessions"], out["service_down"] = local.models(), [], True
            else:
                try:
                    models_raw, sessions = await asyncio.gather(ytd.list_models(), ytd.list_sessions(user["user_uid"], v))
                    out["models"] = claude.filter_models(models_raw)
                    out["sessions"] = sessions
                except ytd.YTDescError as e:
                    if not (local.is_unreachable(e) and claude.configured()):       # the service went away just now
                        raise
                    out["models"], out["sessions"], out["service_down"] = local.models(), [], True
    except ytd.YTDescError as e:
        return _ytd_err(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/ask/api/describe")
async def ask_describe(request: Request) -> Any:
    """
    Owner starts (or restarts) the generation of the description. Returns at once: the preparation (including the wait for
    the subtitles) goes on in the background, the progress is in /ask/api/describe/status.
    """
    if not await _csrf_ok(request):
        return _err("csrf", "csrf token is invalid", 403)
    body = await request.json()
    v = str(body.get("v") or "")
    user, video, err = await _ctx(request, v)
    if err:
        return err
    if str(video.get("author_uid")) != user["user_uid"]:
        return _err("forbidden", "only the owner can do it", 403)
    if not ytd.is_enabled():
        return _err("disabled", "Ask question is not configured on this server", 503)
    busy = _err("busy", "the description of this video is being generated right now", 409)
    if yjobs.prep_active(v):
        return busy
    try:
        if any(j["state"] in ("queued", "running") for j in await ytd.list_jobs(v)):
            return busy
    except ytd.YTDescError as e:
        return _ytd_err(e)
    model = str(body.get("model") or "")
    if not await yjobs.begin(request.app.state.storage, video, model):
        return busy
    return JSONResponse({"ok": True, "started": True}, headers={"Cache-Control": "no-store"})


@router.get("/ask/api/describe/status")
async def ask_describe_status(request: Request, v: str = "") -> Any:
    user, video, err = await _ctx(request, v)
    if err:
        return err
    if str(video.get("author_uid")) != user["user_uid"]:
        return _err("forbidden", "only the owner can do it", 403)
    try:
        st = await yjobs.status_for_video(request.app.state.storage, v)
    except ytd.YTDescError as e:
        return _ytd_err(e)
    return JSONResponse({"ok": True, **st}, headers={"Cache-Control": "no-store"})


@router.post("/ask/api/describe/cancel")
async def ask_describe_cancel(request: Request) -> Any:
    if not await _csrf_ok(request):
        return _err("csrf", "csrf token is invalid", 403)
    body = await request.json()
    v = str(body.get("v") or "")
    user, video, err = await _ctx(request, v)
    if err:
        return err
    if str(video.get("author_uid")) != user["user_uid"]:
        return _err("forbidden", "only the owner can do it", 403)
    try:
        yjobs.cancel_prep(v)       # waiting for the subtitles / preparation (the subtitles job itself goes on)
        for j in await ytd.list_jobs(v):
            if j["state"] in ("queued", "running"):
                await ytd.cancel_job(j["server"], j["job_id"])
    except ytd.YTDescError as e:
        return _ytd_err(e)
    return {"ok": True}


@router.post("/ask/api/demo")
async def ask_make_demo(request: Request) -> Any:
    """PROTOTYPE: owner builds a simple description from the captions."""
    if not await _csrf_ok(request):
        return _err("csrf", "csrf token is invalid", 403)
    body = await request.json()
    user, video, err = await _ctx(request, str(body.get("v") or ""))
    if err:
        return err
    if str(video.get("author_uid")) != user["user_uid"]:
        return _err("forbidden", "only the owner can do it", 403)
    try:
        res = await ydesc.write_demo_description(request.app.state.storage, video["storage_path"], video)
    except ytd.YTDescError as e:
        return _ytd_err(e)
    return {"ok": True, **res}


@router.post("/ask/api/sessions")
async def ask_create_session(request: Request) -> Any:
    if not await _csrf_ok(request):
        return _err("csrf", "csrf token is invalid", 403)
    body = await request.json()
    v = str(body.get("v") or "")
    user, video, err = await _ctx(request, v)
    if err:
        return err
    if claude.handles(str(body.get("model") or "")) and not claude.configured():
        return _err("disabled", "Claude is not configured on this site", 503)
    storage = request.app.state.storage
    title = str(body.get("title") or "")

    async def _reduced():       # the service does not answer: a chat kept in memory, answered by Claude
        if not await ydesc.is_ready(storage, video["storage_path"]):
            return _err("not_ready", "description is not ready", 409)
        return {"ok": True, "session": local.create(user["user_uid"], v, title)}

    if await local.is_active():
        return await _reduced()
    try:
        h = await ydesc.ensure_uploaded(storage, video["storage_path"], v)
        sess = await ytd.create_session(user["user_uid"], v, h, str(body.get("model") or ""), title)
    except ytd.YTDescError as e:
        if local.is_unreachable(e) and claude.configured():
            return await _reduced()
        return _ytd_err(e)
    return {"ok": True, "session": sess}


@router.get("/ask/api/sessions/{session_id}/history")
async def ask_history(request: Request, session_id: str) -> Any:
    user, sess, video, err = await _session_ctx(request, session_id)
    if err:
        return err
    try:
        msgs = local.history(user["user_uid"], session_id) if local.is_local(session_id) else await ytd.get_history(user["user_uid"], session_id)
    except ytd.YTDescError as e:
        return _ytd_err(e)
    return JSONResponse({"ok": True, "session": sess, "messages": msgs}, headers={"Cache-Control": "no-store"})


@router.post("/ask/api/sessions/{session_id}/delete")
async def ask_delete_session(request: Request, session_id: str) -> Any:
    if not await _csrf_ok(request):
        return _err("csrf", "csrf token is invalid", 403)
    user = get_current_user(request)
    if not user:
        return _err("login_required", "please log in", 401)
    try:
        n = local.delete(user["user_uid"], session_id) if local.is_local(session_id) else await ytd.delete_session(user["user_uid"], session_id)
    except ytd.YTDescError as e:
        return _ytd_err(e)
    return {"ok": True, "deleted": n}


# ------------------------------------------------------------------ chat (NDJSON stream)

@router.post("/ask/api/sessions/{session_id}/send")
async def ask_send(request: Request, session_id: str) -> Any:
    if not await _csrf_ok(request):
        return _err("csrf", "csrf token is invalid", 403)
    user, sess, video, err = await _session_ctx(request, session_id)
    if err:
        return err
    body = await request.json()
    text = str(body.get("text") or "").strip()
    file_ids = [str(x) for x in (body.get("file_ids") or []) if str(x)]
    if not text and not file_ids:
        return _err("invalid", "empty message", 400)
    if len(text) > _MAX_TEXT:
        return _err("limit", "message is too long", 400)

    if local.is_local(session_id):
        def source(uid, sid, txt, fids):
            return local.send(request.app.state.storage, video, uid, sid, txt)
    else:
        source = (claude.send if claude.handles(sess.get("model", "")) else ytd.send_message)

    async def gen() -> AsyncIterator[bytes]:
        async for ev in source(user["user_uid"], session_id, text, file_ids):
            yield (json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8")

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ files / export


async def _collect(it) -> Any:
    """
    Reads the whole ("data", bytes) stream of a gRPC download into a temp file INSIDE the request task and
    returns (path, size). Errors of the remote service are raised here, so the browser gets a normal error
    response instead of a silently truncated download.
    """
    fd, path = tempfile.mkstemp(prefix="ytdesc_dl_")
    size = 0
    try:
        with os.fdopen(fd, "wb") as f:
            async for k, d in it:
                if k == "data":
                    f.write(d)
                    size += len(d)
    except Exception:
        _rm(path)
        raise
    return path, size


def _rm(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _download(path: str, media_type: str, name: str, extra: Optional[Dict[str, str]] = None) -> FileResponse:
    headers = {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name), "Cache-Control": "private, no-store"}
    headers.update(extra or {})
    return FileResponse(path, media_type=media_type, headers=headers, background=BackgroundTask(_rm, path))


@router.post("/ask/api/sessions/{session_id}/files")
async def ask_put_file(request: Request, session_id: str, file: UploadFile = File(...)) -> Any:
    if not await _csrf_ok(request):
        return _err("csrf", "csrf token is invalid", 403)
    user, sess, video, err = await _session_ctx(request, session_id)
    if err:
        return err

    async def chunks() -> AsyncIterator[bytes]:
        while True:
            b = await file.read(_CHUNK)
            if not b:
                break
            yield b

    try:
        info = await ytd.put_file(user["user_uid"], session_id, file.filename or "file", file.content_type or "", chunks())
    except ytd.YTDescError as e:
        return _ytd_err(e)
    return {"ok": True, "file": info}


@router.get("/ask/api/sessions/{session_id}/files/{file_id}")
async def ask_get_file(request: Request, session_id: str, file_id: str) -> Any:
    user, sess, video, err = await _session_ctx(request, session_id)
    if err:
        return err
    it = ytd.get_file(user["user_uid"], session_id, file_id).__aiter__()
    try:
        kind, info = await it.__anext__()
    except ytd.YTDescError as e:
        return _ytd_err(e)
    except StopAsyncIteration:
        return _err("not_found", "file not found", 404)

    try:
        path, size = await _collect(it)
    except ytd.YTDescError as e:
        return _ytd_err(e)
    except Exception:
        log.exception("file download failed: session=%s file=%s", session_id, file_id)
        return _err("download_failed", "download failed", 502)

    name = info.get("name") or "file"
    ctype = info.get("content_type") or "application/octet-stream"
    # never render user content inline in our origin: always a download
    return _download(path, ctype, name, {"X-Content-Type-Options": "nosniff"})


@router.get("/ask/api/sessions/{session_id}/export")
async def ask_export(request: Request, session_id: str) -> Any:
    user, sess, video, err = await _session_ctx(request, session_id)
    if err:
        return err
    it = ytd.export_session(user["user_uid"], session_id).__aiter__()
    try:
        kind, name = await it.__anext__()
    except ytd.YTDescError as e:
        return _ytd_err(e)
    except StopAsyncIteration:
        return _err("not_found", "session not found", 404)

    try:
        path, size = await _collect(it)
    except ytd.YTDescError as e:
        return _ytd_err(e)
    except Exception:
        log.exception("export failed: session=%s", session_id)
        return _err("export_failed", "export failed", 502)
    log.info("export session=%s: %d bytes", session_id, size)
    return _download(path, "application/zip", str(name))
