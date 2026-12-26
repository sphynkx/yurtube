import re
import json
import time
import asyncio
import logging
from typing import Optional, Any, Dict

from fastapi import APIRouter, Request, Form, HTTPException, Query
from fastapi.responses import JSONResponse, RedirectResponse
from google.protobuf import json_format

from config.config import settings
from config.ytcms.ytcms_cfg import YTCMS_DIARIZE_DEFAULT
from db import get_conn, release_conn
from db.videos_db import get_owned_video
from db.ytsprites.ytsprites_db import fetch_video_storage_path
from db.ytcms.captions_db import set_video_captions, reset_video_captions, get_video_captions_status, set_label_job
from utils.security_ut import get_current_user
from services.ytcms.speaker_propagate_srv import propagate_to_translations
from services.ytcms.ytcms_job_srv import find_active_job, remember_job

from services.ytcms.ytcms_client_srv import (
    submit_storage_job,
    submit_label_job,
    get_status as ytcms_get_status,
    get_result as ytcms_get_result,
    delete_captions as ytcms_delete_captions,
    cancel_job as ytcms_cancel_job,
)
from services.ytcms.ytcms_proto import ytcms_pb2

router = APIRouter(tags=["captions"])
log = logging.getLogger("ytcms.captions")

AUTO_MIN_DURATION = getattr(settings, "AUTO_CAPTIONS_MIN_DURATION", 3)

_JOB_STATE: Dict[str, Dict[str, Any]] = {}
_JOB_TTL_SEC = 6 * 3600

PERCENT_ACTIVE_GRACE_SEC = 12.0
PREV_STATUS_GRACE_SEC = 12.0


def _set_job_state(video_id: str, status: str, percent: int = -1, job_id: Optional[str] = None, job_server: Optional[str] = None) -> None:
    now = time.time()
    prev = _JOB_STATE.get(video_id) or {}
    _JOB_STATE[video_id] = {
        "status": status,
        "percent": int(percent if isinstance(percent, (int, float)) else -1),
        "job_id": job_id if job_id is not None else prev.get("job_id"),
        "job_server": job_server if job_server is not None else prev.get("job_server"),
        "ts": now,
        "last_active_percent": int(percent)
        if isinstance(percent, (int, float)) and 0 < int(percent) < 100
        else (prev.get("last_active_percent", -1)),
        "last_active_percent_ts": now
        if isinstance(percent, (int, float)) and 0 < int(percent) < 100
        else (prev.get("last_active_percent_ts", 0.0)),
        "last_process_status": status if status in ("start", "wait", "process") else (prev.get("last_process_status", None)),
        "last_process_status_ts": now if status in ("start", "wait", "process") else (prev.get("last_process_status_ts", 0.0)),
    }


def _get_job_state(video_id: str) -> Optional[Dict[str, Any]]:
    row = _JOB_STATE.get(video_id)
    if not row:
        return None
    if time.time() - float(row.get("ts", 0)) > _JOB_TTL_SEC:
        try:
            del _JOB_STATE[video_id]
        except Exception:
            pass
        return None
    return row


def _parse_num_speakers(raw: Optional[str]) -> Optional[int]:
    try:
        n = int(str(raw or "").strip())
    except Exception:
        return None
    return n if 1 <= n <= 8 else None


_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+\-]{0,63}$")


def _parse_diarize_model(raw: Optional[str]) -> Optional[str]:
    """Embedding model id chosen in the form (the server validates it against its own list); junk -> None = default."""
    v = str(raw or "").strip()
    return v if _MODEL_ID_RE.match(v) else None


def _parse_asr_profile(raw: Optional[str]) -> Optional[str]:
    """Recognition profile of the form: "hard" (poor audio) or None (standard)."""
    return "hard" if str(raw or "").strip().lower() == "hard" else None


def _want_diarize(diarize: Optional[str], diarize_form: Optional[str]) -> bool:
    """
    HTML checkboxes send nothing when unchecked, so the forms also send a hidden "diarize_form" marker.
    No marker (old form, API client) -> project default.
    """
    if diarize_form:
        return str(diarize or "").strip().lower() in ("1", "true", "on", "yes")
    return bool(YTCMS_DIARIZE_DEFAULT)


def _want_glossary(glossary: Optional[str], glossary_form: Optional[str]) -> bool:
    """Checkbox "Correct terms" of the form (off by default; the hidden marker tells "the form was sent")."""
    return bool(glossary_form) and str(glossary or "").strip().lower() in ("1", "true", "on", "yes")


