from __future__ import annotations
import os
import re
import json
import inspect
import asyncio
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request, HTTPException, Form, Query
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from config.config import settings
from db import get_conn, release_conn
from db.videos_db import get_owned_video
from utils.security_ut import get_current_user
from services.ytcms.speaker_propagate_srv import propagate_to_translations
from utils.ytcms.speaker_tags_ut import copy_speaker_tags, has_speaker_tags

from services.ytstorage.base_srv import StorageClient
from services.yttrans.yttrans_client_srv import (
    list_languages,
    pick_yttrans_server,
    submit_translate,
    get_status,
    get_partial_result,
    get_result,
)

from utils.yttrans.yttrans_ut import lang_display_name_en

router = APIRouter(tags=["yttrans"])
templates = Jinja2Templates(directory="templates")


def _csrf_cookie_name() -> str:
    return getattr(settings, "CSRF_COOKIE_NAME", "yt_csrf")


def _get_csrf_cookie(request: Request) -> str:
    return (request.cookies.get(_csrf_cookie_name()) or "").strip()


def _validate_csrf(request: Request, form_token: Optional[str]) -> bool:
    cookie_tok = _get_csrf_cookie(request)
    form_tok = (form_token or "").strip()
    if not cookie_tok or not form_tok:
        return False
    try:
        import secrets as _sec
        return _sec.compare_digest(cookie_tok, form_tok)
    except Exception:
        return False


async def _read_text(storage_client: StorageClient, rel_path: str, encoding: str = "utf-8") -> str:
    reader_ctx = storage_client.open_reader(rel_path)
    if inspect.isawaitable(reader_ctx):
        reader_ctx = await reader_ctx
    data = b""
    if hasattr(reader_ctx, "__aiter__") or hasattr(reader_ctx, "__anext__"):
        async for chunk in reader_ctx:
            if chunk:
                data += chunk
    else:
        for chunk in reader_ctx:
            if chunk:
                data += chunk
    try:
        return data.decode(encoding, "replace")
    except Exception:
        return data.decode("utf-8", "replace")


async def _write_bytes(storage_client: StorageClient, rel_path: str, data: bytes) -> None:
    w = storage_client.open_writer(rel_path, overwrite=True)
    if inspect.isawaitable(w):
        w = await w
    if hasattr(w, "__aenter__"):
        async with w as f:
            wr = f.write(data)
            if inspect.isawaitable(wr):
                await wr
    else:
        with w as f:
            f.write(data)


async def _touch_dir(storage_client: StorageClient, rel_dir: str) -> None:
    mk = storage_client.mkdirs(rel_dir, exist_ok=True)
    if inspect.isawaitable(mk):
        await mk


async def _read_translations_meta(storage_client: StorageClient, storage_rel: str) -> Dict[str, Any]:
    rel = os.path.join(storage_rel.rstrip("/"), "captions", "translations.meta.json")
    ex = storage_client.exists(rel)
    if inspect.isawaitable(ex):
        ex = await ex
    if not ex:
        return {
            "video_id": "",
            "source_lang": "",
            "default_lang": "",
            "langs": [],
            "engine": "",
            "updated_at": "",
            "format_version": 1,
            "job_id": "",
            "job_server": "",
            "job_state": "",
            "job_message": "",
            "job_result_fetched": False,
        }
    try:
        txt = await _read_text(storage_client, rel, encoding="utf-8")
        meta = json.loads(txt or "{}")
        if not isinstance(meta, dict):
            meta = {}
        meta.setdefault("video_id", "")
        meta.setdefault("source_lang", "")
        meta.setdefault("default_lang", "")
        meta.setdefault("langs", [])
        meta.setdefault("engine", "")
        meta.setdefault("updated_at", "")
        meta.setdefault("format_version", 1)
        meta.setdefault("job_id", "")
        meta.setdefault("job_server", "")
        meta.setdefault("job_state", "")
        meta.setdefault("job_message", "")
        meta.setdefault("job_result_fetched", False)
        return meta
    except Exception:
        return {
            "video_id": "",
            "source_lang": "",
            "default_lang": "",
            "langs": [],
            "engine": "",
            "updated_at": "",
            "format_version": 1,
            "job_id": "",
            "job_server": "",
            "job_state": "",
            "job_message": "",
            "job_result_fetched": False,
        }


