"""
Makes sure the video has captions before the description is generated.

The engine is the primary side: if captions/captions.vtt is missing, the engine itself submits a ytcms job
(the same way as the captions page does), waits for it - the request of the browser just "stands on pause" and
shows the percent - and records the result in the DB, so that the captions page sees it too.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, AsyncIterator, Dict

from google.protobuf import json_format

from db import get_conn, release_conn
from db.ytcms.captions_db import set_video_captions
from services.ytcms.ytcms_client_srv import (
    submit_storage_job,
    get_status as ytcms_get_status,
    get_result as ytcms_get_result,
)
from services.ytcms.ytcms_job_srv import find_active_job, remember_job
from services.ytcms.ytcms_proto import ytcms_pb2

log = logging.getLogger("ytdesc.captions")

_TIMEOUT_SEC = float((os.getenv("YTDESC_CAPTIONS_TIMEOUT", "") or "7200").strip() or "7200")
_POLL_SEC = 2.0


def _meta_from_result(job_id: str, job_server: str, res: Any, lang: str) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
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
            meta["diarized"] = bool(rmeta.get("diarized"))
            meta["speakers"] = int(float(rmeta.get("speakers") or 0))
            if rmeta.get("diarize_error"):
                meta["diarize_error"] = str(rmeta.get("diarize_error"))
    except Exception:
        pass
    return meta


async def ensure_captions(storage: Any, storage_rel: str, video: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
    """
    Yields {"type":"progress","stage":"captions",...} while waiting and finally {"type":"captions_ready"}
    or {"type":"error"}. If the captions already exist, yields captions_ready at once.
    """
    rel = storage_rel.strip("/")
    cap = f"{rel}/captions/captions.vtt"
    if await storage.exists(cap):
        yield {"type": "captions_ready"}
        return

    vid = str(video.get("video_id") or "")
    yield {"type": "progress", "stage": "captions", "percent": -1, "message": "submitting"}
    try:
        # the subtitles of this video may already be generating (started from the captions page): wait for that job,
        # do not queue a second one (ytcms cannot cancel it and both would write the same captions.vtt)
        conn = await get_conn()
        try:
            active = await find_active_job(conn, vid)
        finally:
            await release_conn(conn)
        if active:
            job_id, job_server = active
        else:
            job_id, job_server = await asyncio.to_thread(
                submit_storage_job, video_id=vid, storage_rel=rel, lang="auto", task="transcribe")
            await remember_job(vid, job_id, job_server, "auto")
    except Exception as e:
        log.exception("captions submit failed: video=%s", vid)
        yield {"type": "error", "code": "captions_submit_failed", "message": "cannot start the subtitles generation: %s" % str(e)[:160]}
        return

    deadline = time.time() + _TIMEOUT_SEC
    last = None
    last_sent = 0.0
    while True:
        if time.time() > deadline:
            yield {"type": "error", "code": "captions_timeout", "message": "subtitles generation takes too long"}
            return
        try:
            st = await asyncio.to_thread(ytcms_get_status, job_id=job_id, server_addr=job_server)
            name = st.State.Name(st.state).lower()
            pct = int(st.percent) if isinstance(getattr(st, "percent", None), (int, float)) else -1
        except Exception as e:
            # a short outage of ytcms must not kill the wait
            log.warning("captions status failed: video=%s: %s", vid, e)
            name, pct = "queued", -1
        if name in ("failed", "canceled"):
            yield {"type": "error", "code": "captions_failed", "message": "subtitles generation failed"}
            return
        if name == "done":
            break
        cur = (name, pct)
        if cur != last or time.time() - last_sent > 10:
            last, last_sent = cur, time.time()
            yield {"type": "progress", "stage": "captions", "percent": max(-1, min(100, pct)), "message": name}
        await asyncio.sleep(_POLL_SEC)

    res = await asyncio.to_thread(ytcms_get_result, job_id=job_id, server_addr=job_server)
    if res.state != ytcms_pb2.JobStatus.DONE or not res.vtt_rel_path:
        yield {"type": "error", "code": "captions_failed", "message": "subtitles generation failed"}
        return
    lang = res.detected_lang or "auto"
    conn = await get_conn()
    try:
        await set_video_captions(conn, vid, res.vtt_rel_path, lang, _meta_from_result(job_id, job_server, res, lang))
    finally:
        await release_conn(conn)
    video["captions_lang"] = lang
    log.info("captions ready: video=%s lang=%s", vid, lang)
    yield {"type": "captions_ready"}
