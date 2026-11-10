"""P1-1 Playground：SSE 代理（mock llama-server）+ endpoint 信息。"""
import json

import httpx
from fastapi.testclient import TestClient

import backend.playground as pg
from backend.ctl import config as ctl_config
from backend.main import create_app


class FakeLlamaCfg:
    """LlamaCfg 替身：只有采集节奏，地址归 engine/ssh。"""
    interval = 2.0
    slow_interval = 30.0


class FakeSshCfg:
    host = "127.0.0.1"


class FakeEngineCfg:
    """真实 HostConfig.engine 的替身（api_key 默认 None = 无鉴权引擎）。"""
    type = "llama_cpp"
    host = "127.0.0.1"
    port = 9999
    api_key = None


class FakeCfg:
    llama = FakeLlamaCfg()
    ssh = FakeSshCfg()
    engine = FakeEngineCfg()


class FakeMon:
    cfg = FakeCfg()

    def snapshot(self):
        # 真实快照里引擎块叫 "engine"（多引擎改造后），fixture 必须跟真实形状一致，
        # 否则代码读错键也能骗过测试（这个 bug 曾让全站显示引擎离线）
        return {"engine": {"online": True, "model": {"name": "test.gguf"},
                           "type": "llama_cpp", "display": "llama.cpp"}}


def _sse_lines():
    return [
        "data: " + json.dumps({"choices": [{"delta": {"content": "你好"}}]}),
        "data: " + json.dumps({"choices": [{"delta": {"content": "世界"}}]}),
        "data: " + json.dumps({"choices": [], "usage": {"completion_tokens": 2}}),
        "data: [DONE]",
    ]


class FakeStreamResp:
    status_code = 200

    def __init__(self, lines):
        self._lines = lines

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeClient:
    captured = {}

    def __init__(self, *a, **k):
        FakeClient.captured["client_headers"] = k.get("headers") or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aclose(self):
        # httpx.AsyncClient 有这个契约方法，适配器 EngineAdapter.close() 会调它。
        # 假件少了这个方法，测出来的就是"假件不完整"，不是产品行为。
        return None

    def stream(self, method, url, json=None):
        assert method == "POST" and url.endswith("/v1/chat/completions")
        assert json["stream"] is True
        assert "model" not in json  # 不传 model，避免名称不匹配 404
        return FakeStreamResp(_sse_lines())


def _frames(text):
    out = []
    for frame in text.split("\n\n"):
        if not frame.strip():
            continue
        event = "message"
        data = None
        for line in frame.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        out.append((event, json.loads(data) if data else None))
    return out


def _app(monkeypatch, client_cls=FakeClient):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(pg, "_monitor", lambda request, host_id: FakeMon())
    monkeypatch.setattr(pg.httpx, "AsyncClient", client_cls)
    import tempfile
    return create_app(tempfile.mkdtemp(prefix="pg-test-"))


def test_chat_sse_proxy(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        r = client.post("/api/hosts/ai/chat",
                        json={"messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        frames = _frames(r.text)
        contents = [d["choices"][0]["delta"]["content"] for ev, d in frames if ev == "message"]
        assert contents == ["你好", "世界"]
        metrics = [d for ev, d in frames if ev == "metrics"][0]
        assert metrics["tokens"] == 2  # 取 usage 而非 delta 计数
        assert metrics["ttft_ms"] is not None
        assert metrics["total_ms"] >= 0
        assert metrics["tps"] > 0


def test_chat_connect_error(monkeypatch):
    class FailClient(FakeClient):
        async def __aenter__(self):
            raise httpx.ConnectError("connection refused")

    app = _app(monkeypatch, FailClient)
    with TestClient(app) as client:
        r = client.post("/api/hosts/ai/chat",
                        json={"messages": [{"role": "user", "content": "hi"}]})
        frames = _frames(r.text)
        assert frames and frames[0][0] == "error"
        assert "无法连接" in frames[0][1]["msg"]


def test_chat_empty_messages(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        r = client.post("/api/hosts/ai/chat", json={"messages": []})
        frames = _frames(r.text)
        assert frames and frames[0][0] == "error"


def test_playground_info(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        r = client.get("/api/hosts/ai/playground")
        assert r.status_code == 200
        d = r.json()
        assert d["endpoint"] == "http://127.0.0.1:9999/v1"
        assert d["model"] == "test.gguf"
        assert d["online"] is True
        assert d["engine"] == "llama_cpp"
        assert d["engine_display"] == "llama.cpp"


def test_playground_endpoint_follows_engine_port(monkeypatch):
    """Chat 地址跟采集器同源：sglang 主机 engine_port=30000，测试 Tab 不能打规格默认端口。"""
    class EngineCfg:
        type, host, port = "sglang", "", 30000

    class Cfg(FakeCfg):
        engine = EngineCfg()

    class Mon(FakeMon):
        cfg = Cfg()

    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(pg, "_monitor", lambda request, host_id: Mon())
    monkeypatch.setattr(pg.httpx, "AsyncClient", FakeClient)
    import tempfile
    app = create_app(tempfile.mkdtemp(prefix="pg-test-"))
    with TestClient(app) as client:
        d = client.get("/api/hosts/ai/playground").json()
        assert d["endpoint"] == "http://127.0.0.1:30000/v1"


def test_chat_sends_engine_api_key(monkeypatch):
    """聊天/压测必须带上主机配置的 engine.api_key。

    回归：NInfer 用 --api-key 启动，采集器带 key 所以监控页显示在线，
    但测试 Tab 的代理不带 → 面板直接回「401 invalid_api_key」。
    """
    class EngineCfg(FakeEngineCfg):
        type, api_key = "ninfer", "engine-secret"

    class Cfg(FakeCfg):
        engine = EngineCfg()

    class Mon(FakeMon):
        cfg = Cfg()

        def snapshot(self):
            s = super().snapshot()
            s["engine"].update({"type": "ninfer", "display": "NInfer"})
            return s

    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(pg, "_monitor", lambda request, host_id: Mon())
    monkeypatch.setattr(pg.httpx, "AsyncClient", FakeClient)
    import tempfile
    app = create_app(tempfile.mkdtemp(prefix="pg-test-"))
    with TestClient(app) as client:
        r = client.post("/api/hosts/tvai/chat",
                        json={"messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200
        assert FakeClient.captured["client_headers"].get("Authorization") == "Bearer engine-secret"


def test_chat_error_message_names_real_engine(monkeypatch):
    """错误文案里的引擎名不能写死 llama-server。"""
    class EngineCfg(FakeEngineCfg):
        type = "ninfer"

    class Cfg(FakeCfg):
        engine = EngineCfg()

    class Resp(FakeStreamResp):
        status_code = 401

        async def aread(self):
            return b'{"error":{"code":"invalid_api_key"}}'

    class NoKeyClient(FakeClient):
        def stream(self, method, url, json=None):
            return Resp([])

    class Mon(FakeMon):
        cfg = Cfg()

        def snapshot(self):
            s = super().snapshot()
            s["engine"].update({"type": "ninfer", "display": "NInfer"})
            return s

    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(pg, "_monitor", lambda request, host_id: Mon())
    monkeypatch.setattr(pg.httpx, "AsyncClient", NoKeyClient)
    import tempfile
    app = create_app(tempfile.mkdtemp(prefix="pg-test-"))
    with TestClient(app) as client:
        r = client.post("/api/hosts/tvai/chat",
                        json={"messages": [{"role": "user", "content": "hi"}]})
        assert "NInfer 返回 401" in r.text
        assert "llama-server" not in r.text
