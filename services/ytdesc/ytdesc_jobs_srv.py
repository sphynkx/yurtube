"""
Engine side of the background description jobs.

The service works on its own (it may take hours and the engine may be offline meanwhile). Here the engine
  - periodically asks the service for the finished jobs of this engine and picks the results up
    (so nothing is lost when the engine was restarted or the power was cut),
  - answers the page with the state of the job of one video.
Result handling: download the zip (resumable) -> unpack into the video's description/ -> acknowledge (the service
deletes its copy only after that).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, Optional, Set, Tuple

from db import get_conn, release_conn
from db.ytdesc.ytdesc_db import get_video_for_ask
from services.ytdesc import ytdesc_client_srv as client
from services.ytdesc import ytdesc_desc_srv as ydesc

log = logging.getLogger("ytdesc.jobs")

_POLL_SEC = float((os.getenv("YTDESC_JOBS_POLL_SEC", "") or "60").strip() or "60")
_MAX_BAD_RESULTS = 3

_finalizing: Set[Tuple[str, str]] = set()
_bad_results: Dict[Tuple[str, str], int] = {}

# The phase BEFORE the service gets the job: the engine prepares the inputs and, if the subtitles are missing, waits for
# the ytcms job (hours on a long video). It runs in the background, not inside the request of a page: the page can be
# closed or reloaded, it sees the phase through the status and can cancel it. The ytcms job itself is never canceled here.
_prep: Dict[str, Dict[str, Any]] = {}
_PREP_ERROR_TTL_SEC = 3600


def prep_active(video_id: str) -> bool:
    e = _prep.get(video_id)
    return bool(e and e.get("task") is not None and not e["task"].done())


def prep_view(video_id: str) -> Optional[Dict[str, Any]]:
    """State of the preparation phase in the format of the job status, or None."""
    e = _prep.get(video_id)
    if not e:
        return None
    if prep_active(video_id):
        return {"job_id": "", "state": "running", "stage": "captions", "percent": e.get("percent", -1), "done": 0, "total": 0,
                "message": e.get("message", ""), "queue_ahead": 0}
    if e.get("error") and time.time() - e.get("ts", 0) < _PREP_ERROR_TTL_SEC:
        return {"state": "failed", "error": e["error"]}
    _prep.pop(video_id, None)
    return None


async def begin(storage: Any, video: Dict[str, Any], model: str = "") -> bool:
    """Starts the description in the background. False if the preparation of this video is already going."""
    vid = str(video.get("video_id") or "")
    if prep_active(vid):
        return False
    entry: Dict[str, Any] = {"percent": -1, "message": "submitting", "error": "", "ts": time.time(), "task": None}
    _prep[vid] = entry

    async def run() -> None:
        try:
            async for ev in ydesc.start_job(storage, video["storage_path"], video, model, force=True):
                if ev.get("type") == "progress":
                    entry["percent"] = ev.get("percent", -1)
                    entry["message"] = ev.get("message", "")
                elif ev.get("type") == "error":
                    entry["error"] = str(ev.get("message") or ev.get("code") or "error")
                    entry["ts"] = time.time()
                    return
                elif ev.get("type") == "job":      # the service has the job now: its own status takes over
                    if _prep.get(vid) is entry:
                        _prep.pop(vid, None)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("description start failed: video=%s", vid)
            entry["error"] = str(e)[:200] or "internal error"
            entry["ts"] = time.time()

    entry["task"] = asyncio.create_task(run())
    return True


def cancel_prep(video_id: str) -> bool:
    """Stops the waiting for the subtitles / the preparation. The subtitles job in ytcms goes on."""
    e = _prep.get(video_id)
    if not e:
        return False
    t = e.get("task")
    _prep.pop(video_id, None)
    if t is not None and not t.done():
        t.cancel()
        return True
    return False


async def _load_video(video_id: str) -> Optional[Dict[str, Any]]:
    conn = await get_conn()
    try:
        return await get_video_for_ask(conn, video_id)
    finally:
        await release_conn(conn)


async def finalize(job: Dict[str, Any], storage: Any) -> bool:
    """Picks up a finished job. True = the description is in place (and the service was told)."""
    key = (job["server"], job["job_id"])
    if key in _finalizing:
        return False
    _finalizing.add(key)
    try:
        video = await _load_video(job["video_id"])
        if video is None:
            log.info("job %s: the video %s is gone, result dropped", job["job_id"], job["video_id"])
            await client.ack_job(job["server"], job["job_id"])
            return False
        data = await client.fetch_job_result(job["server"], job["job_id"])
        await ydesc.unpack_result(storage, video["storage_path"], data)
        await client.ack_job(job["server"], job["job_id"])
        _bad_results.pop(key, None)
        log.info("job %s: description of %s is in place (%d bytes)", job["job_id"], job["video_id"], len(data))
        return True
    except client.YTDescError as e:
        if e.code == "bad_result":
            n = _bad_results.get(key, 0) + 1
            _bad_results[key] = n
            log.error("job %s: unusable result (%d/%d): %s", job["job_id"], n, _MAX_BAD_RESULTS, e.message)
            if n >= _MAX_BAD_RESULTS:
                try:
                    await client.ack_job(job["server"], job["job_id"])
                except client.YTDescError:
                    pass
        else:
            log.warning("job %s: cannot pick up the result now: %s: %s", job["job_id"], e.code, e.message)
        return False
    finally:
        _finalizing.discard(key)


async def status_for_video(storage: Any, video_id: str) -> Dict[str, Any]:
    """State of the latest job of the video; a finished job is picked up on the spot."""
    pv = prep_view(video_id)
    if pv and pv["state"] == "running":
        return pv
    jobs = await client.list_jobs(video_id)
    if not jobs:
        return pv or {"state": "none"}
    j = max(jobs, key=lambda x: x["created_at"])
    if j["state"] == "done":
        ok = await finalize(j, storage)
        return {"state": "ready" if ok else "finalizing", "job_id": j["job_id"]}
    out = {k: j[k] for k in ("job_id", "state", "stage", "done", "total", "percent", "message", "queue_ahead")}
    if j["state"] == "failed":
        out["error"] = j["error_message"] or j["error_code"] or "the generation failed"
    return out


async def _loop(app: Any) -> None:
    await asyncio.sleep(15)
    while True:
        try:
            if client.is_enabled():
                for j in await client.list_jobs():
                    if j["state"] == "done":
                        await finalize(j, app.state.storage)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("jobs poller failed")
        await asyncio.sleep(_POLL_SEC)


def start(app: Any) -> None:
    app.state.ytdesc_jobs_task = asyncio.create_task(_loop(app))


async def stop(app: Any) -> None:
    t = getattr(app.state, "ytdesc_jobs_task", None)
    if t:
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass
