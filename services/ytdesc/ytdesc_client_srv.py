from __future__ import annotations

import asyncio
import os
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import grpc
from google.protobuf import json_format
from grpc_health.v1 import health_pb2, health_pb2_grpc  # type: ignore

from config.ytdesc.ytdesc_cfg import YTDescServer, load_ytdesc_config
from config.ytstorage.ytstorage_cfg import (
    YTSTORAGE_GRPC_ADDRESS,
    YTSTORAGE_GRPC_TLS,
    YTSTORAGE_GRPC_TOKEN,
    YTSTORAGE_PUBLIC_GRPC_ADDRESS,
    YTSTORAGE_PUBLIC_GRPC_TLS,
    YTSTORAGE_PUBLIC_GRPC_TOKEN,
)

try:
    from services.ytdesc.ytdesc_proto import ytdesc_pb2 as pb, ytdesc_pb2_grpc as pbg  # type: ignore
except Exception:  # stubs not generated
    pb = None
    pbg = None


_HEALTH_TIMEOUT_SEC = float((os.getenv("YTDESC_HEALTH_TIMEOUT", "") or "0.7").strip() or "0.7")
_SERVER_TTL_SEC = float((os.getenv("YTDESC_SERVER_TTL", "") or "10").strip() or "10")
_RPC_TIMEOUT_SEC = float((os.getenv("YTDESC_RPC_TIMEOUT", "") or "30").strip() or "30")
_CHUNK = 256 * 1024
_MAX_MSG = 8 * 1024 * 1024

_last_good: Dict[str, Any] = {"server": None, "ts": 0.0, "up": True}


class YTDescError(Exception):
    """Service error with a stable code for the HTTP layer."""

    def __init__(self, code: str, message: str, http: int = 502):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http = http


_HTTP = {
    grpc.StatusCode.NOT_FOUND: ("not_found", 404),
    grpc.StatusCode.INVALID_ARGUMENT: ("invalid", 400),
    grpc.StatusCode.RESOURCE_EXHAUSTED: ("limit", 429),
    grpc.StatusCode.FAILED_PRECONDITION: ("precondition", 409),
    grpc.StatusCode.UNAUTHENTICATED: ("service_auth", 502),
    grpc.StatusCode.UNAVAILABLE: ("unavailable", 503),
    grpc.StatusCode.DEADLINE_EXCEEDED: ("timeout", 504),
}


def _wrap(e: grpc.aio.AioRpcError) -> YTDescError:
    code, http = _HTTP.get(e.code(), ("error", 502))
    return YTDescError(code, e.details() or str(e.code()), http)


def is_enabled() -> bool:
    return load_ytdesc_config().enabled and pb is not None


def _auth_md(token: Optional[str]) -> List[Tuple[str, str]]:
    tok = (token or "").strip()
    return [("authorization", f"Bearer {tok}")] if tok else []


def _open_channel(server: YTDescServer):
    opts = [("grpc.max_receive_message_length", _MAX_MSG), ("grpc.max_send_message_length", _MAX_MSG)]
    if not server.tls:
        return grpc.aio.insecure_channel(f"{server.host}:{server.port}", options=opts)
    ca_file = (os.getenv("YTDESC_TLS_CA_FILE", "") or "").strip()
    root = None
    if ca_file:
        with open(ca_file, "rb") as f:
            root = f.read()
    return grpc.aio.secure_channel(
        f"{server.host}:{server.port}", grpc.ssl_channel_credentials(root_certificates=root), options=opts)


async def _healthcheck(server: YTDescServer) -> bool:
    channel = _open_channel(server)
    try:
        stub = health_pb2_grpc.HealthStub(channel)
        for svc in ("ytdesc.v1.Ask", ""):
            try:
                r = await stub.Check(health_pb2.HealthCheckRequest(service=svc),
                                     metadata=_auth_md(server.token), timeout=_HEALTH_TIMEOUT_SEC)
                if r.status == health_pb2.HealthCheckResponse.SERVING:
                    return True
            except Exception:
                continue
        return False
    finally:
        await channel.close()


async def pick_server() -> YTDescServer:
    """First healthy server (cached for a few seconds). NOTE: sessions live on the server that created them."""
    servers = list(load_ytdesc_config().servers)
    if not servers:
        raise YTDescError("disabled", "YTDESC_SERVERS is not configured", 503)
    now = time.time()
    cached = _last_good.get("server")
    if cached and (now - float(_last_good.get("ts") or 0.0)) < _SERVER_TTL_SEC:
        return cached
    for s in servers:
        if await _healthcheck(s):
            _last_good.update(server=s, ts=now, up=True)
            return s
    _last_good.update(server=servers[0], ts=now, up=False)
    return servers[0]


