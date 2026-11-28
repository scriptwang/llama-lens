"""网关全量报文存储（P1）：原始报文完整落库不截断 + trace 接口返回请求行。

语义（换库归档方案）：预览截断/提取已废除——
- req_preview = 客户端原始请求体（含多模态 base64，零丢失）
- resp_preview：非流式 = 原始 JSON 报文；流式 = 原始 SSE 报文（tool_calls/元数据零丢失）
上界由 GatewayWriter 字节预算队列 + 换库归档兜底，不靠截断。
"""
import json
import tempfile
import time

from fastapi.testclient import TestClient

import backend.gateway.router as gwr
from backend.ctl import config as ctl_config
from backend.gateway import keys as keys_mod
from _gwtest import wait_request
from backend.main import create_app


# ---------- 单元：全量提取 ----------

def test_req_preview_full_raw_lossless():
    body = json.dumps({"model": "m", "messages": [
        {"role": "system", "content": "you are helpful"},
        {"role": "user", "content": "hello world"},
    ]}).encode()
    p = gwr._req_preview(body)
    assert p == body.decode("utf-8")          # 原文照存，无损
    assert json.loads(p)["messages"][1]["content"] == "hello world"


def test_req_preview_keeps_base64_image():
    body = json.dumps({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "QUJD" * 4000}},
    ]}]}).encode()
    p = gwr._req_preview(body)
    assert p == body.decode("utf-8")
    assert "QUJD" * 4000 in p                 # base64 图片全量保留（铁律）


def test_req_preview_non_json_fallback():
    assert gwr._req_preview(b"raw text") == "raw text"
    assert gwr._req_preview(b"") == ""


def test_req_preview_not_capped():
    body = json.dumps({"messages": [{"role": "user", "content": "x" * 200000}]}).encode()
    assert len(gwr._req_preview(body)) == len(body)   # 20 万字符不截断


def test_resp_preview_full_raw():
    raw = json.dumps({"choices": [{"message": {"content": "the answer"}}]}).encode()
    assert gwr._resp_preview(raw) == raw.decode("utf-8")


def test_resp_preview_not_capped():
    raw = json.dumps({"choices": [{"message": {"content": "y" * 200000}}]}).encode()
    assert len(gwr._resp_preview(raw)) == len(raw)


# ---------- 单元：SSE 全量原文捕获 ----------

def _sse(obj):
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n"


def test_sse_usage_raw_lossless_and_usage():
    u = gwr._SseUsage()
    u.feed(_sse({"choices": [{"delta": {"reasoning_content": "用户在问"}}]}))
    u.feed(_sse({"choices": [{"delta": {"content": "收到"}}]}))
    u.feed(_sse({"choices": [{"delta": {}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}))
    u.feed(b"data: [DONE]\n\n")
    raw = u.raw_text()
    assert "用户在问" in raw and "收到" in raw      # 思考与回复都在原文里
    assert u.prompt == 5 and u.completion == 2


def test_sse_usage_no_cap():
    u = gwr._SseUsage()
    for _ in range(20):
        u.feed(_sse({"choices": [{"delta": {"content": "z" * 1000}}]}))
    assert u.raw_text().count("z" * 1000) == 20    # 2 万字符全存


def test_sse_usage_keeps_tool_calls():
    """重组式预览会丢 tool_calls 增量；原文照存零丢失。"""
    u = gwr._SseUsage()
    u.feed(_sse({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"name": "bash", "arguments": "{\"comm"}}]}}]}))
    u.feed(_sse({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": "and\":\"ls\"}"}}]}}]}))
    raw = u.raw_text()
    assert "bash" in raw and '"comm' in raw and "ls" in raw


# ---------- E2E：审计落库 + trace 接口 ----------

class _Llama:
    host, port = "127.0.0.1", 9999


class _Engine:
    host, port, api_key = "127.0.0.1", 9999, None


class _Cfg:
    def __init__(self, id):
        self.id, self.name, self.llama, self.engine = id, id, _Llama(), _Engine()


class _Mon:
    def __init__(self, id, model):
        self.cfg = _Cfg(id)
        self._model = model

    def snapshot(self):
        return {"llama": {"online": True, "model": {"name": self._model}}}


class _Reg:
    def __init__(self, mons):
        self.monitors = {m.cfg.id: m for m in mons}


