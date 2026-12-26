import os
import time
import grpc
from typing import Optional, Tuple, Any, Dict, List

from grpc_health.v1 import health_pb2, health_pb2_grpc  # type: ignore

from config.ytcms.ytcms_cfg import (
    load_ytcms_config,
    YTCMS_TOKEN,
    YTCMS_DEFAULT_LANG,
    YTCMS_DEFAULT_TASK,
    YTCMS_SUBMIT_TIMEOUT,
    YTCMS_STATUS_TIMEOUT,
    YTCMS_RESULT_TIMEOUT,
    YTCMS_DIARIZE_DEFAULT,
)

from config.ytstorage.ytstorage_cfg import (
    YTSTORAGE_GRPC_ADDRESS,
    YTSTORAGE_GRPC_TLS,
    YTSTORAGE_GRPC_TOKEN,
    YTSTORAGE_PUBLIC_GRPC_ADDRESS,
    YTSTORAGE_PUBLIC_GRPC_TLS,
    YTSTORAGE_PUBLIC_GRPC_TOKEN,
)

from google.protobuf import struct_pb2

from services.ytcms.ytcms_proto import ytcms_pb2, ytcms_pb2_grpc


_YTCMS_HEALTH_TIMEOUT_SEC = float((os.getenv("YTCMS_HEALTH_TIMEOUT", "") or "0.7").strip() or "0.7")
_YTCMS_SERVER_TTL_SEC = float((os.getenv("YTCMS_SERVER_TTL", "") or "10").strip() or "10")
_last_good: Dict[str, Any] = {"addr": None, "ts": 0.0}


def split_addr(addr: str) -> Tuple[str, bool]:
    """
    "host:port" -> ("host:port", False); "grpcs://host:port" -> ("host:port", True); "grpc://host:port" -> plain
    """
    a = (addr or "").strip()
    low = a.lower()
    if low.startswith("grpcs://"):
        return a[8:], True
    if low.startswith("grpc://"):
        return a[7:], False
    return a, False


def open_channel(addr: str) -> grpc.Channel:
    """
    Channel to a ytcms server: plain text for "host:port" (local network),
    TLS for "grpcs://host:port" (remote server behind nginx).
    Optional YTCMS_TLS_CA_FILE: PEM with a custom CA (default: system/gRPC bundled roots).
    """
    target, tls = split_addr(addr)
    if not tls:
        return grpc.insecure_channel(target)
    ca_file = (os.getenv("YTCMS_TLS_CA_FILE", "") or "").strip()
    root = None
    if ca_file:
        with open(ca_file, "rb") as f:
            root = f.read()
    return grpc.secure_channel(target, grpc.ssl_channel_credentials(root_certificates=root))


def _job_storage_ref(server_addr: str) -> "ytcms_pb2.StorageRef":
    """
    Storage the ytcms server must use for this job.
    A remote server (grpcs://) cannot reach the local network address of the storage,
    so it gets the public one (YTSTORAGE_PUBLIC_GRPC_ADDRESS) when it is configured.
    Local servers keep the local address.
    """
    _, remote = split_addr(server_addr)
    if remote and YTSTORAGE_PUBLIC_GRPC_ADDRESS:
        return ytcms_pb2.StorageRef(
            address=YTSTORAGE_PUBLIC_GRPC_ADDRESS,
            tls=bool(YTSTORAGE_PUBLIC_GRPC_TLS),
            token=str(YTSTORAGE_PUBLIC_GRPC_TOKEN or ""),
        )
    return ytcms_pb2.StorageRef(
        address=str(YTSTORAGE_GRPC_ADDRESS),
        tls=bool(YTSTORAGE_GRPC_TLS),
        token=str(YTSTORAGE_GRPC_TOKEN or ""),
    )


def _auth_md() -> List[Tuple[str, str]]:
    tok = (YTCMS_TOKEN or "").strip()
    if not tok:
        return []
    return [("authorization", f"Bearer {tok}")]