async def available() -> bool:
    """True when some configured server answers its health check (the same few-seconds cache as pick_server)."""
    try:
        await pick_server()
    except YTDescError:
        return False
    return bool(_last_good.get("up", True))


class _Conn:
    """async with _Conn() as (stub, md): one channel per call, always closed."""

    def __init__(self, server: Optional[YTDescServer] = None):
        self._fixed = server

    async def __aenter__(self):
        if pb is None:
            raise YTDescError("no_stubs", "ytdesc protobuf stubs not found", 500)
        self.server = self._fixed or await pick_server()
        self.channel = _open_channel(self.server)
        return pbg.AskStub(self.channel), _auth_md(self.server.token)

    async def __aexit__(self, *exc):
        await self.channel.close()


def _session_dict(s) -> Dict[str, Any]:
    return {
        "session_id": s.session_id, "user_uid": s.user_uid, "video_id": s.video_id, "model": s.model,
        "title": s.title, "description_hash": s.description_hash, "created_at": s.created_at,
        "updated_at": s.updated_at, "message_count": s.message_count,
    }


def _message_dict(m) -> Dict[str, Any]:
    parts: List[Dict[str, Any]] = []
    for p in m.parts:
        k = p.WhichOneof("kind")
        if k == "text":
            parts.append({"type": "text", "text": p.text})
        elif k == "attachment":
            a = p.attachment
            parts.append({"type": "attachment", "file_id": a.file_id, "name": a.name,
                          "content_type": a.content_type, "size": a.size})
    meta = json_format.MessageToDict(m.meta) if len(m.meta.fields) else {}
    return {"id": m.id, "role": m.role, "ts": m.ts, "parts": parts, "meta": meta}


# ------------------------------------------------------------------ calls