class _StreamResp:
    status_code = 200
    headers = {"content-type": "text/event-stream"}

    async def aiter_bytes(self):
        yield b"data: " + json.dumps({"choices": [{"delta": {"content": "收到"}}]},
                                     ensure_ascii=False).encode() + b"\n\n"
        yield b"data: " + json.dumps({"choices": [{"delta": {}}],
                                      "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
                                     ensure_ascii=False).encode() + b"\n\n"
        yield b"data: [DONE]\n\n"

    async def aread(self):
        return b""


class _StreamCM:
    async def __aenter__(self):
        return _StreamResp()

    async def __aexit__(self, *a):
        return False


class FakeClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aclose(self):
        pass

    async def get(self, url):
        raise AssertionError("unexpected get")

    def stream(self, method, url, content=None, headers=None):
        return _StreamCM()


def _app(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(gwr.httpx, "AsyncClient", FakeClient)
    return create_app(tempfile.mkdtemp(prefix="gw-prev-"))


def test_stream_audit_has_previews_and_trace_returns_row(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        row = keys_mod.create_key(app.state.gateway["store"], "t")
        h = {"Authorization": "Bearer %s" % row["key"]}
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "只回复两个字：收到"}],
                              "stream": True},
                        headers=h)
        assert r.status_code == 200
        rid = r.headers["x-request-id"]
        req = wait_request(app.state.gateway["store"], rid)  # writer 异步落库，轮询
        assert req is not None
        # 请求：原始 JSON 报文全量（可解析、含完整消息）
        assert json.loads(req["req_preview"])["messages"][0]["content"] == "只回复两个字：收到"
        # 响应：原始 SSE 报文全量（含 DONE 与 usage 行）
        assert req["resp_preview"].startswith("data: ")
        assert "data: [DONE]" in req["resp_preview"]
        assert "收到" in req["resp_preview"]
        assert req["prompt_tokens"] == 5 and req["completion_tokens"] == 2
        # trace 接口：请求行 + spans 一起返回
        d = client.get("/api/gateway/requests/%s/trace" % rid).json()["data"]
        assert d["request"]["id"] == rid
        assert "data: [DONE]" in d["request"]["resp_preview"]
        assert [s["name"] for s in d["spans"]]


def test_rejected_request_has_req_preview_and_id_header(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "no key"}]})
        assert r.status_code == 401
        rid = r.headers["x-request-id"]
        req = wait_request(app.state.gateway["store"], rid)
        assert req is not None
        assert json.loads(req["req_preview"])["messages"][0]["content"] == "no key"
        assert req["status"] == 401


class _JsonResp:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    async def aread(self):
        return self._raw


class _JsonCM:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return _JsonResp(self._payload)

    async def __aexit__(self, *a):
        return False


class FakeJsonClient:
    payload = {"choices": [{"message": {"content": "非流式回复"}}],
               "usage": {"prompt_tokens": 3, "completion_tokens": 4}}

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aclose(self):
        pass

    async def get(self, url):
        raise AssertionError("unexpected get")

    def stream(self, method, url, content=None, headers=None):
        return _JsonCM(FakeJsonClient.payload)


def test_nonstream_audit_has_resp_preview(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(gwr.httpx, "AsyncClient", FakeJsonClient)
    app = create_app(tempfile.mkdtemp(prefix="gw-prev-"))
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        row = keys_mod.create_key(app.state.gateway["store"], "t")
        h = {"Authorization": "Bearer %s" % row["key"]}
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "hi"}]},
                        headers=h)
        assert r.status_code == 200
        rid = r.headers["x-request-id"]
        req = wait_request(app.state.gateway["store"], rid)
        # 非流式：原始 JSON 报文照存
        assert json.loads(req["resp_preview"])["choices"][0]["message"]["content"] == "非流式回复"
        assert '"messages"' in req["req_preview"]


def test_detail_endpoint_returns_full_payloads(monkeypatch):
    """列表不含报文体；/requests/{id} 详情返回全量。"""
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(gwr.httpx, "AsyncClient", FakeJsonClient)
    app = create_app(tempfile.mkdtemp(prefix="gw-prev-"))
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        row = keys_mod.create_key(app.state.gateway["store"], "t")
        h = {"Authorization": "Bearer %s" % row["key"]}
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "hi detail"}]},
                        headers=h)
        rid = r.headers["x-request-id"]
        wait_request(app.state.gateway["store"], rid)
        lst = client.get("/api/gateway/requests").json()["data"]
        row0 = [x for x in lst["requests"] if x["id"] == rid][0]
        assert "req_preview" not in row0 and "resp_preview" not in row0
        d = client.get("/api/gateway/requests/%s" % rid).json()["data"]
        assert json.loads(d["request"]["resp_preview"])["choices"][0]["message"]["content"] == "非流式回复"


def test_sse_usage_pathological_no_newline_guardrail():
    """无换行病态流：残留超 2MB 停行解析（防 O(n²) 拷贝吃事件循环拖慢
    用户侧 token 流），原始报文 parts 照收不丢（存储铁律不破）。"""
    u = gwr._SseUsage()
    for _ in range(120):
        u.feed(b"data:" + b"x" * 50000)  # 全程无换行
    assert u.dead is True
    assert len(u.parts) == 120
    assert len(u.raw_text()) == 120 * (5 + 50000)
    # 正常流不受影响
    u2 = gwr._SseUsage()
    u2.feed(b'data: {"usage":{"prompt_tokens":3,"completion_tokens":5}}\n')
    assert (u2.prompt, u2.completion) == (3, 5) and u2.dead is False
