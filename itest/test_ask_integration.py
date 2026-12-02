"""Engine <-> real ytdesc service, in-process: routes, CSRF, NDJSON stream, files, export, access rules."""
import json
import os
import sys
import tempfile

os.environ.setdefault("DATABASE_URL", "postgresql://x:x@127.0.0.1/x")
os.environ.setdefault("SECRET_KEY", "test")
sys.path.insert(0, "/home/claude/yt/src")
os.chdir("/home/claude/yt/src")

import grpc  # noqa: E402
import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

TOK = "engineTok-123456"

# ---- real ytdesc service as a separate process (it has its own config/services packages) ----
import atexit  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402


def _start_service():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    env = dict(os.environ, YTDESC_BIND_PORT=str(port), YTDESC_TOKENS="yurtube=" + TOK,
               YTDESC_DATA_DIR=tempfile.mkdtemp(), YTDESC_DUMMY_DELAY_MS="0", YTDESC_MODELS="dummy,claude")
    p = subprocess.Popen(["/home/claude/ytdesc/.venv/bin/python", "main.py"], cwd="/home/claude/ytdesc", env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    atexit.register(p.kill)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return p, port
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("service did not start")


PROC, PORT = _start_service()
os.environ["YTDESC_SERVERS"] = "grpc://127.0.0.1:%d@%s" % (PORT, TOK)

import types  # noqa: E402
_pkg = types.ModuleType('routes'); _pkg.__path__ = ['/home/claude/yt/src/routes']; sys.modules['routes'] = _pkg  # skip routes/__init__ (heavy deps)
from routes.ytdesc import ytdesc_rout as R  # noqa: E402
from services.ytdesc import ytdesc_client_srv as C  # noqa: E402
from services.ytdesc import ytdesc_desc_srv as D  # noqa: E402


# ---- fake storage (same async surface as the remote client) ----
class FakeStorage:
    def __init__(self):
        self.files = {}

    async def exists(self, rel):
        rel = rel.strip("/")
        return rel in self.files or any(k.startswith(rel + "/") for k in self.files)

    async def mkdirs(self, rel, exist_ok=True):
        pass

    async def listdir(self, rel):
        rel = rel.strip("/") + "/"
        seen = {}
        for k, v in self.files.items():
            if k.startswith(rel):
                rest = k[len(rel):]
                name = rest.split("/")[0]
                is_dir = "/" in rest
                seen[name] = {"name": name, "file_type": 2 if is_dir else 1, "size_bytes": 0 if is_dir else len(v),
                              "updated_at_ms": 1000}
        return {"entries": list(seen.values()), "next_page_token": ""}

    async def open_reader(self, rel):
        data = self.files[rel.strip("/")]

        async def it():
            yield data
        return it()

    def open_writer(self, rel, overwrite=True):
        outer = self

        class W:
            async def __aenter__(self_):
                self_.buf = b""
                return self_

            async def write(self_, d):
                self_.buf += d

            async def __aexit__(self_, *a):
                outer.files[rel.strip("/")] = self_.buf
        return W()


STORAGE = FakeStorage()
VIDEOS = {
    "vidpub": {"video_id": "vidpub", "author_uid": "owner1", "title": "Public video", "description": "d", "duration_sec": 600,
               "storage_path": "videos/o/vidpub", "status": "public", "processing_status": "ready", "captions_lang": "auto"},
    "vidprv": {"video_id": "vidprv", "author_uid": "owner1", "title": "Private", "description": "", "duration_sec": 100,
               "storage_path": "videos/o/vidprv", "status": "private", "processing_status": "ready"},
}
CUR = {"user": {"user_uid": "owner1"}}


class _Conn:
    pass


async def _get_conn():
    return _Conn()


async def _release(c):
    pass


async def _get_video(conn, vid):
    return VIDEOS.get(vid)


R.get_conn, R.release_conn, R.get_video_for_ask = _get_conn, _release, _get_video
from services.ytdesc import ytdesc_jobs_srv as J  # noqa: E402
J.get_conn, J.release_conn, J.get_video_for_ask = _get_conn, _release, _get_video
R.get_current_user = lambda request: CUR["user"]

app = FastAPI()
app.state.storage = STORAGE
app.state.static_version = "1"
app.include_router(R.router)
client = TestClient(app)
CSRF = {"X-CSRF-Token": "tok123"}
client.cookies.set("yt_csrf", "tok123")


def as_user(uid):
    CUR["user"] = {"user_uid": uid} if uid else None


def setup_module(_):
    STORAGE.files["videos/o/vidpub/captions/captions.vtt"] = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<c.spk0>Hello everyone</c>\n\n00:02:10.000 --> 00:02:12.000\n<c.spk1>The demo starts</c>\n").encode()


def test_state_without_description_then_demo():
    as_user("owner1")
    j = client.get("/ask/api/state", params={"v": "vidpub"}).json()
    assert j["ok"] and j["description"] == {"present": False, "ready": False, "generator": ""} and j["can_make_demo"]
    assert client.post("/ask/api/demo", json={"v": "vidpub"}).status_code == 403     # no csrf
    r = client.post("/ask/api/demo", json={"v": "vidpub"}, headers=CSRF)
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert "videos/o/vidpub/description/manifest.json" in STORAGE.files
    j = client.get("/ask/api/state", params={"v": "vidpub"}).json()
    assert j["description"]["ready"] and j["models"]["models"][0]["id"] == "dummy"


def _run_job(vid):
    """describe -> job event -> poll the status until the description is picked up"""
    with client.stream("POST", "/ask/api/describe", json={"v": vid}, headers=CSRF) as resp:
        evs = [json.loads(x) for x in resp.iter_lines() if x]
    assert evs[-1]["type"] == "job", evs
    seen = []
    for _ in range(300):
        j = client.get("/ask/api/describe/status", params={"v": vid}).json()
        assert j["ok"], j
        seen.append(j["state"])
        if j["state"] in ("ready", "none"):
            return evs, seen
        assert j["state"] != "failed", j
        time.sleep(0.1)
    raise AssertionError("job did not finish: %s" % seen[-5:])


def test_describe_generation():
    as_user("viewer1")
    assert client.post("/ask/api/describe", json={"v": "vidpub"}, headers=CSRF).status_code == 403   # only owner
    as_user("owner1")
    assert client.post("/ask/api/describe", json={"v": "vidpub"}).status_code == 403                 # no csrf
    evs, seen = _run_job("vidpub")
    assert seen[-1] in ("ready", "none")
    assert client.post("/ask/api/describe/cancel", json={"v": "vidpub"}).status_code == 403   # no csrf
    mf = json.loads(STORAGE.files["videos/o/vidpub/description/manifest.json"])
    assert mf["generator"] == "ytdesc-llm-1" and mf["status"] == "ready"
    assert b"[02:10] Speaker 1: The demo starts" in STORAGE.files["videos/o/vidpub/description/timeline.md"]
    assert "videos/o/vidpub/description/outline.md" in STORAGE.files
    j = client.get("/ask/api/state", params={"v": "vidpub"}).json()
    assert j["description"]["generator"] == "ytdesc-llm-1" and j["can_describe"]


def test_describe_generates_missing_captions():
    from types import SimpleNamespace as NS
    from services.ytdesc import ytdesc_captions_srv as C
    from services.ytcms.ytcms_proto import ytcms_pb2 as P
    VIDEOS["vidnocap"] = dict(VIDEOS["vidpub"], video_id="vidnocap", storage_path="videos/o/vidnocap")
    seq = [P.JobStatus(state=P.JobStatus.QUEUED, percent=-1), P.JobStatus(state=P.JobStatus.RUNNING, percent=40), P.JobStatus(state=P.JobStatus.DONE, percent=100)]
    stored = {}

    def submit(**kw):
        stored["submit"] = kw
        return "job1", "srv1"

    def status(**kw):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def result(**kw):
        STORAGE.files["videos/o/vidnocap/captions/captions.vtt"] = STORAGE.files["videos/o/vidpub/captions/captions.vtt"]
        return NS(state=P.JobStatus.DONE, vtt_rel_path="videos/o/vidnocap/captions/captions.vtt", detected_lang="en", task="transcribe",
                  model="m", device="cpu", compute_type="int8", duration_sec=12.0, meta_rel_path="", HasField=lambda n: False)

    async def setcap(conn, vid, vtt, lang, meta):
        stored["set"] = (vid, vtt, lang)

    C.submit_storage_job, C.ytcms_get_status, C.ytcms_get_result, C.set_video_captions = submit, status, result, setcap
    C._POLL_SEC = 0.01
    C.get_conn, C.release_conn = _get_conn, _release
    as_user("owner1")
    evs, seen = _run_job("vidnocap")
    pcts = [e["percent"] for e in evs if e.get("stage") == "captions"]
    assert 40 in pcts and stored["submit"]["video_id"] == "vidnocap" and stored["set"][0] == "vidnocap"
    assert "videos/o/vidnocap/description/manifest.json" in STORAGE.files


def test_unpack_rejects_bad_zip():
    import asyncio
    import io
    import zipfile
    from services.ytdesc import ytdesc_desc_srv as D
    for names in (["../evil.md", "manifest.json"], ["a.exe", "manifest.json"], ["summary.md"]):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            for n in names:
                z.writestr(n, '{"status":"ready"}')
        try:
            asyncio.run(D.unpack_result(STORAGE, "videos/o/x", b.getvalue()))
            assert False, names
        except Exception as e:
            assert getattr(e, "code", "") == "bad_result", (names, e)


def test_page_and_access():
    as_user("viewer1")
    assert client.get("/ask", params={"v": "vidpub"}).status_code == 200
    assert "ask-root" in client.get("/ask", params={"v": "vidpub"}).text
    assert client.get("/ask", params={"v": "vidprv"}).status_code == 404            # private, not owner
    assert client.get("/ask/api/state", params={"v": "vidprv"}).status_code == 404
    as_user(None)
    assert client.get("/ask/api/state", params={"v": "vidpub"}).status_code == 401
    assert client.get("/ask", params={"v": "vidpub"}, follow_redirects=False).status_code == 302
    as_user("viewer1")
    r = client.post("/ask/api/demo", json={"v": "vidpub"}, headers=CSRF)
    assert r.status_code == 403                                                     # only owner builds


def test_chat_flow_files_export_isolation():
    as_user("viewer1")
    r = client.post("/ask/api/sessions", json={"v": "vidpub"}, headers=CSRF)
    assert r.status_code == 200, r.text
    sid = r.json()["session"]["session_id"]

    # file upload
    up = client.post("/ask/api/sessions/%s/files" % sid, files={"file": ("n.txt", b"my notes\n" * 50, "text/plain")}, headers=CSRF)
    assert up.status_code == 200, up.text
    fid = up.json()["file"]["file_id"]

    # streamed answer
    events = []
    with client.stream("POST", "/ask/api/sessions/%s/send" % sid, json={"text": "What happens at the demo?", "file_ids": [fid]}, headers=CSRF) as resp:
        assert resp.status_code == 200 and resp.headers["content-type"].startswith("application/x-ndjson")
        for line in resp.iter_lines():
            if line:
                events.append(json.loads(line))
    kinds = [e["type"] for e in events]
    assert kinds[0] == "started" and kinds[-1] == "done" and "delta" in kinds, kinds
    done = events[-1]
    ans = done["message"]["parts"][0]["text"]
    assert "What happens at the demo?" in ans and "[00:01]" in ans and done["invalid_timecodes"] == []

    h = client.get("/ask/api/sessions/%s/history" % sid).json()
    assert [m["role"] for m in h["messages"]] == ["user", "assistant"]
    assert h["messages"][0]["parts"][1]["type"] == "attachment"

    # download: always as attachment
    d = client.get("/ask/api/sessions/%s/files/%s" % (sid, fid))
    assert d.status_code == 200 and d.content == b"my notes\n" * 50
    assert d.headers["content-disposition"].startswith("attachment") and d.headers["x-content-type-options"] == "nosniff"

    # export
    e = client.get("/ask/api/sessions/%s/export" % sid)
    assert e.status_code == 200 and e.content[:2] == b"PK" and ".zip" in e.headers["content-disposition"]

    # another user cannot reach the session
    as_user("viewer2")
    assert client.get("/ask/api/sessions/%s/history" % sid).status_code == 404
    assert client.get("/ask/api/sessions/%s/files/%s" % (sid, fid)).status_code == 404
    as_user("viewer1")

    # the video becomes private -> the existing chat is no longer reachable by a non-owner
    VIDEOS["vidpub"]["status"] = "private"
    assert client.get("/ask/api/sessions/%s/history" % sid).status_code == 404
    assert client.post("/ask/api/sessions/%s/send" % sid, json={"text": "x"}, headers=CSRF).status_code == 404
    VIDEOS["vidpub"]["status"] = "public"

    # validation
    assert client.post("/ask/api/sessions/%s/send" % sid, json={"text": "x"}).status_code == 403   # csrf
    assert client.post("/ask/api/sessions/%s/send" % sid, json={"text": ""}, headers=CSRF).status_code == 400
    assert client.post("/ask/api/sessions/%s/send" % sid, json={"text": "a" * 9000}, headers=CSRF).status_code == 400

    # delete
    assert client.post("/ask/api/sessions/%s/delete" % sid, headers=CSRF).json()["deleted"] == 1
    assert client.get("/ask/api/sessions/%s/history" % sid).status_code == 404


def test_claude_chat(monkeypatch):
    """Claude through the Anthropic API (faked): the key stays on the site, history is kept by the service."""
    import httpx
    from services.ytdesc import claude_chat_srv as CL
    seen = {}

    def handler(request):
        seen["key"] = request.headers.get("x-api-key")
        seen["body"] = json.loads(request.content)
        if seen.get("fail"):
            return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error",
                                  "message": "Your credit balance is too low to access the Anthropic API."}})
        sse = ""
        for ev in ({"type": "message_start", "message": {"usage": {"input_tokens": 50, "cache_read_input_tokens": 0}}},
                   {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "The demo starts at [02:10]"}},
                   {"type": "content_block_delta", "delta": {"type": "text_delta", "text": " and ends at [99:00]."}},
                   {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 20}}):
            sse += "event: %s\ndata: %s\n\n" % (ev["type"], json.dumps(ev))
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    orig = httpx.AsyncClient
    monkeypatch.setattr(CL.httpx, "AsyncClient", lambda **kw: orig(**dict(kw, transport=httpx.MockTransport(handler))))
    as_user("viewer1")

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    st = client.get("/ask/api/state?v=vidpub").json()
    assert [m["id"] for m in st["models"]["models"]] == ["dummy"]                       # no key: Claude is hidden
    assert client.post("/ask/api/sessions", json={"v": "vidpub", "model": "claude"}, headers=CSRF).status_code == 503

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
    st = client.get("/ask/api/state?v=vidpub").json()
    assert "claude" in [m["id"] for m in st["models"]["models"]]
    r = client.post("/ask/api/sessions", json={"v": "vidpub", "model": "claude"}, headers=CSRF)
    assert r.status_code == 200 and r.json()["session"]["model"] == "claude", r.text
    sid = r.json()["session"]["session_id"]

    def talk(text):
        out = []
        with client.stream("POST", "/ask/api/sessions/%s/send" % sid, json={"text": text}, headers=CSRF) as resp:
            for line in resp.iter_lines():
                if line:
                    out.append(json.loads(line))
        return out

    ev = talk("When does the demo start?")
    assert [e["type"] for e in ev] == ["queued", "started", "delta", "delta", "done"], ev
    assert ev[-1]["invalid_timecodes"] == [5940.0] and ev[-1]["timecodes"] == [130.0] and ev[-1]["message"]["role"] == "assistant"
    assert seen["key"] == "sk-test-key" and seen["body"]["stream"] is True
    assert seen["body"]["system"][0]["cache_control"] == {"type": "ephemeral"} and "The demo starts" in seen["body"]["system"][0]["text"]
    assert seen["body"]["messages"][-1] == {"role": "user", "content": "When does the demo start?"}

    ev = talk("And then?")                                  # the history comes from the service
    assert [m["role"] for m in seen["body"]["messages"]] == ["user", "assistant", "user"]
    h = client.get("/ask/api/sessions/%s/history" % sid).json()["messages"]
    assert [m["role"] for m in h] == ["user", "assistant", "user", "assistant"] and h[1]["meta"]["claude_model"]

    monkeypatch.setenv("YTDESC_CLAUDE_FALLBACK", "dummy")
    seen["fail"] = True                                     # empty balance -> the local model answers this very question
    ev = talk("Again?")
    kinds = [e["type"] for e in ev if e["type"] != "queued"]
    assert kinds[0] == "notice" and "balance is empty" in ev[[e["type"] for e in ev].index("notice")]["text"], ev
    assert kinds[-1] == "done" and ev[-1]["message"]["meta"]["model"] == "dummy" and CL.paused()
    h = client.get("/ask/api/sessions/%s/history" % sid).json()["messages"]
    assert [m["role"] for m in h][-2:] == ["user", "assistant"] and [m["role"] for m in h].count("user") == 3   # no duplicate of the user message

    seen["key"] = None                                      # paused: Claude is not even called
    ev = talk("And again?")
    assert seen["key"] is None and ev[-1]["type"] == "done" and ev[-1]["message"]["meta"]["model"] == "dummy"
    assert any(" - paused" in m["title"] for m in client.get("/ask/api/state?v=vidpub").json()["models"]["models"] if m["id"] == "claude")

    CL._paused["until"] = 0                                 # the pause is over (balance topped up): Claude is back, no restart
    seen["fail"] = False
    ev = talk("Back?")
    assert ev[-1]["message"]["meta"]["model"] == "claude" and seen["key"] == "sk-test-key"

    seen["key"] = None                                      # /commands are answered by the service, Claude is not called
    ev = talk("/socio")
    assert [e["type"] for e in ev if e["type"] != "queued"] == ["started", "delta", "done"] and "Context switched on" in ev[-2]["text"]
    assert seen["key"] is None
    ev = talk("Describe the typing method")
    assert "=== ACTIVE CONTEXT ===" in seen["body"]["system"][0]["text"] and seen["body"]["max_tokens"] == 8000
    assert all("/socio" not in str(m["content"]) for m in seen["body"]["messages"])      # commands are not in the model's dialog
    ev = talk("/socio off")
    assert "switched off" in ev[-2]["text"]
    ev = talk("/sociotype Вика; ведущая; гипотеза: Жуков")                 # a template command goes to Claude as an ordinary question
    assert seen["key"] == "sk-test-key" and "=== ACTIVE CONTEXT ===" in seen["body"]["system"][0]["text"] and seen["body"]["max_tokens"] == 8000
    assert "Типируемая персона: Вика" in seen["body"]["messages"][-1]["content"] and ev[-1]["type"] == "done"
    h = client.get("/ask/api/sessions/%s/history" % sid).json()["messages"]
    assert [m for m in h if m["role"] == "user"][-1]["parts"][0]["text"].startswith("/sociotype Вика")   # the chat shows what was typed
    talk("/socio off")
    talk("Plain question again")
    assert "=== ACTIVE CONTEXT ===" not in seen["body"]["system"][0]["text"] and seen["body"]["max_tokens"] == 2000

    monkeypatch.setenv("YTDESC_CLAUDE_DAILY_LIMIT", "2")    # cost guard
    ev = talk("One more?")
    assert ev[-1]["type"] == "error" and ev[-1]["code"] == "claude_limit"
    client.post("/ask/api/sessions/%s/delete" % sid, headers=CSRF)


def test_description_reupload_only_when_changed():
    import asyncio
    h1 = asyncio.run(D.ensure_uploaded(STORAGE, "videos/o/vidpub", "vidpub"))
    h2 = asyncio.run(D.ensure_uploaded(STORAGE, "videos/o/vidpub", "vidpub"))
    assert h1 == h2 and len(h1) == 64
    STORAGE.files["videos/o/vidpub/description/summary.md"] = b"changed"
    h3 = asyncio.run(D.ensure_uploaded(STORAGE, "videos/o/vidpub", "vidpub"))
    assert h3 != h1


def test_video_delete_hook_and_disabled(monkeypatch):
    import asyncio
    n = asyncio.run(C.delete_sessions(video_id="vidpub", drop_description=True))
    assert n >= 0
    monkeypatch.setenv("YTDESC_SERVERS", "")
    assert not C.is_enabled()
    as_user("owner1")
    assert client.get("/ask/api/state", params={"v": "vidpub"}).status_code == 503