async def _video_title(conn: Any, video_id: str) -> str:
    try:
        return str(await conn.fetchval("SELECT title FROM videos WHERE video_id = $1", video_id) or "")
    except Exception:
        return ""


def _form_opts(lang: str, diarize: Optional[str], diarize_form: Optional[str], num_speakers: Optional[str], diarize_model: Optional[str],
               asr_profile: Optional[str] = None, glossary: Optional[str] = None,
               glossary_form: Optional[str] = None) -> Dict[str, Any]:
    """What was chosen in the form (kept in the DB and put back into the form next time)."""
    return {
        "lang": (lang or "auto").strip() or "auto",
        "diarize": _want_diarize(diarize, diarize_form),
        "num_speakers": _parse_num_speakers(num_speakers),
        "diarize_model": _parse_diarize_model(diarize_model),
        "asr_profile": _parse_asr_profile(asr_profile),
        "glossary": _want_glossary(glossary, glossary_form),
    }


def _clear_job_state(video_id: str) -> None:
    try:
        del _JOB_STATE[video_id]
    except Exception:
        pass


@router.post("/manage/video/{video_id}/captions/process")
async def captions_process(
    request: Request,
    video_id: str,
    lang: str = Form("auto"),
    diarize: Optional[str] = Form(None),
    diarize_form: Optional[str] = Form(None),
    num_speakers: Optional[str] = Form(None),
    diarize_model: Optional[str] = Form(None),
    asr_profile: Optional[str] = Form(None),
    glossary: Optional[str] = Form(None),
    glossary_form: Optional[str] = Form(None),
    csrf_token: Optional[str] = Form(None),
) -> Any:
    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)

        storage_rel = (owned.get("storage_path") or "").strip().rstrip("/")
        if not storage_rel:
            return JSONResponse({"ok": False, "error": "storage_missing"}, status_code=404)

        # a job of this video is still going (ytcms cannot cancel it, a second one would only wait behind it
        # and then overwrite the same captions): show that one instead of starting another
        title = await _video_title(conn, video_id) if _want_glossary(glossary, glossary_form) else ""
        active = await find_active_job(conn, video_id)
        if active is None:
            await reset_video_captions(conn, video_id)
            _clear_job_state(video_id)
    finally:
        await release_conn(conn)

    if active is not None:
        _set_job_state(video_id, status="wait", percent=-1, job_id=active[0], job_server=active[1])
        return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)

    try:
        job_id, job_server = await asyncio.to_thread(
            submit_storage_job,
            video_id=video_id,
            storage_rel=storage_rel,
            lang=lang,
            task="transcribe",
            diarize=_want_diarize(diarize, diarize_form),
            num_speakers=_parse_num_speakers(num_speakers),
            diarize_model=_parse_diarize_model(diarize_model),
            asr_profile=_parse_asr_profile(asr_profile),
            glossary=_want_glossary(glossary, glossary_form),
            glossary_title=title,
        )
        await remember_job(video_id, job_id, job_server, lang,
                           opts=_form_opts(lang, diarize, diarize_form, num_speakers, diarize_model, asr_profile,
                                      glossary, glossary_form))
        _set_job_state(video_id, status="wait", percent=-1, job_id=job_id, job_server=job_server)
    except Exception as e:
        print(f"[YTCMS] submit failed video_id={video_id}: {e}")
        _set_job_state(video_id, status="fail", percent=-1, job_id=None, job_server=None)

    return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)


