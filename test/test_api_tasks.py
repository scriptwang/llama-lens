"""API /api/hosts/{id}/tasks：请求明细按引擎能力返回，任何引擎都不能 500。

回归（2026-11-10 夜间巡检发现）：引擎适配器重构把 LogPoller 挂到了 LlamaCppEngine 上，
HostMonitor 本身没有 log_poller，而端点仍写 mon.log_poller.state →
所有主机（含 llama.cpp 主机）一律 AttributeError → HTTP 500。
现在走 EngineAdapter.task_history()：有日志解析的引擎给明细，其余返回空。
"""
import pytest
from fastapi.testclient import TestClient

from backend.ctl import config as ctl_config
from backend.engine.base import EngineAdapter
from backend.main import create_app


class _Engine:
    """替身引擎：只提供 task_history 能力。"""

    def __init__(self, hist=None, available=False):
        self._hist = hist if hist is not None else []
        self._available = available

    def task_history(self):
        return list(self._hist), self._available


class _Mon:
    def __init__(self, engine):
        self.engine = engine


class _Reg:
    def __init__(self, mons):
        self.monitors = mons

    def get(self, mid):
        return self.monitors.get(mid)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    app = create_app(str(tmp_path))
    c = TestClient(app)
    c.__enter__()
    app.state.registry = _Reg({"ai": _Mon(_Engine())})
    try:
        yield c
    finally:
        c.__exit__(None, None, None)


def test_base_engine_has_no_task_history():
    """基类默认：没有日志解析的引擎 → 空明细 + 日志不可用（上层不看引擎名）。"""
    eng = EngineAdapter(None, None, None, None)
    assert eng.task_history() == ([], False)


def test_tasks_non_log_engine_empty(client):
    r = client.get("/api/hosts/ai/tasks")
    assert r.status_code == 200
    assert r.json() == {"host_id": "ai", "log_available": False, "tasks": []}


def test_tasks_new_to_old_and_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    hist = [{"ts": float(i), "dur_ms": i} for i in range(1, 6)]  # 旧→新
    app = create_app(str(tmp_path))
    c = TestClient(app)
    c.__enter__()
    app.state.registry = _Reg({"ai": _Mon(_Engine(hist, True))})
    try:
        body = c.get("/api/hosts/ai/tasks?limit=3").json()
        assert body["log_available"] is True
        assert [t["ts"] for t in body["tasks"]] == [5.0, 4.0, 3.0]
        assert c.get("/api/hosts/ai/tasks").json()["tasks"][0]["ts"] == 5.0
    finally:
        c.__exit__(None, None, None)


def test_tasks_unknown_host_404(client):
    assert client.get("/api/hosts/nope/tasks").status_code == 404
