"""
Chat with Claude WITHOUT the ytdesc service (it is switched off or unreachable).

It is a reduced mode, used only when Claude is configured on the site (ANTHROPIC_API_KEY) and the service does not answer
its health check. When the service is up, nothing here is used and the chat works as usual.

What this mode does:
  - the knowledge about the video is the text of the video's description/ folder, read straight from the storage;
  - the dialog is kept in the memory of this process (not saved: it disappears after a restart or after a few hours);
  - answers come from Claude with plain built-in rules.
What it does not do: /commands and extra contexts, attached files, export, local models.

Env (optional):
  YTDESC_LOCAL_CONTEXT_CHARS    size limit of the description text sent to Claude, 120000
  YTDESC_LOCAL_TTL_HOURS        how long a dialog is kept in memory, 12
"""
from __future__ import annotations

import datetime
import logging
import os
import re
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from services.ytdesc import claude_chat_srv as claude
from services.ytdesc import ytdesc_client_srv as ytd
from services.ytdesc import ytdesc_desc_srv as ydesc

log = logging.getLogger("ytdesc.claude_local")

PREFIX = "L-"
_MAX_SESSIONS = 200
_MAX_USER_SESSIONS = 10
_MAX_MESSAGES = 60              # kept per dialog
_FIRST = ("summary.md", "outline.md", "visual.md", "audio.md", "mechanics.md", "timeline.md")

RULES = ("You answer questions about one video. Use only the video description below. "
         "Put a timecode [mm:ss] after every statement about the video. "
         "If the description does not contain the answer, say so.")

_S: Dict[str, Dict[str, Any]] = {}


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ttl() -> float:
    try:
        return max(1.0, float(os.getenv("YTDESC_LOCAL_TTL_HOURS", "") or 12)) * 3600
    except ValueError:
        return 12 * 3600


def _purge() -> None:
    lim = time.time() - _ttl()
    for k in [k for k, v in _S.items() if v["touched"] < lim]:
        _S.pop(k, None)
    while len(_S) > _MAX_SESSIONS:
        _S.pop(min(_S, key=lambda k: _S[k]["touched"]), None)


def is_local(session_id: str) -> bool:
    return str(session_id or "").startswith(PREFIX)


async def is_active() -> bool:
    """The reduced mode applies: Claude is configured and the service does not answer."""
    return claude.configured() and not await ytd.available()


def is_unreachable(e: Exception) -> bool:
    return isinstance(e, ytd.YTDescError) and e.code in ("unavailable", "timeout")


def models() -> Dict[str, Any]:
    title = "Claude [%s]" % (os.getenv("YTDESC_CLAUDE_MODEL", "").strip() or "claude-sonnet-5-5")
    return {"models": [{"id": claude.MODEL_ID, "title": title, "kind": "external", "is_default": True}], "limits": {}}


def _view(s: Dict[str, Any]) -> Dict[str, Any]:
    return {"session_id": s["session_id"], "user_uid": s["user_uid"], "video_id": s["video_id"], "model": claude.MODEL_ID,
            "title": s["title"], "description_hash": "", "created_at": s["created_at"], "updated_at": s["updated_at"],
            "message_count": len(s["messages"])}


def _get(user_uid: str, session_id: str) -> Dict[str, Any]:
    _purge()
    s = _S.get(session_id)
    if not s or s["user_uid"] != user_uid:
        raise ytd.YTDescError("not_found", "this chat is gone (it was kept in memory only): start a new one", 404)
    return s


def create(user_uid: str, video_id: str, title: str = "") -> Dict[str, Any]:
    _purge()
    mine = sorted((k for k, v in _S.items() if v["user_uid"] == user_uid), key=lambda k: _S[k]["touched"])
    while len(mine) >= _MAX_USER_SESSIONS:
        _S.pop(mine.pop(0), None)
    sid = PREFIX + uuid.uuid4().hex
    t = _now()
    _S[sid] = {"session_id": sid, "user_uid": user_uid, "video_id": video_id, "title": title or "", "created_at": t,
               "updated_at": t, "touched": time.time(), "messages": []}
    return _view(_S[sid])


def get_session(user_uid: str, session_id: str) -> Dict[str, Any]:
    return _view(_get(user_uid, session_id))


def history(user_uid: str, session_id: str) -> List[Dict[str, Any]]:
    return list(_get(user_uid, session_id)["messages"])


def delete(user_uid: str, session_id: str) -> int:
    _get(user_uid, session_id)
    _S.pop(session_id, None)
    return 1


