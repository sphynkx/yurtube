"""
Chat with Claude through the Anthropic API. Everything happens on the site: the API key never leaves it.
The ytdesc service only keeps the chat (description cache, history, files): BuildContext before the call, AppendTurn after.

Env (all optional except the key):
  ANTHROPIC_API_KEY             the key; empty = the "claude" model is hidden and refused
  YTDESC_CLAUDE_MODEL           claude-sonnet-5-5 (default), claude-opus-5-5, claude-haiku-5-5 ...
  YTDESC_CLAUDE_MAX_TOKENS      2000
  YTDESC_CLAUDE_DAILY_LIMIT     answers per user per day (cost guard), 60; 0 = no limit
  YTDESC_CLAUDE_CACHE           1 = the video knowledge is sent as a cacheable block (repeat questions are much cheaper)
  YTDESC_CLAUDE_TEMPERATURE     empty = API default
  YTDESC_CLAUDE_TIMEOUT         seconds without data before giving up, 90
  YTDESC_CLAUDE_BASE_URL, YTDESC_CLAUDE_VERSION   https://api.anthropic.com, 2023-06-01
  YTDESC_CLAUDE_FALLBACK        model id (as in the service's models.json) that answers when Claude cannot; empty = the first
                                local model of the service that is running
  YTDESC_CLAUDE_BILLING_RETRY_MIN   after "balance is empty" Claude is not tried again for this many minutes (10); after the
                                top-up it comes back by itself, no restart needed

When Claude fails (empty balance, bad key, overload, no network) BEFORE the first word, the same question is answered by the
fallback model of the service and the chat shows a short notice; Claude is paused for a while and then tried again.
"""
from __future__ import annotations

import datetime
import json
import time
import logging
import os
import re
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from services.ytdesc import ytdesc_client_srv as ytd

log = logging.getLogger("ytdesc.claude")

MODEL_ID = "claude"          # id of the entry in the service's models.json (type "external")
_used: Dict[str, int] = {}   # "uid|date" -> answers today
_paused: Dict[str, Any] = {"until": 0.0, "code": "", "message": ""}   # circuit breaker, in memory (a restart clears it)
_PAUSE_MIN = {"claude_billing": 10, "claude_auth": 30, "claude_denied": 30, "claude_model": 30,
              "claude_rate": 1, "claude_overloaded": 1, "claude_net": 1, "claude_error": 1}


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, "") or default).strip()


def configured() -> bool:
    return bool(_env("ANTHROPIC_API_KEY"))


def handles(model_id: str) -> bool:
    return model_id == MODEL_ID


def filter_models(models: Dict[str, Any]) -> Dict[str, Any]:
    """The list from the service, without external models that this site cannot call (no key)."""
    out = dict(models)
    ms = []
    for m in models.get("models", []):
        if m.get("kind") == "external":
            if not (handles(m["id"]) and configured()):
                continue
            m = dict(m, title="%s [%s]%s" % (m.get("title") or m["id"], _env("YTDESC_CLAUDE_MODEL", "claude-sonnet-5-5"),
                                             " - paused, a local model answers" if paused() else ""))
        ms.append(m)
    out["models"] = ms
    return out


def paused() -> bool:
    return time.time() < _paused["until"]


def _pause(err: Dict[str, str]) -> None:
    code = err.get("code", "claude_error")
    mins = float(_env("YTDESC_CLAUDE_BILLING_RETRY_MIN", "10")) if code == "claude_billing" else _PAUSE_MIN.get(code, 1)
    _paused.update(until=time.time() + mins * 60, code=code, message=err.get("message", ""))
    log.warning("Claude paused for %.0f min: %s", mins, err.get("message"))


async def _fallback_model() -> str:
    want = _env("YTDESC_CLAUDE_FALLBACK")
    if want:
        return want
    try:
        for m in (await ytd.list_models()).get("models", []):
            if m.get("kind") != "external" and m["id"] != "dummy" and not str(m.get("title", "")).endswith("[offline]"):
                return m["id"]
    except Exception:  # noqa: BLE001
        pass
    return ""


def _limit_ok(uid: str) -> bool:
    lim = int(_env("YTDESC_CLAUDE_DAILY_LIMIT", "60") or 0)
    if lim <= 0:
        return True
    today = datetime.date.today().isoformat()
    for k in [k for k in _used if not k.endswith("|" + today)]:
        _used.pop(k, None)
    return _used.get("%s|%s" % (uid, today), 0) < lim