def _healthcheck_addr(addr: str) -> bool:
    channel = open_channel(addr)
    try:
        stub = health_pb2_grpc.HealthStub(channel)
        md = _auth_md()

        try:
            resp = stub.Check(
                health_pb2.HealthCheckRequest(service="ytcms.v1.CaptionsService"),
                metadata=md,
                timeout=_YTCMS_HEALTH_TIMEOUT_SEC,
            )
            if resp.status == health_pb2.HealthCheckResponse.SERVING:
                return True
        except Exception:
            pass

        try:
            resp2 = stub.Check(
                health_pb2.HealthCheckRequest(service=""),
                metadata=md,
               timeout=_YTCMS_HEALTH_TIMEOUT_SEC,
            )
            return resp2.status == health_pb2.HealthCheckResponse.SERVING
        except Exception:
            return False
    finally:
        try:
            channel.close()
        except Exception:
            pass


def pick_ytcms_server_addr() -> str:
    cfg = load_ytcms_config()
    servers = list(cfg.servers or [])
    if not servers:
        return f"{cfg.host}:{cfg.port}"

    now = time.time()
    cached = _last_good.get("addr")
    ts = float(_last_good.get("ts") or 0.0)
    if cached and (now - ts) < _YTCMS_SERVER_TTL_SEC:
        return str(cached)

    for s in servers:
        addr = s.target
        try:
            if _healthcheck_addr(addr):
                _last_good["addr"] = addr
                _last_good["ts"] = now
                return addr
        except Exception:
            continue

    addr0 = servers[0].target
    _last_good["addr"] = addr0
    _last_good["ts"] = now
    return addr0


def submit_storage_job(
    *,
    video_id: str,
    storage_rel: str,
    lang: Optional[str] = None,
    task: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    submit_timeout: float = YTCMS_SUBMIT_TIMEOUT,
    diarize: Optional[bool] = None,
    num_speakers: Optional[int] = None,
    diarize_model: Optional[str] = None,
    asr_profile: Optional[str] = None,
    glossary: Optional[bool] = None,
    glossary_title: Optional[str] = None,
) -> Tuple[str, str]:
    addr = pick_ytcms_server_addr()
    lang2 = (lang or YTCMS_DEFAULT_LANG).strip() or "auto"
    task2 = (task or YTCMS_DEFAULT_TASK).strip() or "transcribe"

    storage_rel_n = (storage_rel or "").replace("\\", "/").strip().lstrip("/")
    source_rel_path = f"{storage_rel_n}/original.webm"
    output_base_rel_dir = f"{storage_rel_n}/captions"

    idem = (idempotency_key or f"yurtube:{video_id}:{task2}:{lang2}:{source_rel_path}").strip()
    if diarize_model and not idempotency_key:
        # another speaker model must not be swallowed by an earlier job for the same video
        idem = f"{idem}:dz={diarize_model}"
    hard = (asr_profile or "").strip().lower() == "hard"
    if hard and not idempotency_key:
        # another recognition profile must not be swallowed by an earlier job for the same video
        idem = f"{idem}:asr=hard"

    want_glossary = bool(glossary)
    if want_glossary and not idempotency_key:
        idem = f"{idem}:gl=1"

    # Speaker diarization is requested through the "options" Struct of SubmitJobRequest.
    # None -> project default (YTCMS_DIARIZE_DEFAULT). A service without diarization simply ignores it.
    want_diarize = YTCMS_DIARIZE_DEFAULT if diarize is None else bool(diarize)
    options = struct_pb2.Struct()
    if want_diarize:
        options.update({"diarize": True})
        if num_speakers and int(num_speakers) > 0:
            options.update({"num_speakers": int(num_speakers)})
        if diarize_model:
            options.update({"diarize_model": str(diarize_model)})

    if want_glossary:
        # terms of the glossary of the ytcms server are put in place of similar-sounding words (the last step)
        options.update({"glossary": True})
        if glossary_title:
            options.update({"glossary_title": str(glossary_title)[:300]})

    if hard:
        # poor audio: no text carry-over between windows, temperature retries, audio clean-up, second pass over
        # the gaps (the service defines what exactly the profile does; an old service ignores the key)
        options.update({"asr_profile": "hard"})

    md = _auth_md()
    channel = open_channel(addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)

    try:
        req = ytcms_pb2.SubmitJobRequest(
            video_id=video_id,
            idempotency_key=idem,
            lang=lang2,
            task=task2,
            source=ytcms_pb2.SourceRef(
                storage=_job_storage_ref(addr),
                rel_path=source_rel_path,
                mime="video/webm",
                filename="original.webm",
            ),
            output=ytcms_pb2.OutputRef(
                storage=_job_storage_ref(addr),
                base_rel_dir=output_base_rel_dir,
            ),
            options=options,
        )

        ack = stub.SubmitJob(req, metadata=md, timeout=submit_timeout)
        if not ack.accepted:
            raise RuntimeError(f"Submit rejected: {ack.message}")
        if not ack.job_id:
            raise RuntimeError("Submit returned empty job_id")

        return ack.job_id, addr
    finally:
        try:
            channel.close()
        except Exception:
            pass


