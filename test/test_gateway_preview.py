"""网关响应存储口径（2026-11-28 定）：审计存**模型回复内容**，不存逐帧报文。

语义：
- req_preview = 客户端原始请求体（含多模态 base64，零丢失）——请求本来就是内容
- resp_preview = 重组内容 JSON：{"content","reasoning","tool_calls","finish","chunks"[,"bad_frames"]}
  流式由 _SseUsage 逐帧累积（delta list append，落库一次 join）；非流式由 _resp_preview 拆封。
  形态不认识（image gen / 错误体 / 非 chat 流 / dead 流）→ 兜底存原始报文。
- 上界由 GatewayWriter 字节预算队列 + 换库归档兜底，不靠截断；内容本身不截断。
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


def test_resp_preview_assembled_from_chat_json():
    raw = json.dumps({"choices": [{"message": {"content": "the answer"},
                                   "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 1, "completion_tokens": 2}}).encode()
    d = json.loads(gwr._resp_preview(raw))
    assert d["content"] == "the answer" and d["finish"] == "stop"
    assert "choices" not in d                    # 报文外壳不留


def test_resp_preview_reasoning_and_tools():
    raw = json.dumps({"choices": [{"message": {
        "content": "答", "reasoning_content": "想",
        "tool_calls": [{"function": {"name": "bash", "arguments": "{\"c\":\"ls\"}"}}]},
        "finish_reason": "tool_calls"}]}).encode()
    d = json.loads(gwr._resp_preview(raw))
    assert d["content"] == "答" and d["reasoning"] == "想"
    assert d["tool_calls"][0]["name"] == "bash"


def test_resp_preview_unknown_falls_back_raw():
    # 图像生成等非 chat 形态：兜底原文照存（可追溯优先）
    raw = json.dumps({"data": [{"b64_json": "QUJD"}]}).encode()
    assert gwr._resp_preview(raw) == raw.decode("utf-8")
    assert gwr._resp_preview(b"not json") == "not json"
    assert gwr._resp_preview(b"") == ""


def test_resp_preview_not_capped():
    raw = json.dumps({"choices": [{"message": {"content": "y" * 200000}}]}).encode()
    d = json.loads(gwr._resp_preview(raw))
    assert len(d["content"]) == 200000           # 内容不截断


# ---------- 单元：SSE 全量原文捕获 ----------

def _sse(obj):
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n"


def test_sse_stores_content_not_frames():
    u = gwr._SseUsage()
    u.feed(_sse({"choices": [{"delta": {"reasoning_content": "用户在问"}}]}))
    u.feed(_sse({"choices": [{"delta": {"content": "收到"}}]}))
    u.feed(_sse({"choices": [{"delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 5, "completion_tokens": 2}}))
    u.feed(b"data: [DONE]\n\n")
    d = json.loads(u.stored_text())
    assert d["content"] == "收到"                 # 存内容
    assert d["reasoning"] == "用户在问"           # 思考流不丢
    assert d["finish"] == "stop" and d["chunks"] == 3
    assert "data:" not in u.stored_text()        # 报文外壳不落库
    assert u.prompt == 5 and u.completion == 2   # usage 照常提取


def test_sse_usage_no_cap():
    u = gwr._SseUsage()
    for _ in range(20):
        u.feed(_sse({"choices": [{"delta": {"content": "z" * 1000}}]}))
    d = json.loads(u.stored_text())
    assert len(d["content"]) == 20000            # 2 万字符全存不截断


def test_sse_keeps_tool_calls():
    """tool_calls 增量按 index 拼回完整 arguments，不丢。"""
    u = gwr._SseUsage()
    u.feed(_sse({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"name": "bash", "arguments": "{\"comm"}}]}}]}))
    u.feed(_sse({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": "and\":\"ls\"}"}}]}}]}))
    d = json.loads(u.stored_text())
    assert d["tool_calls"][0]["name"] == "bash"
    assert json.loads(d["tool_calls"][0]["arguments"]) == {"command": "ls"}


def test_sse_responses_api_delta_stream():
    u = gwr._SseUsage()
    u.feed(_sse({"type": "response.output_text.delta", "delta": "你好"}))
    u.feed(_sse({"type": "response.output_text.delta", "delta": "世界"}))
    u.feed(_sse({"type": "response.completed",
                 "response": {"usage": {"input_tokens": 7, "output_tokens": 3}}}))
    d = json.loads(u.stored_text())
    assert d["content"] == "你好世界"
    assert (u.prompt, u.completion) == (7, 3)


def test_sse_unrecognized_falls_back_raw():
    """非 chat/responses 形态的流：兜底存原始报文，不装作重组成功。"""
    u = gwr._SseUsage()
    u.feed(b'data: {"event": "something_else"}\n\n')
    assert u.stored_text() == u.raw_text()
    # 坏帧计数但仍交付可解析部分
    u2 = gwr._SseUsage()
    u2.feed(_sse({"choices": [{"delta": {"content": "好"}}]}))
    u2.feed(b"data: {broken\n\n")
    d = json.loads(u2.stored_text())
    assert d["content"] == "好" and d["bad_frames"] == 1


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
        # 响应：重组内容（不存报文；DONE/usage 帧不在库里）
        d = json.loads(req["resp_preview"])
        assert d["content"] == "收到" and d["chunks"] >= 1
        assert req["prompt_tokens"] == 5 and req["completion_tokens"] == 2
        # trace 接口：请求行 + spans 一起返回
        d = client.get("/api/gateway/requests/%s/trace" % rid).json()["data"]
        assert d["request"]["id"] == rid
        assert json.loads(d["request"]["resp_preview"])["content"] == "收到"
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
        # 非流式：拆封存内容
        assert json.loads(req["resp_preview"])["content"] == "非流式回复"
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
        assert json.loads(d["request"]["resp_preview"])["content"] == "非流式回复"


def test_sse_usage_pathological_no_newline_guardrail():
    """无换行病态流：残留超 2MB 停行解析（防 O(n²) 拷贝吃事件循环拖慢
    用户侧 token 流），原始报文 parts 照收不丢（存储铁律不破）。"""
    u = gwr._SseUsage()
    for _ in range(120):
        u.feed(b"data:" + b"x" * 50000)  # 全程无换行
    assert u.dead is True
    assert len(u.parts) == 120
    assert len(u.raw_text()) == 120 * (5 + 50000)
    assert u.stored_text() == u.raw_text()      # dead 流兜底存原文
    # 正常流不受影响
    u2 = gwr._SseUsage()
    u2.feed(b'data: {"usage":{"prompt_tokens":3,"completion_tokens":5}}\n')
    assert (u2.prompt, u2.completion) == (3, 5) and u2.dead is False


def test_content_analysis_reads_assembled_form():
    """内容分析的 _resp_text：新内容形态直读；旧 SSE/旧 JSON 行仍兼容。"""
    from backend.gateway.content import _resp_text
    assert _resp_text('{"content":"组装好的回复","chunks":9}') == "组装好的回复"
    assert _resp_text('data: {"choices":[{"delta":{"content":"旧流式行"}}]}\n\n') == "旧流式行"
    assert _resp_text('{"choices":[{"message":{"content":"旧JSON行"}}]}') == "旧JSON行"