async def list_models() -> Dict[str, Any]:
    try:
        async with _Conn() as (stub, md):
            r = await stub.ListModels(pb.ListModelsRequest(), metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return {
                "models": [{"id": m.id, "title": m.title, "kind": m.kind, "is_default": m.is_default} for m in r.models],
                "limits": json_format.MessageToDict(r.meta),
            }
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def has_description(video_id: str, description_hash: str) -> bool:
    try:
        async with _Conn() as (stub, md):
            r = await stub.HasDescription(
                pb.HasDescriptionRequest(video_id=video_id, description_hash=description_hash),
                metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return bool(r.present)
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def put_description(video_id: str, expected_hash: str, items: AsyncIterator[Tuple[str, Any]]) -> Dict[str, Any]:
    """items yields ("file", relpath) and ("data", bytes) in order."""

    async def gen():
        yield pb.PutDescriptionMessage(header=pb.PutDescriptionHeader(video_id=video_id, expected_hash=expected_hash))
        async for kind, val in items:
            if kind == "file":
                yield pb.PutDescriptionMessage(file=pb.PutDescriptionFile(path=val))
            else:
                yield pb.PutDescriptionMessage(data=val)

    try:
        async with _Conn() as (stub, md):
            r = await stub.PutDescription(gen(), metadata=md, timeout=max(_RPC_TIMEOUT_SEC, 300))
            return {"description_hash": r.description_hash, "files": r.files, "bytes": r.bytes,
                    "already_present": r.already_present}
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def create_session(user_uid: str, video_id: str, description_hash: str, model: str = "", title: str = "") -> Dict[str, Any]:
    try:
        async with _Conn() as (stub, md):
            s = await stub.CreateSession(
                pb.CreateSessionRequest(user_uid=user_uid, video_id=video_id, description_hash=description_hash,
                                        model=model or "", title=title or ""),
                metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return _session_dict(s)
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def list_sessions(user_uid: str, video_id: str = "") -> List[Dict[str, Any]]:
    try:
        async with _Conn() as (stub, md):
            r = await stub.ListSessions(pb.ListSessionsRequest(user_uid=user_uid, video_id=video_id),
                                        metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return [_session_dict(s) for s in r.sessions]
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def get_session(user_uid: str, session_id: str) -> Dict[str, Any]:
    try:
        async with _Conn() as (stub, md):
            s = await stub.GetSession(pb.GetSessionRequest(session_id=session_id, user_uid=user_uid),
                                      metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return _session_dict(s)
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def get_history(user_uid: str, session_id: str, limit: int = 0) -> List[Dict[str, Any]]:
    try:
        async with _Conn() as (stub, md):
            r = await stub.GetHistory(pb.GetHistoryRequest(session_id=session_id, user_uid=user_uid, limit=limit),
                                      metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return [_message_dict(m) for m in r.messages]
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def delete_session(user_uid: str, session_id: str) -> int:
    try:
        async with _Conn() as (stub, md):
            r = await stub.DeleteSession(pb.DeleteSessionRequest(session_id=session_id, user_uid=user_uid),
                                         metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return int(r.deleted)
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def delete_sessions(user_uid: str = "", video_id: str = "", drop_description: bool = False) -> int:
    """Used when a video or a user is deleted."""
    try:
        async with _Conn() as (stub, md):
            r = await stub.DeleteSessions(
                pb.DeleteSessionsRequest(user_uid=user_uid, video_id=video_id, drop_description=drop_description),
                metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return int(r.deleted)
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def put_file(user_uid: str, session_id: str, name: str, content_type: str,
                   chunks: AsyncIterator[bytes]) -> Dict[str, Any]:
    async def gen():
        yield pb.PutFileMessage(header=pb.PutFileHeader(
            session_id=session_id, user_uid=user_uid, name=name, content_type=content_type or ""))
        async for ch in chunks:
            if ch:
                yield pb.PutFileMessage(data=ch)

    try:
        async with _Conn() as (stub, md):
            f = await stub.PutFile(gen(), metadata=md, timeout=max(_RPC_TIMEOUT_SEC, 600))
            return {"file_id": f.file_id, "name": f.name, "content_type": f.content_type,
                    "size": f.size, "sha256": f.sha256}
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def get_file(user_uid: str, session_id: str, file_id: str) -> AsyncIterator[Tuple[str, Any]]:
    """Yields ("info", dict) first, then ("data", bytes)."""
    try:
        async with _Conn() as (stub, md):
            call = stub.GetFile(pb.GetFileRequest(session_id=session_id, user_uid=user_uid, file_id=file_id),
                                metadata=md)
            first = True
            async for ch in call:
                if first:
                    first = False
                    i = ch.info
                    yield "info", {"file_id": i.file_id, "name": i.name, "content_type": i.content_type, "size": i.size}
                if ch.data:
                    yield "data", ch.data
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def export_session(user_uid: str, session_id: str) -> AsyncIterator[Tuple[str, Any]]:
    """Yields ("name", str) first, then ("data", bytes)."""
    try:
        async with _Conn() as (stub, md):
            call = stub.ExportSession(pb.ExportSessionRequest(session_id=session_id, user_uid=user_uid), metadata=md)
            first = True
            async for ch in call:
                if first:
                    first = False
                    yield "name", ch.filename or "session.zip"
                if ch.data:
                    yield "data", ch.data
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def build_context(user_uid: str, session_id: str) -> Dict[str, Any]:
    """For models called by the site itself: system prompt (rules + video knowledge) and the dialog as plain text."""
    try:
        async with _Conn() as (stub, md):
            r = await stub.BuildContext(pb.BuildContextRequest(session_id=session_id, user_uid=user_uid),
                                        metadata=md, timeout=_RPC_TIMEOUT_SEC)
            meta = json_format.MessageToDict(r.meta)
            return {"system_prompt": r.system_prompt, "messages": meta.get("messages") or [], "duration_sec": r.duration_sec,
                    "max_tokens": int(meta.get("max_tokens") or 0), "profiles": meta.get("profiles") or []}
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def append_turn(user_uid: str, session_id: str, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Saves messages made outside the service. messages: [{"role", "text", "file_ids": [], "meta": {}}]."""
    out = []
    for m in messages:
        parts = []
        if m.get("text"):
            parts.append(pb.Part(text=m["text"]))
        for fid in m.get("file_ids") or []:
            parts.append(pb.Part(attachment=pb.AttachmentRef(file_id=fid)))
        nm = pb.NewMessage(role=m["role"], parts=parts)
        if m.get("meta"):
            json_format.ParseDict(m["meta"], nm.meta)
        out.append(nm)
    try:
        async with _Conn() as (stub, md):
            r = await stub.AppendTurn(pb.AppendTurnRequest(session_id=session_id, user_uid=user_uid, messages=out),
                                      metadata=md, timeout=_RPC_TIMEOUT_SEC)
            return [_message_dict(x) for x in r.messages]
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def send_message(user_uid: str, session_id: str, text: str, file_ids: List[str],
                       options: Optional[Dict[str, Any]] = None) -> AsyncIterator[Dict[str, Any]]:
    """Yields chat events as dicts: queued / started / delta / done / error.
    options: {"model": id} answers this one message with another model, {"resume_user": True} = the user message is already saved."""
    parts = []
    if text:
        parts.append(pb.Part(text=text))
    for fid in file_ids or []:
        parts.append(pb.Part(attachment=pb.AttachmentRef(file_id=fid)))
    try:
        async with _Conn() as (stub, md):
            req = pb.SendMessageRequest(session_id=session_id, user_uid=user_uid, parts=parts)
            if options:
                json_format.ParseDict(options, req.options)
            call = stub.SendMessage(req, metadata=md)
            try:
                async for ev in call:
                    k = ev.WhichOneof("event")
                    if k == "queued":
                        yield {"type": "queued", "ahead": ev.queued.ahead}
                    elif k == "started":
                        yield {"type": "started", "user_message_id": ev.started.user_message_id,
                               "assistant_message_id": ev.started.assistant_message_id, "model": ev.started.model}
                    elif k == "delta":
                        yield {"type": "delta", "text": ev.delta.text}
                    elif k == "ping":
                        yield {"type": "ping"}      # keeps the browser and the proxies from cutting a silent stream
                    elif k == "done":
                        yield {"type": "done", "message": _message_dict(ev.done.message),
                               "timecodes": list(ev.done.timecodes), "invalid_timecodes": list(ev.done.invalid_timecodes)}
                    elif k == "error":
                        yield {"type": "error", "code": ev.error.code, "message": ev.error.message}
            finally:
                # browser went away / generator closed: stop generation on the service
                call.cancel()
    except grpc.aio.AioRpcError as e:
        if e.code() == grpc.StatusCode.CANCELLED:
            return
        w = _wrap(e)
        yield {"type": "error", "code": w.code, "message": w.message}


async def generate_description(video_id: str, title: str, author_description: str, lang: str, duration_sec: float,
                               files: List[Tuple[str, bytes]], model: str = "") -> AsyncIterator[Dict[str, Any]]:
    """
    Asks the service to generate the description from the given input files [(path, bytes)].
    Yields dicts: queued / progress / chunk (filename, data) / done / error.
    """
    req = pb.GenerateDescriptionRequest(
        video_id=video_id, title=title or "", author_description=author_description or "", lang=lang or "",
        duration_sec=float(duration_sec or 0), model=model or "",
        files=[pb.InputFile(path=p, data=d) for p, d in files])
    try:
        async with _Conn() as (stub, md):
            call = stub.GenerateDescription(req, metadata=md)   # no deadline: a long video takes minutes
            try:
                async for ev in call:
                    k = ev.WhichOneof("event")
                    if k == "queued":
                        yield {"type": "queued", "ahead": ev.queued.ahead}
                    elif k == "progress":
                        p = ev.progress
                        yield {"type": "progress", "stage": p.stage, "done": p.done, "total": p.total, "message": p.message}
                    elif k == "chunk":
                        yield {"type": "chunk", "filename": ev.chunk.filename, "data": ev.chunk.data}
                    elif k == "done":
                        yield {"type": "done", "files": ev.done.files, "windows": ev.done.windows,
                               "model": ev.done.model, "seconds": ev.done.seconds}
                    elif k == "error":
                        yield {"type": "error", "code": ev.error.code, "message": ev.error.message}
            finally:
                call.cancel()   # browser went away: stop the job on the service
    except grpc.aio.AioRpcError as e:
        if e.code() == grpc.StatusCode.CANCELLED:
            return
        w = _wrap(e)
        yield {"type": "error", "code": w.code, "message": w.message}


# ------------------------------------------------------------------ background jobs (the service works on its own)

_STATES = {0: "unknown", 1: "queued", 2: "running", 3: "done", 4: "failed", 5: "canceled"}


def _job_dict(j) -> Dict[str, Any]:
    return {"job_id": j.job_id, "video_id": j.video_id, "state": _STATES.get(int(j.state), "unknown"), "stage": j.stage,
            "done": j.done, "total": j.total, "percent": j.percent, "message": j.message, "error_code": j.error_code,
            "error_message": j.error_message, "created_at": j.created_at, "updated_at": j.updated_at,
            "result_bytes": j.result_bytes, "model": j.model, "queue_ahead": j.queue_ahead}


def _storage_ref_for(server: YTDescServer) -> Tuple[str, bool, str]:
    """
    Where the service takes the video from. A remote service (grpcs://) cannot reach the local network address of the
    storage, so it gets the public one (YTSTORAGE_PUBLIC_GRPC_*), exactly as ytcms does. Empty address = text-only job.
    """
    if server.tls:
        if YTSTORAGE_PUBLIC_GRPC_ADDRESS:
            return YTSTORAGE_PUBLIC_GRPC_ADDRESS, bool(YTSTORAGE_PUBLIC_GRPC_TLS), str(YTSTORAGE_PUBLIC_GRPC_TOKEN or "")
        return "", False, ""
    return str(YTSTORAGE_GRPC_ADDRESS or ""), bool(YTSTORAGE_GRPC_TLS), str(YTSTORAGE_GRPC_TOKEN or "")


async def submit_job(video_id: str, title: str, author_description: str, lang: str, duration_sec: float,
                     vtt: bytes, video_rel_path: str, model: str = "", force: bool = False) -> Tuple[str, bool, str]:
    """-> (job_id, reused, server target). The job lives on the server that accepted it."""
    try:
        server = await pick_server()
        addr, tls, token = _storage_ref_for(server) if video_rel_path else ("", False, "")
        req = pb.SubmitJobRequest(
            video_id=video_id, title=title or "", author_description=author_description or "", lang=lang or "",
            duration_sec=float(duration_sec or 0), model=model or "",
            files=[pb.InputFile(path="transcript.vtt", data=vtt)],
            storage=pb.StorageRef(address=addr, tls=tls, token=token), video_rel_path=video_rel_path if addr else "",
            force=bool(force))
        async with _Conn(server) as (stub, md):
            ack = await stub.SubmitJob(req, metadata=md, timeout=_RPC_TIMEOUT_SEC)
        return ack.job_id, bool(ack.reused), server.target
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


def _server_by_target(target: str) -> Optional[YTDescServer]:
    for s in load_ytdesc_config().servers:
        if s.target == target:
            return s
    return None


async def list_jobs(video_id: str = "") -> List[Dict[str, Any]]:
    """Jobs of this engine on every configured server (an unreachable server is skipped). Each dict has "server"."""
    out: List[Dict[str, Any]] = []
    for s in load_ytdesc_config().servers:
        try:
            async with _Conn(s) as (stub, md):
                r = await stub.ListJobs(pb.ListJobsRequest(video_id=video_id), metadata=md, timeout=_RPC_TIMEOUT_SEC)
            for j in r.jobs:
                d = _job_dict(j)
                d["server"] = s.target
                out.append(d)
        except (grpc.aio.AioRpcError, YTDescError):
            continue
        except Exception:
            continue
    return out


async def fetch_job_result(server_target: str, job_id: str, attempts: int = 6) -> bytes:
    """Downloads the result zip; a broken connection continues from the byte already received."""
    s = _server_by_target(server_target)
    if s is None:
        raise YTDescError("unavailable", "server is not configured any more", 503)
    buf = bytearray()
    last: Optional[Exception] = None
    for i in range(attempts):
        try:
            async with _Conn(s) as (stub, md):
                call = stub.GetJobResult(pb.JobResultRequest(job_id=job_id, offset=len(buf)), metadata=md)
                total = None
                async for ch in call:
                    total = ch.total
                    buf += ch.data
                if total is not None and len(buf) >= total:
                    return bytes(buf)
                if total is None and buf:
                    return bytes(buf)
        except grpc.aio.AioRpcError as e:
            if e.code() in (grpc.StatusCode.NOT_FOUND, grpc.StatusCode.FAILED_PRECONDITION, grpc.StatusCode.UNAUTHENTICATED):
                raise _wrap(e)
            last = e
        await asyncio.sleep(min(2 * (i + 1), 10))
    raise YTDescError("unavailable", "cannot download the result: %s" % (last,), 503)


async def ack_job(server_target: str, job_id: str) -> None:
    s = _server_by_target(server_target)
    if s is None:
        return
    try:
        async with _Conn(s) as (stub, md):
            await stub.AckJob(pb.AckJobRequest(job_id=job_id), metadata=md, timeout=_RPC_TIMEOUT_SEC)
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)


async def cancel_job(server_target: str, job_id: str) -> None:
    s = _server_by_target(server_target)
    if s is None:
        return
    try:
        async with _Conn(s) as (stub, md):
            await stub.CancelJob(pb.CancelJobRequest(job_id=job_id), metadata=md, timeout=_RPC_TIMEOUT_SEC)
    except grpc.aio.AioRpcError as e:
        raise _wrap(e)