_META_LOCKS: Dict[str, asyncio.Lock] = {}


def _meta_lock(video_id: str) -> asyncio.Lock:
    """One lock per video: meta is a read-modify-write file touched by several handlers and the bg worker."""
    lk = _META_LOCKS.get(video_id)
    if lk is None:
        lk = asyncio.Lock()
        _META_LOCKS[video_id] = lk
    return lk


async def _exists(storage_client: StorageClient, rel: str) -> bool:
    ex = storage_client.exists(rel)
    if inspect.isawaitable(ex):
        ex = await ex
    return bool(ex)


async def _remove_file(storage_client: StorageClient, rel: str) -> bool:
    """Remove a file and check that it is really gone. Returns True when the file does not exist afterwards."""
    try:
        if not await _exists(storage_client, rel):
            return True
    except Exception as e:
        print(f"[YTTRANS] exists check failed rel={rel}: {e}")
    try:
        rm = storage_client.remove(rel)
        if inspect.isawaitable(rm):
            await rm
    except Exception as e:
        print(f"[YTTRANS] remove failed rel={rel}: {e}")
    try:
        gone = not await _exists(storage_client, rel)
    except Exception:
        gone = False
    if not gone:
        print(f"[YTTRANS] file is still there after remove rel={rel}")
    return gone


async def _list_names(storage_client: StorageClient, rel_dir: str) -> List[str]:
    """File names of a directory. The remote backend returns {"entries": [...]}, local ones return a list."""
    if not hasattr(storage_client, "listdir"):
        return []
    items = storage_client.listdir(rel_dir)
    if inspect.isawaitable(items):
        items = await items
    if isinstance(items, dict):
        items = items.get("entries") or []
    names: List[str] = []
    for it in (items or []):
        if isinstance(it, str):
            n = it
        elif isinstance(it, dict):
            n = it.get("name") or it.get("rel_path") or it.get("key") or it.get("path") or ""
        else:
            n = getattr(it, "name", None) or getattr(it, "rel_path", None) or getattr(it, "key", None) or getattr(it, "path", None) or ""
        if n:
            names.append(str(n).split("/")[-1])
    return names


async def _write_translations_meta(storage_client: StorageClient, storage_rel: str, meta: Dict[str, Any]) -> None:
    rel = os.path.join(storage_rel.rstrip("/"), "captions", "translations.meta.json")
    await _touch_dir(storage_client, os.path.dirname(rel))
    payload = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    await _write_bytes(storage_client, rel, payload)