def submit_label_job(
    *,
    video_id: str,
    storage_rel: str,
    vtt_rel: str,
    num_speakers: Optional[int] = None,
    diarize_model: Optional[str] = None,
    submit_timeout: float = YTCMS_SUBMIT_TIMEOUT,
) -> Tuple[str, str]:
    """
    Add speaker tags to EXISTING captions without re-running Whisper (text of the cues is never changed,
    so manual edits are preserved). The file is rewritten in place; its very first version is kept once
    as "<name>.orig.vtt" next to it.
    """
    addr = pick_ytcms_server_addr()

    storage_rel_n = (storage_rel or "").replace("\\", "/").strip().lstrip("/")
    vtt_rel_n = (vtt_rel or "").replace("\\", "/").strip().lstrip("/")
    if not vtt_rel_n.lower().endswith(".vtt"):
        raise ValueError("captions path must end with .vtt")
    stem = vtt_rel_n[:-4]

    options = struct_pb2.Struct()
    options.update({
        "diarize_mode": "label",
        "label_vtt_rel_path": vtt_rel_n,
        "label_out_rel_path": vtt_rel_n,
        "allow_overwrite": True,
        "backup_rel_path": f"{stem}.orig.vtt",
    })
    if num_speakers and int(num_speakers) > 0:
        options.update({"num_speakers": int(num_speakers)})
    if diarize_model:
        options.update({"diarize_model": str(diarize_model)})

    storage_ref = _job_storage_ref(addr)
    channel = open_channel(addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)
    try:
        req = ytcms_pb2.SubmitJobRequest(
            video_id=video_id,
            # unique key: a new labelling run must never be merged with an earlier job
            idempotency_key=f"yurtube:{video_id}:label:{vtt_rel_n}:{int(time.time())}",
            lang="auto",
            task="transcribe",
            source=ytcms_pb2.SourceRef(
                storage=storage_ref,
                rel_path=f"{storage_rel_n}/original.webm",
                mime="video/webm",
                filename="original.webm",
            ),
            output=ytcms_pb2.OutputRef(storage=storage_ref, base_rel_dir=os.path.dirname(vtt_rel_n)),
            options=options,
        )
        ack = stub.SubmitJob(req, metadata=_auth_md(), timeout=submit_timeout)
        if not ack.accepted:
            raise RuntimeError(f"Submit rejected: {ack.message}")
        if not ack.job_id:
            raise RuntimeError("Submit returned empty job_id")
        return ack.job_id, addr
    finally:
        try:
            channel.close()
        except Exception:
            pass


