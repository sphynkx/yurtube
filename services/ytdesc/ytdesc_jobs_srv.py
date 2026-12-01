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
    jobs = await client.list_jobs(video_id)
    if not jobs:
        return {"state": "none"}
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
