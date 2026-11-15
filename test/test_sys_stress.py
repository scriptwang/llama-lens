"""主机压测模块（backend/stress.py + /api/hosts/{id}/sys-stress/*）：纯函数 + TestClient fake registry。

注意：与 test/test_stress.py（引擎推理压测 POST /api/hosts/{id}/stress）是两套东西，
本文件只覆盖纯 python3 的 CPU/内存压测（路径带 sys-stress 前缀，免安装）。
"""
import shlex
import types

import pytest
from fastapi.testclient import TestClient

from backend import stress as stress_mod
from backend.ctl import config as ctl_config
from backend.main import create_app


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------

def test_build_cpu_cmd():
    cmd = stress_mod.build_cpu_cmd(60, 12)
    assert cmd.startswith("setsid nohup timeout 75 python3 -c ")
    assert cmd.endswith("echo $!")
    # 内联脚本经 shlex.quote 包裹后必须能原样还原（换行/引号不被 shell 吃掉）
    script = shlex.split(cmd)[6]
    assert "multiprocessing" in script and "range(12)" in script
    assert "time.time() + 60" in script
    assert "stress-ng" not in cmd


def test_build_mem_cmd():
    cmd = stress_mod.build_mem_cmd(120, 2, 8)
    script = shlex.split(cmd)[6]
    assert "bytearray" in script
    assert "W = max(1, 2)" in script
    assert "8 // W" in script  # 每 worker 分到 8//2=4 GB


def test_mem_plan_clamped():
    assert stress_mod._mem_plan(8192) == 2            # 8 GB 可用 → 2 GB
    assert stress_mod._mem_plan(1024 * 512) == 24     # 512 GB 可用 → 封顶 24
    assert stress_mod._mem_plan(None) == 1            # 拿不到数据 → 下限 1
    assert stress_mod._mem_plan(1024) == 1            # 1 GB 可用 → 下限 1


# ---------------------------------------------------------------------------
# API（fake registry，SSH 全 stub）
# ---------------------------------------------------------------------------

class StressSsh:
    def __init__(self, has_py=True):
        self.has_py = has_py
        self.commands = []

    async def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "command -v python3" in cmd:
            return "yes" if self.has_py else ""
        if "setsid nohup" in cmd:
            return "12345\n"
        if cmd.startswith("kill"):
            return None
        return ""


class StressMon:
    def __init__(self, mid, has_py=True):
        self.cfg = types.SimpleNamespace(id=mid, name=mid)
        self.ssh = StressSsh(has_py)
        self.ssh_poller = types.SimpleNamespace(
            metrics={"reachable": True,
                     "cpu": {"cores": 12},
                     "mem": {"available_mb": 8192}},
            ssh=self.ssh)


class FakeRegistry:
    def __init__(self, mons):
        self.monitors = mons

    def get(self, mid):
        return self.monitors.get(mid)


@pytest.fixture
def client(tmp_path, monkeypatch):
    stress_mod.sessions.clear()
    stress_mod._available_cache.clear()
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    app = create_app(str(tmp_path))
    c = TestClient(app)
    c.__enter__()
    mons = {"h1": StressMon("h1"), "h2": StressMon("h2", has_py=False)}
    app.state.registry = FakeRegistry(mons)
    c._mons = mons
    yield c
    stress_mod.sessions.clear()
    stress_mod._available_cache.clear()


def test_status_no_session(client):
    r = client.get("/api/hosts/h1/sys-stress")
    assert r.status_code == 200
    assert r.json() == {"available": True, "running": None}


def test_status_no_python3(client):
    r = client.get("/api/hosts/h2/sys-stress")
    assert r.json() == {"available": False, "running": None}


def test_status_unknown_host_404(client):
    assert client.get("/api/hosts/nope/sys-stress").status_code == 404


def test_start_cpu_success(client):
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    assert r.status_code == 200
    body = r.json()
    assert body["pid"] == 12345 and body["duration"] == 30
    st = client.get("/api/hosts/h1/sys-stress").json()["running"]
    assert st["kind"] == "cpu" and st["running"] and st["remaining_s"] > 0
    # 下发的是全核数压测
    assert "range(12)" in client._mons["h1"].ssh.commands[-1]


def test_start_mem_uses_25pct_available(client):
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "mem", "duration_s": 60})
    assert r.status_code == 200
    # 8192 MB 可用 × 25% = 2 GB
    assert "2 // W" in client._mons["h1"].ssh.commands[-1]


def test_start_rejects_bad_duration(client):
    assert client.post("/api/hosts/h1/sys-stress/start",
                       json={"kind": "cpu", "duration_s": 1}).status_code == 400
    assert client.post("/api/hosts/h1/sys-stress/start",
                       json={"kind": "cpu", "duration_s": 9999}).status_code == 400


def test_start_rejects_unknown_kind(client):
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "gpu", "duration_s": 30})
    assert r.status_code == 400


def test_start_without_python3_503(client):
    r = client.post("/api/hosts/h2/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    assert r.status_code == 503
    assert "python3" in r.json()["detail"]


def test_install_route_gone(client):
    # install 已删（纯 python3 免安装）；POST 被拒即可（404 无路由，或被别的路径兜住的 405）
    assert client.post("/api/hosts/h2/sys-stress/install").status_code in (404, 405)


def test_start_blocked_while_running(client):
    client.post("/api/hosts/h1/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "mem", "duration_s": 30})
    assert r.status_code == 409
    assert "已有压测" in r.json()["detail"]


def test_stop(client):
    client.post("/api/hosts/h1/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    r = client.post("/api/hosts/h1/sys-stress/stop")
    assert r.status_code == 200 and r.json()["stopped"] == 12345
    # 按进程组杀（setsid 后 PID 即组长）
    assert client._mons["h1"].ssh.commands[-1].startswith("kill -- -12345")
    assert client.get("/api/hosts/h1/sys-stress").json()["running"] is None


def test_stop_without_session_404(client):
    assert client.post("/api/hosts/h1/sys-stress/stop").status_code == 404