@router.get("/internal/ytcms/captions/status")
async def captions_status(video_id: str = Query(...)):
    conn = await get_conn()
    try:
        row = await get_video_captions_status(conn, video_id)
    finally:
        await release_conn(conn)

    rel_vtt = None
    lang = None
    ready = False
    meta = None

    if row:
        rel_vtt = row.get("captions_vtt")
        lang = row.get("captions_lang")
        ready = bool(row.get("captions_ready"))
        meta_raw = row.get("captions_meta")
        if isinstance(meta_raw, dict):
            meta = meta_raw
        else:
            try:
                meta = json.loads(meta_raw) if meta_raw else None
            except Exception:
                meta = None

    job_id = None
    job_server = None
    if isinstance(meta, dict):
        job_id = meta.get("ytcms_job_id") or meta.get("job_id")
        job_server = meta.get("ytcms_job_server") or meta.get("job_server")

    js = _get_job_state(video_id) or {}
    job_id = job_id or js.get("job_id")
    job_server = job_server or js.get("job_server")

    if ready or rel_vtt:
        return {
            "ok": True,
            "video_id": video_id,
            "status": "done",
            "percent": 100,
            "has_vtt": True,
            "rel_vtt": rel_vtt,
            "lang": lang,
            "job_id": job_id,
            "job_server": job_server,
        }

    if job_id and job_server:
        try:
            st = await asyncio.to_thread(ytcms_get_status, job_id=job_id, server_addr=job_server)
            st_name = st.State.Name(st.state).lower()
            pct = int(st.percent) if isinstance(getattr(st, "percent", None), (int, float)) else -1
            pct = max(-1, min(100, pct))

            if st_name in ("queued",):
                ui_status = "wait"
            elif st_name in ("running",):
                ui_status = "process"
            elif st_name in ("done",):
                res = await asyncio.to_thread(ytcms_get_result, job_id=job_id, server_addr=job_server)
                if res.state == ytcms_pb2.JobStatus.DONE:
                    c = await get_conn()
                    try:
                        meta_to_store = {
                            "ytcms_job_id": job_id,
                            "ytcms_job_server": job_server,
                            "lang": res.detected_lang or lang,
                            "task": res.task,
                            "model": res.model,
                            "device": res.device,
                            "compute_type": res.compute_type,
                            "duration_sec": float(res.duration_sec or 0.0),
                            "vtt_rel_path": res.vtt_rel_path,
                            "meta_rel_path": res.meta_rel_path,
                        }
                        try:
                            rmeta = json_format.MessageToDict(res.meta) if res.HasField("meta") else {}
                            if rmeta:
                                meta_to_store["diarized"] = bool(rmeta.get("diarized"))
                                meta_to_store["speakers"] = int(float(rmeta.get("speakers") or 0))
                                if rmeta.get("diarize_error"):
                                    meta_to_store["diarize_error"] = str(rmeta.get("diarize_error"))
                        except Exception:
                            pass
                        await set_video_captions(c, video_id, res.vtt_rel_path, res.detected_lang or lang, meta_to_store)
                    finally:
                        await release_conn(c)

                    return {
                        "ok": True,
                        "video_id": video_id,
                        "status": "done",
                        "percent": 100,
                        "has_vtt": True,
                        "rel_vtt": res.vtt_rel_path,
                        "lang": res.detected_lang or lang,
                        "job_id": job_id,
                        "job_server": job_server,
                    }

                ui_status = "fail"
                pct = -1
            elif st_name == "canceled":
                ui_status = "canceled"
            elif st_name == "failed":
                ui_status = "fail"
            else:
                ui_status = "wait"

            _set_job_state(video_id, status=ui_status, percent=pct, job_id=job_id, job_server=job_server)

            return {
                "ok": True,
                "video_id": video_id,
                "status": ui_status,
                "percent": pct,
                "has_vtt": False,
                "rel_vtt": None,
                "lang": lang,
                "job_id": job_id,
                "job_server": job_server,
            }
        except Exception:
            pass

    js2 = _get_job_state(video_id)
    if js2:
        return {
            "ok": True,
            "video_id": video_id,
            "status": js2.get("status") or "wait",
            "percent": int(js2.get("percent", -1) or -1),
            "has_vtt": False,
            "rel_vtt": None,
            "lang": lang,
            "job_id": js2.get("job_id"),
            "job_server": js2.get("job_server"),
        }

    return {
        "ok": True,
        "video_id": video_id,
        "status": "idle",
        "percent": -1,
        "has_vtt": False,
        "rel_vtt": None,
        "lang": lang,
        "job_id": job_id,
        "job_server": job_server,
    }