def _count(uid: str) -> None:
    k = "%s|%s" % (uid, datetime.date.today().isoformat())
    _used[k] = _used.get(k, 0) + 1


def api_messages(history: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Dialog for the API: no empty turns, same roles merged, starts with the user."""
    out: List[Dict[str, str]] = []
    for m in history:
        role, text = m.get("role"), (m.get("content") or "").strip()
        if role not in ("user", "assistant") or not text:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": role, "content": text})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _error(status: int, body: Any) -> Dict[str, str]:
    msg = ""
    try:
        msg = (body.get("error") or {}).get("message") or ""
    except Exception:
        pass
    low = msg.lower()
    if status == 401:
        return {"code": "claude_auth", "message": "The Claude API key is not accepted by Anthropic"}
    if "credit balance" in low:
        return {"code": "claude_billing", "message": "The Claude API balance is empty: top up the credits in the Anthropic console"}
    if status == 403:
        return {"code": "claude_denied", "message": "Anthropic refused the request: " + msg}
    if status == 404:
        return {"code": "claude_model", "message": "Anthropic does not know this model: " + msg}
    if status == 429:
        return {"code": "claude_rate", "message": "Too many requests to Claude, try again in a minute"}
    if status >= 500:
        return {"code": "claude_overloaded", "message": "Claude is overloaded or unavailable, try again"}
    return {"code": "claude_error", "message": msg or ("Claude API error %d" % status)}


async def _stream(system: str, messages: List[Dict[str, str]], transport=None, max_tokens: int = 0) -> AsyncIterator[Dict[str, Any]]:
    """Yields {"text": str} pieces and, at the end, {"end": {...usage, stop_reason}}. Raises ClaudeError."""
    body: Dict[str, Any] = {
        "model": _env("YTDESC_CLAUDE_MODEL", "claude-sonnet-5-5"),
        "max_tokens": max(int(_env("YTDESC_CLAUDE_MAX_TOKENS", "2000")), int(max_tokens or 0)),   # a special context may ask for longer answers
        "stream": True,
        "messages": messages,
    }
    block: Dict[str, Any] = {"type": "text", "text": system}
    if _env("YTDESC_CLAUDE_CACHE", "1") != "0":
        block["cache_control"] = {"type": "ephemeral"}
    body["system"] = [block]
    if _env("YTDESC_CLAUDE_TEMPERATURE"):
        body["temperature"] = float(_env("YTDESC_CLAUDE_TEMPERATURE"))
    headers = {"x-api-key": _env("ANTHROPIC_API_KEY"), "anthropic-version": _env("YTDESC_CLAUDE_VERSION", "2023-06-01"),
               "content-type": "application/json"}
    url = _env("YTDESC_CLAUDE_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages"
    t = float(_env("YTDESC_CLAUDE_TIMEOUT", "90"))
    usage: Dict[str, Any] = {}
    stop = ""
    async with httpx.AsyncClient(timeout=httpx.Timeout(t, connect=15.0), transport=transport) as cl:
        async with cl.stream("POST", url, headers=headers, json=body) as r:
            if r.status_code != 200:
                raw = await r.aread()
                try:
                    j = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    j = {}
                raise ClaudeError(_error(r.status_code, j))
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except Exception:
                    continue
                k = ev.get("type")
                if k == "content_block_delta" and (ev.get("delta") or {}).get("type") == "text_delta":
                    yield {"text": ev["delta"].get("text", "")}
                elif k == "message_start":
                    usage.update((ev.get("message") or {}).get("usage") or {})
                elif k == "message_delta":
                    usage.update(ev.get("usage") or {})
                    stop = (ev.get("delta") or {}).get("stop_reason") or stop
                elif k == "error":
                    raise ClaudeError(_error(529 if (ev.get("error") or {}).get("type") == "overloaded_error" else 500, ev))
    yield {"end": {"usage": usage, "stop_reason": stop}}


class ClaudeError(Exception):
    def __init__(self, err: Dict[str, str]):
        super().__init__(err.get("message", ""))
        self.err = err


async def _fallback(user_uid, session_id, text, file_ids, why: str, resumed: bool) -> AsyncIterator[Dict[str, Any]]:
    model = await _fallback_model()
    if not model:
        yield {"type": "error", "code": _paused["code"] or "claude_error", "message": why}
        return
    yield {"type": "notice", "text": "%s Answering with the local model (%s) for now." % (why, model)}
    opts = {"model": model}
    if resumed:
        opts["resume_user"] = True
    async for ev in ytd.send_message(user_uid, session_id, text, file_ids, opts):
        yield ev


async def send(user_uid: str, session_id: str, text: str, file_ids: List[str], transport=None) -> AsyncIterator[Dict[str, Any]]:
    """Same events as ytd.send_message (+ notice): started / delta / done / error."""
    if not configured():
        async for ev in _fallback(user_uid, session_id, text, file_ids, "Claude is not configured on this site.", False):
            yield ev
        return
    if paused():
        async for ev in _fallback(user_uid, session_id, text, file_ids, _paused["message"] + ".", False):
            yield ev
        return
    if not _limit_ok(user_uid) and not re.match(r"^\s*/[A-Za-z]", text or ""):      # /commands cost nothing
        yield {"type": "error", "code": "claude_limit", "message": "The daily limit of Claude answers is reached, try tomorrow or use the local model"}
        return
    try:
        saved = await ytd.append_turn(user_uid, session_id, [{"role": "user", "text": text, "file_ids": file_ids}])
        if len(saved) == 2:                                    # a /command: the service answered it, Claude is not called
            yield {"type": "started", "user_message_id": saved[0]["id"], "assistant_message_id": saved[1]["id"], "model": ""}
            yield {"type": "delta", "text": saved[1]["parts"][0]["text"]}
            yield {"type": "done", "message": saved[1], "timecodes": [], "invalid_timecodes": []}
            return
        ctx = await ytd.build_context(user_uid, session_id)
    except ytd.YTDescError as e:
        yield {"type": "error", "code": e.code, "message": e.message}
        return
    msgs = api_messages(ctx["messages"])
    if not msgs or msgs[-1]["role"] != "user":
        yield {"type": "error", "code": "empty", "message": "nothing to answer"}
        return
    acc, end, finished, failed, started = "", {}, False, None, False
    yield {"type": "queued", "ahead": 0}
    try:
        async for ev in _stream(ctx["system_prompt"], msgs, transport, ctx.get("max_tokens", 0)):
            if "text" in ev:
                if not started:
                    started = True
                    yield {"type": "started", "user_message_id": saved[0]["id"], "assistant_message_id": "", "model": MODEL_ID}
                acc += ev["text"]
                yield {"type": "delta", "text": ev["text"]}
            else:
                end = ev["end"]
        finished = True
    except ClaudeError as e:
        failed = e.err
    except (httpx.TimeoutException, httpx.TransportError) as e:
        log.warning("claude transport error: %r", e)
        failed = {"code": "claude_net", "message": "No answer from Anthropic (network or timeout)"}
    finally:
        if acc.strip():
            meta = {"model": MODEL_ID, "claude_model": _env("YTDESC_CLAUDE_MODEL", "claude-sonnet-5-5")}
            if not finished:
                meta["cancelled"] = True
            u = end.get("usage") or {}
            if u:
                meta["usage"] = {k: v for k, v in u.items() if isinstance(v, (int, float))}
            try:
                res = await ytd.append_turn(user_uid, session_id, [{"role": "assistant", "text": acc.strip(), "meta": meta}])
            except Exception as e:  # noqa: BLE001
                log.warning("could not save the Claude answer: %r", e)
                res = None
            if finished:
                _count(user_uid)
                log.info("claude answer: %s", meta.get("usage"))
    if failed:
        if acc.strip():                                   # broke in the middle: keep what was said, report
            yield {"type": "error", **failed}
            return
        _pause(failed)                                    # nothing said yet: the local model answers this very question
        async for ev in _fallback(user_uid, session_id, text, file_ids, failed["message"] + ".", True):
            yield ev
        return
    if finished and acc.strip() and res:
        m = res[0]
        yield {"type": "done", "message": m, "timecodes": list((m.get("meta") or {}).get("timecodes") or []),
               "invalid_timecodes": list((m.get("meta") or {}).get("invalid_timecodes") or [])}
    elif finished and not acc.strip():
        yield {"type": "error", "code": "empty_answer", "message": "Claude returned an empty answer, try again"}