@router.get("/manage/video/{video_id}/translations", response_class=HTMLResponse)
async def video_translations_page(request: Request, video_id: str) -> Any:
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            raise HTTPException(status_code=404, detail="Video not found")

        storage_rel = owned["storage_path"].rstrip("/")
        storage_client: StorageClient = request.app.state.storage

        captions_rel = os.path.join(storage_rel, "captions", "captions.vtt")
        ex = storage_client.exists(captions_rel)
        if inspect.isawaitable(ex):
            has_captions = bool(await ex)
        else:
            has_captions = bool(ex)

        langs: List[str] = []
        default_src: str = "auto"
        meta: Dict[str, Any] = {}
        if has_captions:
            try:
                langs, default_src, meta = await list_languages()
                meta = dict(meta or {})
                # address of the server that answered, if the service does not advertise its own
                if not meta.get("host"):
                    try:
                        srv = await pick_yttrans_server()
                        meta["host"] = srv.host
                        meta["port"] = str(srv.port)
                    except Exception:
                        pass
            except Exception as e:
                langs = []
                default_src = "auto"
                meta = {"error": f"{e}"}

        trans_meta = await _read_translations_meta(storage_client, storage_rel)
        existing_langs: List[str] = []
        try:
            existing_langs = list(trans_meta.get("langs") or [])
        except Exception:
            existing_langs = []

        target_langs_view: List[Dict[str, str]] = []
        for code in (langs or []):
            c = (code or "").strip()
            if not c:
                continue
            target_langs_view.append({"code": c, "name": lang_display_name_en(c)})

        # Sort by display name
        target_langs_view.sort(key=lambda x: ((x.get("name") or "").lower(), (x.get("code") or "").lower()))

        # engines (translation models) the service offers: JSON string in meta
        engines: List[Dict[str, Any]] = []
        try:
            raw = json.loads(str((meta or {}).get("engines_json") or "[]"))
            if isinstance(raw, list):
                for e in raw:
                    if isinstance(e, dict) and str(e.get("id") or "").strip():
                        engines.append(e)
        except Exception:
            engines = []

        csrf_token = _get_csrf_cookie(request)
        return templates.TemplateResponse(
            "manage/video_translations.html",
            {
                "request": request,
                "current_user": user,
                "video_id": video_id,
                "has_captions": has_captions,
                "target_langs": target_langs_view,
                "default_source_lang": default_src,
                "yttrans_meta": meta,
                "yttrans_engines": engines,
                "trans_meta": trans_meta,
                "existing_langs": existing_langs,
                "csrf_token": csrf_token,
                "brand_logo_url": settings.BRAND_LOGO_URL,
                "brand_tagline": settings.BRAND_TAGLINE,
                "favicon_url": settings.FAVICON_URL,
                "apple_touch_icon_url": settings.APPLE_TOUCH_ICON_URL,
                "storage_public_base_url": getattr(settings, "STORAGE_PUBLIC_BASE_URL", None),
            },
            headers={"Cache-Control": "no-store"},
        )
    finally:
        await release_conn(conn)


