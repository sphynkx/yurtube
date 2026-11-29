from typing import Any, Dict, Optional


async def get_video_for_ask(conn, video_id: str) -> Optional[Dict[str, Any]]:
    """Minimal video row needed by the "Ask question" feature (access check + description source)."""
    row = await conn.fetchrow(
        """
        SELECT video_id, author_uid, title, description, duration_sec, storage_path, status, processing_status
        FROM videos
        WHERE video_id = $1
        """,
        video_id,
    )
    return dict(row) if row else None
