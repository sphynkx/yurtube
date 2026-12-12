"""Chat while the ytdesc service is unreachable: reduced mode with Claude (memory dialog, description from the storage)."""
import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DATABASE_URL", "postgresql://x:x@127.0.0.1/x")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["YTDESC_SERVERS"] = "grpc://127.0.0.1:1@tok"          # nothing listens there
os.environ["YTDESC_HEALTH_TIMEOUT"] = "0.3"
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_pkg = types.ModuleType("routes"); _pkg.__path__ = [os.path.join(ROOT, "routes")]; sys.modules["routes"] = _pkg
from routes.ytdesc import ytdesc_rout as R  # noqa: E402
from services.ytdesc import claude_chat_srv as CL  # noqa: E402
from services.ytdesc import claude_local_srv as LO  # noqa: E402
from services.ytdesc import ytdesc_client_srv as C  # noqa: E402


class FakeStorage:
    def __init__(self):
        self.files = {}

    async def exists(self, rel):
        rel = rel.strip("/")
        return rel in self.files or any(k.startswith(rel + "/") for k in self.files)

    async def listdir(self, rel):
        rel = rel.strip("/") + "/"
        seen = {}
        for k, v in self.files.items():
            if k.startswith(rel):
                rest = k[len(rel):]
                name = rest.split("/")[0]
                is_dir = "/" in rest
                seen[name] = {"name": name, "file_type": 2 if is_dir else 1, "size_bytes": 0 if is_dir else len(v), "updated_at_ms": 1000}
        return {"entries": list(seen.values()), "next_page_token": ""}

    async def open_reader(self, rel):
        data = self.files[rel.strip("/")]

        async def it():
            yield data
        return it()


ST = FakeStorage()
VID = {"video_id": "v1", "author_uid": "owner1", "title": "T", "description": "", "duration_sec": 600,
       "storage_path": "videos/o/v1", "status": "public", "processing_status": "ready"}
CUR = {"user": {"user_uid": "u1"}}


class _Conn:
    pass


async def _gc():
    return _Conn()


async def _rel(c):
    pass


async def _gv(conn, vid):
    return VID if vid == "v1" else None


R.get_conn, R.release_conn, R.get_video_for_ask = _gc, _rel, _gv
R.get_current_user = lambda request: CUR["user"]
app = FastAPI()
app.state.storage, app.state.static_version = ST, "1"
app.include_router(R.router)
client = TestClient(app)
CSRF = {"X-CSRF-Token": "tok"}
client.cookies.set("yt_csrf", "tok")

seen = {}


async def fake_stream(system, messages, transport=None, max_tokens=0):
    seen["system"], seen["messages"] = system, [dict(m) for m in messages]
    if seen.get("fail"):
        raise CL.ClaudeError({"code": "claude_billing", "message": "The Claude API balance is empty"})
    yield {"text": "Hello "}
    yield {"text": "[00:05] there"}
    yield {"end": {"usage": {"input_tokens": 5}, "stop_reason": "end_turn"}}


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    ST.files.clear()
    ST.files["videos/o/v1/description/manifest.json"] = json.dumps({"status": "ready", "title": "T", "duration_sec": 600}).encode()
    ST.files["videos/o/v1/description/summary.md"] = "The demo starts at 00:05.".encode()
    ST.files["videos/o/v1/description/notes.md"] = "Second file.".encode()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(CL, "_stream", fake_stream)
    monkeypatch.setitem(CL._paused, "until", 0.0)
    CL._used.clear(); LO._S.clear(); C._last_good.update(server=None, ts=0.0, up=True)
    seen.clear()
    CUR["user"] = {"user_uid": "u1"}


def talk(sid, text):
    r = client.post("/ask/api/sessions/%s/send" % sid, json={"text": text}, headers=CSRF)
    assert r.status_code == 200, r.text
    return [json.loads(x) for x in r.text.splitlines() if x.strip()]