@router.post("/internal/ytcms/captions/retry")
async def captions_retry(
    request: Request,
    video_id: str = Form(...),
    lang: str = Form("auto"),
    diarize: Optional[str] = Form(None),
    diarize_form: Optional[str] = Form(None),
    num_speakers: Optional[str] = Form(None),
    diarize_model: Optional[str] = Form(None),
    asr_profile: Optional[str] = Form(None),
    glossary: Optional[str] = Form(None),
    glossary_form: Optional[str] = Form(None),
    csrf_token: Optional[str] = Form(None),
):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="login_required")

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            raise HTTPException(status_code=404, detail="not_found")

        storage_rel = (owned.get("storage_path") or "").strip().rstrip("/")
        if not storage_rel:
            raise HTTPException(status_code=404, detail="storage_missing")

        title = await _video_title(conn, video_id) if _want_glossary(glossary, glossary_form) else ""
        active = await find_active_job(conn, video_id)      # see captions_process
        if active is None:
            await reset_video_captions(conn, video_id)
            _clear_job_state(video_id)
    finally:
        await release_conn(conn)

    if active is not None:
        _set_job_state(video_id, status="wait", percent=-1, job_id=active[0], job_server=active[1])
        return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)

    try:
        job_id, job_server = await asyncio.to_thread(
            submit_storage_job,
            video_id=video_id,
            storage_rel=storage_rel,
            lang=lang,
            task="transcribe",
            diarize=_want_diarize(diarize, diarize_form),
            num_speakers=_parse_num_speakers(num_speakers),
            diarize_model=_parse_diarize_model(diarize_model),
            asr_profile=_parse_asr_profile(asr_profile),
            glossary=_want_glossary(glossary, glossary_form),
            glossary_title=title,
        )
        await remember_job(video_id, job_id, job_server, lang,
                           opts=_form_opts(lang, diarize, diarize_form, num_speakers, diarize_model, asr_profile,
                                      glossary, glossary_form))
        _set_job_state(video_id, status="wait", percent=-1, job_id=job_id, job_server=job_server)
    except Exception as e:
        print(f"[YTCMS] retry submit failed video_id={video_id}: {e}")
        _set_job_state(video_id, status="fail", percent=-1, job_id=None, job_server=None)

    return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)


@router.post("/internal/ytcms/captions/cancel")
async def captions_cancel(
    request: Request,
    video_id: str = Form(...),
    kind: str = Form("captions"),
    csrf_token: Optional[str] = Form(None),
):
    """
    Cancels the job that is going now: kind=captions (generation / retry) or kind=label (speaker colouring).
    Nothing is deleted: captions that existed before stay as they are, a canceled job writes nothing.
    """
    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        job = None
        if kind == "label":
            st = _LABEL_JOBS.get(video_id)
            if st and st.get("job_id") and not st.get("result"):
                job = (st["job_id"], st["job_server"])
            else:
                row = await get_video_captions_status(conn, video_id)
                meta = (row or {}).get("captions_meta") or {}
                if isinstance(meta, dict) and meta.get("label_job_id") and meta.get("label_job_server") \
                        and meta.get("label_stored_job") != meta.get("label_job_id"):
                    job = (str(meta["label_job_id"]), str(meta["label_job_server"]))
        else:
            job = await find_active_job(conn, video_id)
            if job is None:
                js = _get_job_state(video_id) or {}
                if js.get("job_id") and js.get("job_server") and js.get("status") in ("start", "wait", "process"):
                    job = (js["job_id"], js["job_server"])
    finally:
        await release_conn(conn)

    if job is None:
        if kind != "label":
            _clear_job_state(video_id)
        return {"ok": True, "state": "idle"}

    try:
        ok, state = await asyncio.to_thread(ytcms_cancel_job, job_id=job[0], server_addr=job[1])
    except Exception as e:
        log.exception("cancel failed: video=%s kind=%s", video_id, kind)
        return JSONResponse({"ok": False, "error": f"cancel_failed: {str(e)[:200]}"}, status_code=502)

    if kind == "label":
        st = _LABEL_JOBS.get(video_id)
        if st and st.get("job_id") == job[0] and (ok or state in ("DONE", "ERROR", "CANCELED", "NOT_FOUND")):
            st["result"] = {"ok": True, "active": True, "state": "failed", "percent": -1, "message": "canceled"}
    elif ok:
        _set_job_state(video_id, status="canceled" if state == "CANCELED" else "process", percent=-1,
                       job_id=job[0], job_server=job[1])
    return {"ok": True, "state": "canceling" if state == "PROCESSING" else ("canceled" if ok else "idle")}


@router.post("/internal/ytcms/captions/delete")
async def captions_delete(
    request: Request,
    video_id: str = Form(...),
    csrf_token: Optional[str] = Form(None),
):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="login_required")

    conn = await get_conn()
    try:
        storage_rel = await fetch_video_storage_path(conn, video_id, ensure_ready=True)
        if not storage_rel:
            raise HTTPException(status_code=404, detail="video_not_ready")

        await reset_video_captions(conn, video_id)
        _clear_job_state(video_id)
    finally:
        await release_conn(conn)

    try:
        await asyncio.to_thread(ytcms_delete_captions, storage_rel=storage_rel)
    except Exception as e:
        print(f"[YTCMS] delete failed video_id={video_id}: {e}")

    return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)