async def _follow_job(storage_client: StorageClient, video_id: str, storage_rel: str, job_id: str, job_server: str,
                      target_langs: Optional[List[str]] = None) -> None:
    """Waits for the engine job, then fetches the result once and stores the VTT files. Runs as a background task."""
    print(f"[YTTRANS] job queued video_id={video_id} job_id={job_id} server={job_server} langs={target_langs or '?'}")
    try:
        pr: Dict[str, Any] = {"state": "running", "percent": -1, "message": "", "ready_langs": [], "total_langs": 0}

        # Poll partial until DONE/FAILED (a long video on a CPU model takes hours, not minutes)
        import time as _time
        deadline = _time.monotonic() + 12 * 3600
        while _time.monotonic() < deadline:
            pr = await get_partial_result(job_id, server=job_server)

            # Persist last known status (used by UI). If the meta no longer points to this job
            # (Reset all, or a newer job was started), this worker is obsolete: stop without writing anything.
            try:
                async with _meta_lock(video_id):
                    trans_meta2 = await _read_translations_meta(storage_client, storage_rel)
                    if (trans_meta2.get("job_id") or "") != job_id:
                        print(f"[YTTRANS] job superseded (stop) video_id={video_id} job_id={job_id}")
                        return
                    trans_meta2["job_server"] = job_server
                    trans_meta2["job_state"] = pr.get("state") or trans_meta2.get("job_state") or ""
                    trans_meta2["job_message"] = pr.get("message") or trans_meta2.get("job_message") or ""
                    import time
                    trans_meta2["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    await _write_translations_meta(storage_client, storage_rel, trans_meta2)
            except Exception as e:
                print(f"[YTTRANS] meta status write failed video_id={video_id}: {e}")

            st = (pr.get("state") or "").lower()
            if st in ("done", "failed"):
                break

            await asyncio.sleep(2.0)

        if (pr.get("state") or "").lower() != "done":
            print(f"[YTTRANS] job failed video_id={video_id} job_id={job_id} server={job_server} msg={pr.get('message')}")
            return

        # DONE: fetch VTT exactly once (one-shot contract)
        trans_meta3 = await _read_translations_meta(storage_client, storage_rel)
        if (trans_meta3.get("job_id") or "") != job_id:
            print(f"[YTTRANS] job superseded before fetch (skip) video_id={video_id} job_id={job_id}")
            return
        if bool(trans_meta3.get("job_result_fetched")):
            print(f"[YTTRANS] result already fetched (skip) video_id={video_id} job_id={job_id}")
            return

        # The engine may be unreachable for a moment (network or power problems on either side): the result waits in
        # the engine for days, so try several times before giving up.
        last_err: Optional[Exception] = None
        got = None
        for attempt, pause in enumerate((0, 5, 15, 30, 60, 120)):
            if pause:
                await asyncio.sleep(pause)
            try:
                got = await get_result(job_id, server=job_server)
                break
            except Exception as e:
                last_err = e
                print(f"[YTTRANS] get_result failed (attempt {attempt + 1}) video_id={video_id} job_id={job_id}: {e}")
        if got is None:
            raise last_err if last_err else RuntimeError("get_result failed")
        vid, default_lang, entries, meta = got

        captions_dir = os.path.join(storage_rel, "captions")
        await _touch_dir(storage_client, captions_dir)

        # speaker colours of the source captions (if any) are kept in the translations
        colour_src = ""
        try:
            colour_src = await _read_text(storage_client, os.path.join(captions_dir, "captions.vtt"), encoding="utf-8")
        except Exception:
            colour_src = ""
        if not has_speaker_tags(colour_src):
            colour_src = ""

        wrote_langs: List[str] = []
        for lang_code, vtt_text in entries:
            if not lang_code:
                continue
            rel = os.path.join(captions_dir, f"{lang_code}.vtt")
            if colour_src:
                try:
                    vtt_text, _tinfo = copy_speaker_tags(colour_src, vtt_text or "")
                except Exception as e:
                    print(f"[YTTRANS] speaker tags copy failed lang={lang_code} video_id={video_id}: {e}")
            try:
                await _write_bytes(storage_client, rel, (vtt_text or "").encode("utf-8"))
                wrote_langs.append(lang_code)
            except Exception as e:
                print(f"[YTTRANS] write failed lang={lang_code} video_id={video_id}: {e}")

        async with _meta_lock(video_id):
            trans_meta = await _read_translations_meta(storage_client, storage_rel)
            if (trans_meta.get("job_id") or "") != job_id:
                print(f"[YTTRANS] job superseded before save (skip meta) video_id={video_id} job_id={job_id}")
                return
            existing = set(trans_meta.get("langs") or [])
            for l in wrote_langs:
                existing.add(l)
            trans_meta["langs"] = sorted(existing)
            if default_lang:
                trans_meta["default_lang"] = default_lang
            elif not trans_meta.get("default_lang"):
                trans_meta["default_lang"] = "auto"
            trans_meta["video_id"] = video_id
            trans_meta["engine"] = meta.get("engine") or trans_meta.get("engine") or ""
            trans_meta["job_id"] = job_id
            trans_meta["job_server"] = job_server
            if wrote_langs:
                trans_meta["job_state"] = "done"
                trans_meta["job_message"] = ""
            else:
                trans_meta["job_state"] = "failed"
                trans_meta["job_message"] = "translation finished but nothing was saved (see engine log)"
            trans_meta["job_result_fetched"] = True
            import time
            trans_meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            await _write_translations_meta(storage_client, storage_rel, trans_meta)
        print(f"[YTTRANS] translations written video_id={video_id} langs={wrote_langs}")
    except Exception as e:
        import traceback
        print(f"[YTTRANS] worker failed video_id={video_id} job_id={job_id}: {e}\n{traceback.format_exc()}")
        # do not leave the page with a green 'done' and no files
        try:
            async with _meta_lock(video_id):
                mf = await _read_translations_meta(storage_client, storage_rel)
                if (mf.get("job_id") or "") == job_id and not mf.get("job_result_fetched"):
                    mf["job_state"] = "failed"
                    mf["job_message"] = f"result was not saved: {e}"[:300]
                    await _write_translations_meta(storage_client, storage_rel, mf)
        except Exception as e2:
            print(f"[YTTRANS] cannot store failure state video_id={video_id}: {e2}")
# Background tasks that follow engine jobs (job_id -> task). The task lives in this process: after a restart of the
# application it is gone, so the progress poll below starts a new one for a job whose result was not fetched yet.
_followers: Dict[str, "asyncio.Task[None]"] = {}
_LAST_RETRY: Dict[str, float] = {}


def _ensure_follower(storage_client: StorageClient, video_id: str, storage_rel: str, job_id: str, job_server: str,
                     target_langs: Optional[List[str]] = None) -> bool:
    t = _followers.get(job_id)
    if t is not None and not t.done():
        return False
    task = asyncio.create_task(_follow_job(storage_client, video_id, storage_rel, job_id, job_server, target_langs))
    _followers[job_id] = task
    task.add_done_callback(lambda _t, _j=job_id: _followers.pop(_j, None) if _followers.get(_j) is _t else None)
    return True



@router.post("/manage/video/{video_id}/translations/generate", response_class=HTMLResponse)
async def translations_generate(
    request: Request,
    video_id: str,
    csrf_token: Optional[str] = Form(None),
    lang: List[str] = Form([]),
    engine: Optional[str] = Form(None),
) -> Any:
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    if not _validate_csrf(request, csrf_token):
        return JSONResponse({"ok": False, "error": "csrf_required"}, status_code=403)

    target_langs = [l.strip() for l in (lang or []) if l.strip()]
    if not target_langs:
        return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        storage_rel = owned["storage_path"].rstrip("/")
    finally:
        await release_conn(conn)

    storage_client: StorageClient = request.app.state.storage
    captions_rel = os.path.join(storage_rel, "captions", "captions.vtt")
    ex = storage_client.exists(captions_rel)
    if inspect.isawaitable(ex):
        ex = await ex
    if not ex:
        return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)

    try:
        src_vtt = await _read_text(storage_client, captions_rel, encoding="utf-8")
    except Exception:
        src_vtt = "WEBVTT\n\n"

    # A double click (or a second tab) must not start a second job for the same video: it would supersede the first one,
    # whose result nobody would then fetch. While the engine still works on the saved job, the request is ignored.
    try:
        cur = await _read_translations_meta(storage_client, storage_rel)
        cur_job, cur_server = (cur.get("job_id") or "").strip(), (cur.get("job_server") or "").strip()
        if cur_job and not cur.get("job_result_fetched") and (cur.get("job_state") or "") != "failed":
            cur_pr = await get_partial_result(cur_job, server=cur_server or None)
            if (cur_pr.get("state") or "").lower() in ("queued", "running"):
                print(f"[YTTRANS] generate ignored: job {cur_job} is still {cur_pr.get('state')} video_id={video_id}")
                return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)
    except Exception as e:
        print(f"[YTTRANS] active job check failed video_id={video_id}: {e}")

    # translation engine chosen in the form (the service validates it against its own list)
    engine_id = (engine or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.+\-]{0,63}$", engine_id):
        engine_id = ""
    options = {"engine": engine_id} if engine_id else None

    try:
        job_id, job_server = await submit_translate(
            video_id=video_id,
            src_vtt=src_vtt,
            src_lang="auto",
            target_langs=target_langs,
            options=options,
        )
    except Exception as e:
        print(f"[YTTRANS] submit failed video_id={video_id}: {e}")
        return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)

    # Persist job id immediately
    try:
        async with _meta_lock(video_id):
            trans_meta = await _read_translations_meta(storage_client, storage_rel)
            trans_meta["video_id"] = video_id
            trans_meta["job_id"] = job_id
            trans_meta["job_server"] = job_server
            trans_meta["job_state"] = "running"
            trans_meta["job_message"] = ""
            trans_meta["job_result_fetched"] = False
            import time
            trans_meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            await _write_translations_meta(storage_client, storage_rel, trans_meta)
    except Exception as e:
        print(f"[YTTRANS] meta job_id write failed video_id={video_id}: {e}")

    _ensure_follower(storage_client, video_id, storage_rel, job_id, job_server, target_langs)
    return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)