def submit_normalize_job(
    *,
    video_id: str,
    storage_rel: str,
    vtt_rel: str,
    submit_timeout: float = YTCMS_SUBMIT_TIMEOUT,
) -> Tuple[str, str]:
    """
    Clean up hand-edited captions on the ytcms side: "+"/"-" cues are placed on the audio, long cues are split
    into short ones, overlaps are removed. The file is rewritten in place; the version before the run is kept
    as "<name>.prenorm.vtt" (overwritten by every run: it is always "the text as it was before the last run").
    """
    addr = pick_ytcms_server_addr()

    storage_rel_n = (storage_rel or "").replace("\\", "/").strip().lstrip("/")
    vtt_rel_n = (vtt_rel or "").replace("\\", "/").strip().lstrip("/")
    if not vtt_rel_n.lower().endswith(".vtt"):
        raise ValueError("captions path must end with .vtt")
    stem = vtt_rel_n[:-4]

    options = struct_pb2.Struct()
    options.update({
        "diarize_mode": "normalize",
        "label_vtt_rel_path": vtt_rel_n,
        "label_out_rel_path": vtt_rel_n,
        "allow_overwrite": True,
        "backup_rel_path": f"{stem}.prenorm.vtt",
    })

    storage_ref = _job_storage_ref(addr)
    channel = open_channel(addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)
    try:
        req = ytcms_pb2.SubmitJobRequest(
            video_id=video_id,
            idempotency_key=f"yurtube:{video_id}:normalize:{vtt_rel_n}:{int(time.time())}",
            lang="auto",
            task="transcribe",
            source=ytcms_pb2.SourceRef(
                storage=storage_ref,
                rel_path=f"{storage_rel_n}/original.webm",
                mime="video/webm",
                filename="original.webm",
            ),
            output=ytcms_pb2.OutputRef(storage=storage_ref, base_rel_dir=os.path.dirname(vtt_rel_n)),
            options=options,
        )
        ack = stub.SubmitJob(req, metadata=_auth_md(), timeout=submit_timeout)
        if not ack.accepted:
            raise RuntimeError(f"Submit rejected: {ack.message}")
        if not ack.job_id:
            raise RuntimeError("Submit returned empty job_id")
        return ack.job_id, addr
    finally:
        try:
            channel.close()
        except Exception:
            pass


def submit_glossary_job(
    *,
    video_id: str,
    storage_rel: str,
    vtt_rel: str,
    title: str = "",
    submit_timeout: float = YTCMS_SUBMIT_TIMEOUT,
) -> Tuple[str, str]:
    """
    Corrects the terms of the captions by the glossary of the ytcms server (text only, no audio). The file is
    rewritten in place; the version before the run is kept as "<name>.preglos.vtt". An old ytcms without the glossary
    rejects the job ("unknown diarize_mode"), a server with an empty glossary too.
    """
    addr = pick_ytcms_server_addr()

    storage_rel_n = (storage_rel or "").replace("\\", "/").strip().lstrip("/")
    vtt_rel_n = (vtt_rel or "").replace("\\", "/").strip().lstrip("/")
    if not vtt_rel_n.lower().endswith(".vtt"):
        raise ValueError("captions path must end with .vtt")
    stem = vtt_rel_n[:-4]

    options = struct_pb2.Struct()
    options.update({
        "diarize_mode": "glossary",
        "label_vtt_rel_path": vtt_rel_n,
        "label_out_rel_path": vtt_rel_n,
        "allow_overwrite": True,
        "backup_rel_path": f"{stem}.preglos.vtt",
    })
    if title:
        options.update({"glossary_title": str(title)[:300]})

    storage_ref = _job_storage_ref(addr)
    channel = open_channel(addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)
    try:
        req = ytcms_pb2.SubmitJobRequest(
            video_id=video_id,
            idempotency_key=f"yurtube:{video_id}:glossary:{vtt_rel_n}:{int(time.time())}",
            lang="auto",
            task="transcribe",
            source=ytcms_pb2.SourceRef(
                storage=storage_ref,
                rel_path=f"{storage_rel_n}/original.webm",
                mime="video/webm",
                filename="original.webm",
            ),
            output=ytcms_pb2.OutputRef(storage=storage_ref, base_rel_dir=os.path.dirname(vtt_rel_n)),
            options=options,
        )
        ack = stub.SubmitJob(req, metadata=_auth_md(), timeout=submit_timeout)
        if not ack.accepted:
            raise RuntimeError(f"Submit rejected: {ack.message}")
        if not ack.job_id:
            raise RuntimeError("Submit returned empty job_id")
        return ack.job_id, addr
    finally:
        try:
            channel.close()
        except Exception:
            pass