# ---------------------------------------------------------------------------
# Speaker colours for EXISTING captions (no Whisper; cue text is never changed)
# ---------------------------------------------------------------------------

_LABEL_JOBS: Dict[str, Dict[str, Any]] = {}
_BG_TASKS: set = set()


async def _label_step(video_id: str, st: Dict[str, Any], storage_client: Any) -> Dict[str, Any]:
    """
    One look at the colouring job -> the status for the page. When the job is done it is finished once:
    the diarization info goes to the record and the colours are copied into the translations.
    Called by the background watcher and by the status requests of the page (whichever comes first).
    """
    if st.get("result"):
        return st["result"]
    if st.get("error"):
        return {"ok": True, "active": True, "state": "failed", "percent": -1, "message": st["error"]}

    try:
        js = await asyncio.to_thread(ytcms_get_status, job_id=st["job_id"], server_addr=st["job_server"])
        name = js.State.Name(js.state).lower()
        pct = int(js.percent) if isinstance(getattr(js, "percent", None), (int, float)) else -1
    except Exception as e:
        return {"ok": True, "active": True, "state": "unknown", "percent": -1, "message": str(e)[:200]}

    if name in ("failed", "canceled"):
        st["result"] = {"ok": True, "active": True, "state": "failed", "percent": -1,
                        "message": "canceled" if name == "canceled" else (getattr(js, "message", "") or "job failed")}
        return st["result"]

    if name != "done":
        return {"ok": True, "active": True, "state": "running" if name == "running" else "queued", "percent": pct}

    if st.get("finishing"):          # the other caller is doing it right now
        return {"ok": True, "active": True, "state": "running", "percent": 99}
    st["finishing"] = True
    try:
        res = await asyncio.to_thread(ytcms_get_result, job_id=st["job_id"], server_addr=st["job_server"])
        info: Dict[str, Any] = {}
        try:
            info = json_format.MessageToDict(res.meta) if res.HasField("meta") else {}
        except Exception:
            info = {}
        diarized = bool(info.get("diarized"))
        speakers = int(float(info.get("speakers") or 0))

        c = await get_conn()
        try:
            row = await get_video_captions_status(c, video_id)
            meta_patch = {"diarized": diarized, "speakers": speakers, "diarize_error": str(info.get("diarize_error") or ""),
                          "label_stored_job": st["job_id"]}
            # keep the captions record (path, language) as is; only the diarization info is added to the meta
            await set_video_captions(c, video_id, row.get("captions_vtt"), row.get("captions_lang"), meta_patch)
        finally:
            await release_conn(c)

        copied = 0
        # the text of the cues did not change, so the colours can be copied into existing translations
        if diarized and st.get("storage_rel"):
            pres = await propagate_to_translations(storage_client, st["storage_rel"])
            copied = sum(1 for x in (pres.get("langs") or {}).values() if x.get("applied"))
            print(f"[YTCMS] speaker colours copied to translations video_id={video_id}: {pres}")

        st["result"] = {"ok": True, "active": True, "state": "done", "percent": 100, "diarized": diarized,
                        "speakers": speakers, "copied": copied,
                        "message": "" if diarized else "fewer than two speakers found - captions left without colours"}
        return st["result"]
    except Exception as e:
        log.exception("finishing the colouring job failed: video=%s", video_id)
        return {"ok": True, "active": True, "state": "unknown", "percent": -1, "message": str(e)[:200]}
    finally:
        st["finishing"] = False


async def _label_watch(video_id: str, st: Dict[str, Any], storage_client: Any) -> None:
    """Follows the job until it ends, so the result is stored and copied into the translations even if the page is closed."""
    deadline = time.time() + _JOB_TTL_SEC
    while time.time() < deadline:
        await asyncio.sleep(5)
        if _LABEL_JOBS.get(video_id) is not st:      # a newer job replaced this one
            return
        try:
            d = await _label_step(video_id, st, storage_client)
        except Exception:
            log.exception("colouring job watch failed: video=%s", video_id)
            continue
        if d.get("state") in ("done", "failed"):
            return


