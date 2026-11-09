"""llama.cpp 采集路径的引擎鉴权。

回归背景：llama-server 以 --api-key 启动时 /slots 返回 401。engine_api_key 只被
EngineHttp（sglang / ninfer / vllm 走）使用，而 llama_cpp 走遗留 LlamaPoller，
构造 httpx.AsyncClient 时不带任何鉴权 → 连续 3 次失败 → 误判 engine_down。
实测：tvai 的 /health 返回 200，但 /slots 返回 401，面板显示 engine_online=false。
"""
import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from backend.config import EngineCfg, HostConfig, LlamaCfg, SshCfg
from backend.engine.httpbase import AUTH_RETRY_S
from backend.pollers import llama_api
from backend.pollers.llama_api import LlamaPoller

KEY = "sk-secret"


class _Events:
    def set_engine_online(self, ts, online, model_name="", engine_name="llama"):
        pass

    def set_model(self, ts, model_name):
        pass


def _cfg(api_key=None, host="tvai.lan", port=8080):
    return HostConfig(
        id="tvai", name="TVAI 主机",
        llama=LlamaCfg(host=host, port=port, interval=0.05, slow_interval=30.0),
        ssh=SshCfg(host=host),
        engine=EngineCfg(type="llama_cpp", host=host, port=port, api_key=api_key),
    )


# ------------------------------------------------------------------ 单元：client 头
def _client_kwargs(monkeypatch, api_key):
    """跑到构造 client 那一步即取消，抓 httpx.AsyncClient 的关键字参数。"""
    captured = {}

    class _FakeClient:
        def __init__(self, **kw):
            captured.update(kw)

        async def get(self, path, **kw):
            raise OSError("停在这里，不发真请求")

        async def aclose(self):
            pass

    monkeypatch.setattr(llama_api.httpx, "AsyncClient", _FakeClient)
    poller = LlamaPoller(_cfg(api_key), _Events())

    async def run():
        task = asyncio.ensure_future(poller.start())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(run())
    return captured


def test_bearer_header_when_api_key_configured(monkeypatch):
    assert _client_kwargs(monkeypatch, KEY).get("headers") == {"Authorization": "Bearer " + KEY}


def test_no_auth_header_without_api_key(monkeypatch):
    assert _client_kwargs(monkeypatch, None).get("headers") == {}


# ------------------------------------------------------------------ 集成：假服务器
class _AuthOnlyHandler(BaseHTTPRequestHandler):
    """要求 Authorization: Bearer sk-secret 的假 llama-server（/slots → []）。"""

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer " + KEY:
            self.send_response(401)
            self.end_headers()
            return
        body = json.dumps([]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _run_poller(poller, seconds=0.6):
    async def run():
        task = asyncio.ensure_future(poller.start())
        await asyncio.sleep(seconds)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(run())


def test_online_when_server_requires_bearer():
    srv = HTTPServer(("127.0.0.1", 0), _AuthOnlyHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        poller = LlamaPoller(_cfg(KEY, host="127.0.0.1", port=port), _Events())
        _run_poller(poller)
        assert poller.state["online"] is True
    finally:
        srv.shutdown()


def test_offline_when_key_missing_but_server_requires_it():
    """没配 key 时仍应判离线（且失败计数按预期累积），说明鉴权确实是必要条件。"""
    srv = HTTPServer(("127.0.0.1", 0), _AuthOnlyHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        poller = LlamaPoller(_cfg(None, host="127.0.0.1", port=port), _Events())
        _run_poller(poller)
        assert poller.state["online"] is False
        assert poller._fail_count >= llama_api.FAIL_OFFLINE
    finally:
        srv.shutdown()


# ---------------------------------------------------------- 失败节奏：退避 / 降频
def test_auth_failure_logged_once_with_actionable_reason(caplog):
    """401 只报一次并写清「去哪儿改什么」，同时立刻判离线。

    2026-11-08 实测：2080ai 未填 Engine API Key，按 interval 连撞出 3.8 万条
    401 WARNING —— 日志被刷平，真正的问题反而看不见。
    """
    p = LlamaPoller(_cfg(None), _Events())
    with caplog.at_level(logging.WARNING, logger="llmlens.llama"):
        for i in range(50):
            p._on_fail(float(i), RuntimeError("401"), status=401)
    auth = [r for r in caplog.records if "鉴权失败" in r.getMessage()]
    assert len(auth) == 1
    assert "Engine API Key" in auth[0].getMessage()
    assert p._auth_blocked is True
    assert p._fail_count >= llama_api.FAIL_OFFLINE   # 不必等满 3 次才判离线


def test_auth_blocked_polls_slowly_until_key_is_fixed():
    """永久性错误的下一轮等待固定为 AUTH_RETRY_S（补 key 后无需重启面板即恢复）。"""
    p = LlamaPoller(_cfg(None), _Events())
    p._on_fail(0.0, RuntimeError("403"), status=403)
    assert p._next_delay() == AUTH_RETRY_S


def test_transient_failure_uses_exponential_backoff():
    """连接被拒/超时属瞬态：走指数退避，不锁鉴权闸门。"""
    p = LlamaPoller(_cfg(None), _Events())
    iv = p.cfg.llama.interval
    assert p._next_delay() == iv          # 没失败过 → 正常节奏
    p._on_fail(0.0, OSError("connection refused"))
    assert p._auth_blocked is False
    d1 = p._next_delay()
    assert d1 > iv
    p._on_fail(1.0, OSError("connection refused"))
    assert p._next_delay() > d1          # 继续拉长，直到 30s 上限