@router.post("/manage/video/{video_id}/translations/delete", response_class=HTMLResponse)
async def translations_delete(
    request: Request,
    video_id: str,
    csrf_token: Optional[str] = Form(None),
    lang: List[str] = Form([]),
) -> Any:
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    if not _validate_csrf(request, csrf_token):
        return JSONResponse({"ok": False, "error": "csrf_required"}, status_code=403)

    target_langs = [l.strip() for l in (lang or []) if l.strip()]
    if not target_langs:
        return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        storage_rel = owned["storage_path"].rstrip("/")
    finally:
        await release_conn(conn)

    storage_client: StorageClient = request.app.state.storage
    captions_dir = os.path.join(storage_rel, "captions")

    removed: List[str] = []
    for l in target_langs:
        rel = os.path.join(captions_dir, f"{l}.vtt")
        if await _remove_file(storage_client, rel):
            removed.append(l)

    # the list on the page must reflect the files: a language whose file could not be removed stays listed
    async with _meta_lock(video_id):
        trans_meta = await _read_translations_meta(storage_client, storage_rel)
        exist = set(trans_meta.get("langs") or [])
        for l in removed:
            exist.discard(l)
        trans_meta["langs"] = sorted(exist)
        if trans_meta.get("default_lang") in removed:
            src_lang = trans_meta.get("source_lang") or ""
            if src_lang and src_lang in trans_meta["langs"]:
                trans_meta["default_lang"] = src_lang
            elif trans_meta["langs"]:
                trans_meta["default_lang"] = trans_meta["langs"][0]
            else:
                trans_meta["default_lang"] = "auto"
        import time
        trans_meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        await _write_translations_meta(storage_client, storage_rel, trans_meta)

    return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)