@router.post("/internal/ytcms/captions/diarize")
async def captions_diarize(
    request: Request,
    video_id: str = Form(...),
    num_speakers: Optional[str] = Form(None),
    diarize_model: Optional[str] = Form(None),
    csrf_token: Optional[str] = Form(None),
):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="login_required")

    conn = await get_conn()
    try:
        owned = await get_owned_video(conn, video_id, user["user_uid"])
        if not owned:
            raise HTTPException(status_code=404, detail="not_found")
        storage_rel = (owned.get("storage_path") or "").strip().rstrip("/")
        row = await get_video_captions_status(conn, video_id)
    finally:
        await release_conn(conn)

    vtt_rel = ((row or {}).get("captions_vtt") or "").strip().lstrip("/")
    if not storage_rel or not vtt_rel:
        raise HTTPException(status_code=404, detail="captions_missing")
    if not vtt_rel.startswith(storage_rel + "/"):
        vtt_rel = f"{storage_rel}/{vtt_rel}"  # record holds a path relative to the video directory

    prev = _LABEL_JOBS.get(video_id)
    if prev and not prev.get("result") and not prev.get("error") and time.time() - float(prev.get("ts", 0)) < _JOB_TTL_SEC:
        return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)     # one is already going

    opts = {"num_speakers": _parse_num_speakers(num_speakers), "diarize_model": _parse_diarize_model(diarize_model)}
    try:
        job_id, job_server = await asyncio.to_thread(
            submit_label_job,
            video_id=video_id,
            storage_rel=storage_rel,
            vtt_rel=vtt_rel,
            num_speakers=opts["num_speakers"],
            diarize_model=opts["diarize_model"],
        )
        st = {"job_id": job_id, "job_server": job_server, "ts": time.time(), "error": "", "storage_rel": storage_rel}
        _LABEL_JOBS[video_id] = st
        c = await get_conn()
        try:
            await set_label_job(c, video_id=video_id, job_id=job_id, job_server=job_server, opts=opts)
        except Exception:
            log.exception("cannot remember the colouring job: video=%s", video_id)
        finally:
            await release_conn(c)
        t = asyncio.create_task(_label_watch(video_id, st, request.app.state.storage))
        _BG_TASKS.add(t)
        t.add_done_callback(_BG_TASKS.discard)
    except Exception as e:
        print(f"[YTCMS] label submit failed video_id={video_id}: {e}")
        _LABEL_JOBS[video_id] = {"job_id": None, "job_server": None, "ts": time.time(), "error": str(e)[:300]}

    return RedirectResponse(url=f"/manage/video/{video_id}/media", status_code=303)


@router.get("/internal/ytcms/captions/diarize/status")
async def captions_diarize_status(request: Request, video_id: str = Query(...)):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401)

    st = _LABEL_JOBS.get(video_id)
    if not st:
        # after a restart (or on another worker) the job is found in the DB
        conn = await get_conn()
        try:
            owned = await get_owned_video(conn, video_id, user["user_uid"])
            row = await get_video_captions_status(conn, video_id) if owned else None
        finally:
            await release_conn(conn)
        meta = (row or {}).get("captions_meta") or {}
        job_id, job_server = str(meta.get("label_job_id") or ""), str(meta.get("label_job_server") or "")
        try:
            ts = float(meta.get("label_ts") or 0)
        except Exception:
            ts = 0.0
        if not job_id or not job_server or time.time() - ts > _JOB_TTL_SEC:
            return {"ok": True, "active": False}
        if meta.get("label_stored_job") == job_id:      # finished and stored before the restart
            diarized = bool(meta.get("diarized"))
            return {"ok": True, "active": True, "state": "done", "percent": 100, "diarized": diarized,
                    "speakers": int(float(meta.get("speakers") or 0)), "copied": -1,
                    "message": "" if diarized else "fewer than two speakers found - captions left without colours"}
        st = {"job_id": job_id, "job_server": job_server, "ts": ts, "error": "",
              "storage_rel": str((owned or {}).get("storage_path") or "").strip().rstrip("/")}
        _LABEL_JOBS[video_id] = st
        t = asyncio.create_task(_label_watch(video_id, st, request.app.state.storage))
        _BG_TASKS.add(t)
        t.add_done_callback(_BG_TASKS.discard)

    if time.time() - float(st.get("ts", 0)) > _JOB_TTL_SEC:
        return {"ok": True, "active": False}
    return await _label_step(video_id, st, request.app.state.storage)
