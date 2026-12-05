"""
Subtitles jobs of a video: find the one that is still going and remember the one just started.

ytcms cannot cancel a job and every job of a video writes the same captions.vtt, so a second job for a video that
already has a queued/running one only wastes the queue (and can overwrite captions that were corrected by hand).
The job id lives in videos.captions_meta (the DB), so it survives a restart of the application.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional, Tuple

from db import get_conn, release_conn
from db.ytcms.captions_db import get_captions_job, set_captions_job
from services.ytcms.ytcms_client_srv import get_status as ytcms_get_status

log = logging.getLogger("ytcms.jobs")


async def find_active_job(conn: Any, video_id: str) -> Optional[Tuple[str, str]]:
    """(job_id, job_server) of the job of this video that ytcms still has queued or running, else None."""
    try:
        j = await get_captions_job(conn, video_id=video_id)
        job_id, server = (j.get("job_id") or "").strip(), (j.get("job_server") or "").strip()
        if not job_id or not server:
            return None
        st = await asyncio.to_thread(ytcms_get_status, job_id=job_id, server_addr=server)
        if st.State.Name(st.state).lower() in ("queued", "running"):
            return job_id, server
    except Exception as e:
        log.warning("active subtitles job check failed: video=%s: %s", video_id, e)
    return None


async def remember_job(video_id: str, job_id: str, job_server: str, lang: str, task: str = "transcribe",
                       opts: Optional[Dict[str, Any]] = None) -> None:
    """Writes the job into the DB (best effort: the job works without it, only the page would not find it after a restart)."""
    conn = await get_conn()
    try:
        await set_captions_job(conn, video_id=video_id, job_id=job_id, job_server=job_server, lang=lang, task=task, opts=opts)
    except Exception:
        log.exception("cannot remember the subtitles job: video=%s", video_id)
    finally:
        await release_conn(conn)