def get_status(*, job_id: str, server_addr: str, timeout: float = YTCMS_STATUS_TIMEOUT) -> ytcms_pb2.JobStatus:
    md = _auth_md()
    channel = open_channel(server_addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)
    try:
        rep = stub.GetStatus(ytcms_pb2.GetStatusRequest(job_id=job_id), metadata=md, timeout=timeout)
        return rep.status
    finally:
        try:
            channel.close()
        except Exception:
            pass


def get_result(*, job_id: str, server_addr: str, timeout: float = YTCMS_RESULT_TIMEOUT) -> ytcms_pb2.JobResult:
    md = _auth_md()
    channel = open_channel(server_addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)
    try:
        return stub.GetResult(ytcms_pb2.GetResultRequest(job_id=job_id), metadata=md, timeout=timeout)
    finally:
        try:
            channel.close()
        except Exception:
            pass


def cancel_job(*, job_id: str, server_addr: str, timeout: float = 15.0) -> Tuple[bool, str]:
    """
    Cancels a job on the ytcms server: queued -> removed from the queue, running -> stops at the next check.
    Returns (ok, state): state is CANCELED / PROCESSING (stopping) / the state of a job that cannot be canceled.
    An older ytcms without CancelJob raises RuntimeError.
    """
    md = _auth_md()
    channel = open_channel(server_addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)
    try:
        rep = stub.CancelJob(ytcms_pb2.CancelJobRequest(job_id=job_id), metadata=md, timeout=timeout)
        return bool(rep.ok), str(rep.state or "")
    except grpc.RpcError as e:
        if e.code() == grpc.StatusCode.UNIMPLEMENTED:
            raise RuntimeError("this ytcms server does not support cancel: update it")
        raise
    finally:
        try:
            channel.close()
        except Exception:
            pass


def delete_captions(*, storage_rel: str, server_addr: Optional[str] = None, timeout: float = 30.0) -> None:
    addr = server_addr or pick_ytcms_server_addr()
    md = _auth_md()
    channel = open_channel(addr)
    stub = ytcms_pb2_grpc.CaptionsServiceStub(channel)

    storage_rel_n = (storage_rel or "").replace("\\", "/").strip().lstrip("/")
    try:
        rep = stub.DeleteCaptions(
            ytcms_pb2.DeleteCaptionsRequest(
                storage=_job_storage_ref(addr),
                storage_rel=storage_rel_n,
            ),
            metadata=md,
            timeout=timeout,
        )
        if not rep.ok:
            raise RuntimeError(rep.message or "DeleteCaptions failed")
    finally:
        try:
            channel.close()
        except Exception:
            pass


def poll_until_done(
    *,
    job_id: str,
    server_addr: str,
    timeout_sec: float = 600.0,
    poll_interval_sec: float = 1.0,
) -> ytcms_pb2.JobResult:
    deadline = time.time() + float(timeout_sec)
    while time.time() < deadline:
        st = get_status(job_id=job_id, server_addr=server_addr)
        if st.state in (st.DONE, st.FAILED, st.CANCELED):
            break
        time.sleep(float(poll_interval_sec))
    return get_result(job_id=job_id, server_addr=server_addr)