@router.post("/manage/video/{video_id}/translations/recolor", response_class=HTMLResponse)
async def translations_recolor(
    request: Request,
    video_id: str,
    csrf_token: Optional[str] = Form(None),
) -> Any:
    """
    Copy speaker colours from captions/captions.vtt into all existing translations (matched by cue times).
    Translations made from another version of the captions (cue times differ) are left as they are.
    """
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    if not _validate_csrf(request, csrf_token):
        return JSONResponse({"ok": False, "error": "csrf_required"}, status_code=403)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        storage_rel = owned["storage_path"].rstrip("/")
    finally:
        await release_conn(conn)

    res = await propagate_to_translations(request.app.state.storage, storage_rel)
    print(f"[YTTRANS] recolor video_id={video_id} result={res}")
    return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)


@router.post("/manage/video/{video_id}/translations/reset_all", response_class=HTMLResponse)
async def translations_reset_all(
    request: Request,
    video_id: str,
    csrf_token: Optional[str] = Form(None),
) -> Any:
    """
    Hard reset translations state for video:
    - removes captions/*.vtt except captions.vtt
    - removes captions/translations.meta.json
    Fixes issues then service fail or redis was cleaned.. and job is removed on other side. Permit 502 errors.
    """
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/auth/login", status_code=302)

    if not _validate_csrf(request, csrf_token):
        return JSONResponse({"ok": False, "error": "csrf_required"}, status_code=403)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        storage_rel = owned["storage_path"].rstrip("/")
    finally:
        await release_conn(conn)

    storage_client: StorageClient = request.app.state.storage
    captions_dir = os.path.join(storage_rel, "captions").rstrip("/")

    # 1) delete all *.vtt except captions.vtt: those found in the directory plus those named in the meta
    names: List[str] = []
    try:
        names = await _list_names(storage_client, captions_dir)
    except Exception as e:
        print(f"[YTTRANS] reset_all listdir failed video_id={video_id}: {e}")

    try:
        old_meta = await _read_translations_meta(storage_client, storage_rel)
        for l in (old_meta.get("langs") or []):
            names.append(f"{l}.vtt")
    except Exception:
        pass

    failed: List[str] = []
    for base in sorted(set(names)):
        if not base.endswith(".vtt") or base == "captions.vtt":
            continue
        if not await _remove_file(storage_client, os.path.join(captions_dir, base)):
            failed.append(base)

    # 2) forget the job and the list of translations (also stops a running bg worker of this video)
    async with _meta_lock(video_id):
        meta_rel = os.path.join(captions_dir, "translations.meta.json")
        if not await _remove_file(storage_client, meta_rel):
            try:
                trans_meta = await _read_translations_meta(storage_client, storage_rel)
                trans_meta["video_id"] = video_id
                trans_meta["langs"] = []
                trans_meta["default_lang"] = "auto"
                trans_meta["job_id"] = ""
                trans_meta["job_server"] = ""
                trans_meta["job_state"] = ""
                trans_meta["job_message"] = ""
                trans_meta["job_result_fetched"] = False
                import time
                trans_meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                await _write_translations_meta(storage_client, storage_rel, trans_meta)
            except Exception as e:
                print(f"[YTTRANS] reset_all meta reset failed video_id={video_id}: {e}")

    if failed:
        print(f"[YTTRANS] reset_all: could not remove {failed} video_id={video_id}")

    return RedirectResponse(url=f"/manage/video/{video_id}/translations", status_code=303)