def test_reduced_chat_when_service_is_down():
    st = client.get("/ask/api/state", params={"v": "v1"}).json()
    assert st["ok"] and st["description"]["ready"] and st["service_down"] and st["sessions"] == []
    assert [m["id"] for m in st["models"]["models"]] == ["claude"] and not st["can_describe"]
    s = client.post("/ask/api/sessions", json={"v": "v1"}, headers=CSRF).json()
    assert s["ok"] and s["session"]["session_id"].startswith("L-")
    sid = s["session"]["session_id"]
    ev = talk(sid, "When does it start?")
    assert [e["type"] for e in ev] == ["queued", "started", "delta", "delta", "done"]
    assert "The demo starts at 00:05." in seen["system"] and "Second file." in seen["system"] and "Video title: T" in seen["system"]
    assert ev[-1]["message"]["parts"][0]["text"] == "Hello [00:05] there"
    talk(sid, "And then?")
    assert [m["role"] for m in seen["messages"]] == ["user", "assistant", "user"]
    h = client.get("/ask/api/sessions/%s/history" % sid).json()
    assert h["ok"] and [m["role"] for m in h["messages"]] == ["user", "assistant", "user", "assistant"]
    assert client.post("/ask/api/sessions/%s/delete" % sid, headers=CSRF).json()["deleted"] == 1
    assert client.get("/ask/api/sessions/%s/history" % sid).status_code == 404


def test_other_user_cannot_use_the_chat():
    sid = client.post("/ask/api/sessions", json={"v": "v1"}, headers=CSRF).json()["session"]["session_id"]
    CUR["user"] = {"user_uid": "u2"}
    assert client.get("/ask/api/sessions/%s/history" % sid).status_code == 404


def test_commands_and_claude_errors():
    sid = client.post("/ask/api/sessions", json={"v": "v1"}, headers=CSRF).json()["session"]["session_id"]
    ev = talk(sid, "/socio")
    assert ev[-1]["type"] == "error" and ev[-1]["code"] == "unavailable" and "system" not in seen
    seen["fail"] = True
    ev = talk(sid, "Question")
    assert ev[-1]["type"] == "error" and ev[-1]["code"] == "claude_billing" and CL.paused()
    seen["fail"] = False
    seen["system"] = None
    ev = talk(sid, "Again")                 # paused: Claude is not called and the reason is shown
    assert ev[-1]["type"] == "error" and ev[-1]["code"] == "claude_billing" and seen["system"] is None


def test_no_key_keeps_the_old_behaviour(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    r = client.get("/ask/api/state", params={"v": "v1"})
    assert r.status_code in (502, 503, 504) and not r.json()["ok"]
    r = client.post("/ask/api/sessions", json={"v": "v1"}, headers=CSRF)
    assert not r.json()["ok"]


def test_service_up_is_unchanged(monkeypatch):
    async def up():
        return True

    async def models():
        return {"models": [{"id": "dummy", "title": "Dummy", "kind": "local", "is_default": True}], "limits": {}}

    async def sessions(uid, vid=""):
        return []
    monkeypatch.setattr(C, "available", up)
    monkeypatch.setattr(C, "list_models", models)
    monkeypatch.setattr(C, "list_sessions", sessions)
    st = client.get("/ask/api/state", params={"v": "v1"}).json()
    assert st["ok"] and "service_down" not in st and st["models"]["models"][0]["id"] == "dummy"


def test_service_goes_away_between_check_and_call(monkeypatch):
    async def up():
        return True

    async def boom():
        raise C.YTDescError("unavailable", "gone", 503)
    monkeypatch.setattr(C, "available", up)
    monkeypatch.setattr(C, "list_models", boom)
    st = client.get("/ask/api/state", params={"v": "v1"}).json()
    assert st["ok"] and st["service_down"] and st["models"]["models"][0]["id"] == "claude"