def _msg(s: Dict[str, Any], role: str, text: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    m = {"id": uuid.uuid4().hex, "role": role, "ts": _now(), "parts": [{"type": "text", "text": text}], "meta": meta or {}}
    s["messages"].append(m)
    del s["messages"][:-_MAX_MESSAGES]
    s["updated_at"], s["touched"] = m["ts"], time.time()
    return m


async def description_text(storage, storage_rel: str) -> str:
    """The text of description/ (summary first, then the other .md/.txt/.vtt files), cut to the size limit."""
    try:
        budget = int(os.getenv("YTDESC_LOCAL_CONTEXT_CHARS", "") or 120000)
    except ValueError:
        budget = 120000
    files = await ydesc.list_files(storage, storage_rel)
    names = [f["path"] for f in files if os.path.splitext(f["path"])[1].lower() in (".md", ".txt", ".vtt")]
    ordered = [n for n in _FIRST if n in names] + [n for n in names if n not in _FIRST]
    man = await ydesc.read_manifest(storage, storage_rel) or {}
    parts: List[str] = []
    if man.get("title"):
        parts.append("Video title: %s" % man["title"])
    if man.get("duration_sec"):
        sec = int(float(man["duration_sec"]))
        parts.append("Video duration: %d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60))
    used = sum(len(p) for p in parts)
    for rel in ordered:
        if used >= budget:
            break
        body = (await ydesc._read_all(storage, os.path.join(ydesc.desc_rel(storage_rel), rel))).decode("utf-8", "replace").strip()
        if not body:
            continue
        room = budget - used
        if len(body) > room:
            body = body[:room] + "\n[...]"
        parts.append("=== %s ===\n%s" % (rel, body))
        used += len(body) + len(rel) + 10
    return "\n\n".join(parts)


def _error(code: str, message: str) -> Dict[str, Any]:
    return {"type": "error", "code": code, "message": message}


async def send(storage, video: Dict[str, Any], user_uid: str, session_id: str, text: str, transport=None) -> AsyncIterator[Dict[str, Any]]:
    """Same events as claude.send: queued / started / delta / done / error (+ notice)."""
    s = _get(user_uid, session_id)
    if re.match(r"^\s*/[A-Za-z]", text or ""):
        yield _error("unavailable", "Commands need the description service, which is not available right now")
        return
    if not (text or "").strip():
        yield _error("unavailable", "Attached files need the description service, which is not available right now")
        return
    if not claude.configured():
        yield _error("disabled", "Claude is not configured on this site")
        return
    if claude.paused():
        yield _error(claude._paused["code"] or "claude_error", claude._paused["message"] + ".")
        return
    if not claude._limit_ok(user_uid):
        yield _error("claude_limit", "The daily limit of Claude answers is reached, try tomorrow")
        return
    try:
        desc = await description_text(storage, video["storage_path"])
    except Exception as e:  # noqa: BLE001
        log.warning("cannot read the description: %r", e)
        desc = ""
    if not desc:
        yield _error("no_description", "this video has no description")
        return
    um = _msg(s, "user", text)
    msgs = claude.api_messages([{"role": m["role"], "content": m["parts"][0]["text"]} for m in s["messages"]])
    if not msgs or msgs[-1]["role"] != "user":
        yield _error("empty", "nothing to answer")
        return
    system = RULES + "\n\n=== VIDEO DESCRIPTION ===\n" + desc
    acc, end, finished, failed, started = "", {}, False, None, False
    yield {"type": "queued", "ahead": 0}
    try:
        async for ev in claude._stream(system, msgs, transport):
            if "text" in ev:
                if not started:
                    started = True
                    yield {"type": "started", "user_message_id": um["id"], "assistant_message_id": "", "model": claude.MODEL_ID}
                acc += ev["text"]
                yield {"type": "delta", "text": ev["text"]}
            else:
                end = ev["end"]
        finished = True
    except claude.ClaudeError as e:
        failed = e.err
    except (httpx.TimeoutException, httpx.TransportError) as e:
        log.warning("claude transport error: %r", e)
        failed = {"code": "claude_net", "message": "No answer from Anthropic (network or timeout)"}
    am = None
    if acc.strip():
        meta = {"model": claude.MODEL_ID, "claude_model": os.getenv("YTDESC_CLAUDE_MODEL", "").strip() or "claude-sonnet-5-5"}
        if not finished:
            meta["cancelled"] = True
        am = _msg(s, "assistant", acc.strip(), meta)
        if finished:
            claude._count(user_uid)
    if failed:
        if not acc.strip():
            claude._pause(failed)
        yield _error(failed["code"], failed["message"])
        return
    if finished and am:
        yield {"type": "done", "message": am, "timecodes": [], "invalid_timecodes": []}
    elif finished:
        yield _error("empty_answer", "Claude returned an empty answer, try again")