@router.get("/internal/yttrans/translations/status")
async def translations_status(request: Request, video_id: str = Query(...)) -> Any:
    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        storage_rel = owned["storage_path"].rstrip("/")
    finally:
        await release_conn(conn)

    storage_client: StorageClient = request.app.state.storage
    meta = await _read_translations_meta(storage_client, storage_rel)
    langs = list(meta.get("langs") or [])
    default_lang = meta.get("default_lang") or ""
    job_id = meta.get("job_id") or ""
    job_state = meta.get("job_state") or ""
    job_message = meta.get("job_message") or ""
    return JSONResponse(
        {
            "ok": True,
            "langs": langs,
            "default_lang": default_lang,
            "job_id": job_id,
            "job_state": job_state,
            "job_message": job_message,
        }
    )


@router.get("/internal/yttrans/translations/progress")
async def translations_progress(request: Request, video_id: str = Query(...)) -> Any:
    """
    UI polling endpoint:
    - Uses GetPartialResult during QUEUED/RUNNING/DONE/FAILED
    - Never calls GetResult (one-shot)
    - Also returns langs_written from translations.meta.json (actual stored VTT files)
    """
    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        storage_rel = owned["storage_path"].rstrip("/")
    finally:
        await release_conn(conn)

    storage_client: StorageClient = request.app.state.storage
    meta = await _read_translations_meta(storage_client, storage_rel)

    saved_langs = list(meta.get("langs") or [])
    job_id = (meta.get("job_id") or "").strip()
    job_server = (meta.get("job_server") or "").strip()
    default_lang = meta.get("default_lang") or ""

    if not job_id:
        return JSONResponse(
            {
                "ok": True,
                "job_id": "",
                "state": meta.get("job_state") or "",
                "percent": -1,
                "message": meta.get("job_message") or "",
                "ready_langs": [],
                "total_langs": 0,
                "langs_written": saved_langs,
                "default_lang": default_lang,
            }
        )

    try:
        pr = await get_partial_result(job_id, server=job_server or None)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"partial_failed:{e}"}, status_code=502)

    # The task that fetches the result lives in the application process. If the application was restarted while the engine was
    # working, nobody would fetch the result (and the page would stay at "saved 0/N"): follow the job again.
    try:
        failed_save = (meta.get("job_state") or "") == "failed" and str(meta.get("job_message") or "").startswith("result was not saved")
        pstate = (pr.get("state") or "").lower()
        # a job that failed only because the result could not be fetched/saved is tried again (not more often than every 30 s)
        if failed_save:
            import time as _t
            now = _t.monotonic()
            if pstate != "done" or now - _LAST_RETRY.get(job_id, 0.0) < 30.0:
                failed_save = False
            else:
                _LAST_RETRY[job_id] = now
        if (job_server and not meta.get("job_result_fetched")
                and ((meta.get("job_state") or "") != "failed" or failed_save)
                and pstate in ("queued", "running", "done")):
            if _ensure_follower(storage_client, video_id, storage_rel, job_id, job_server):
                print(f"[YTTRANS] follower restarted video_id={video_id} job_id={job_id} state={pr.get('state')}")
    except Exception as e:
        print(f"[YTTRANS] cannot restart follower video_id={video_id}: {e}")

    return JSONResponse(
        {
            "ok": True,
            "job_id": job_id,
            "state": pr.get("state") or "",
            "percent": int(pr.get("percent", -1)),
            "message": pr.get("message") or "",
            "ready_langs": list(pr.get("ready_langs") or []),
            "total_langs": int(pr.get("total_langs", 0) or 0),
            "langs_written": saved_langs,
            "default_lang": default_lang,
        }
    )