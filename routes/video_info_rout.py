from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from db import get_conn, release_conn
from db.videos_query_db import get_owned_video_full
from services.video_info_srv import load_info
from utils.security_ut import get_current_user

router = APIRouter()


@router.get("/manage/video-info")
async def video_info(request: Request, v: str = Query("", max_length=12)) -> Any:
    """Short info about the owner's video for the left menu of the management pages."""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "login_required"}, status_code=401, headers={"Cache-Control": "no-store"})
    if len(v) != 12:
        return JSONResponse({"ok": False, "error": "bad_id"}, status_code=400, headers={"Cache-Control": "no-store"})
    conn = await get_conn()
    try:
        video = await get_owned_video_full(conn, v, user["user_uid"])
    finally:
        await release_conn(conn)
    if not video:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404, headers={"Cache-Control": "no-store"})
    info = await load_info(request.app.state.storage, video)
    return JSONResponse({"ok": True, **info}, headers={"Cache-Control": "no-store"})
