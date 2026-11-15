"""主机压测模块（backend/stress.py + /api/hosts/{id}/sys-stress/*）：纯函数 + TestClient fake registry。

注意：与 test/test_stress.py（引擎推理压测 POST /api/hosts/{id}/stress）是两套东西，
本文件只覆盖 stress-ng 的 CPU/内存压测（路径带 sys-stress 前缀）。
"""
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
    assert "stress-ng --cpu 12" in cmd
    assert "--timeout 60s" in cmd
    assert cmd.startswith("setsid nohup")
    assert cmd.endswith("echo $!")


def test_build_mem_cmd():
    cmd = stress_mod.build_mem_cmd(120, 2, 8)
    assert "stress-ng --vm 2 --vm-bytes 8G" in cmd
    assert "--timeout 120s" in cmd


def test_mem_plan_clamped():
    assert stress_mod._mem_plan(8192) == 2            # 8 GB 可用 → 2 GB
    assert stress_mod._mem_plan(1024 * 512) == 24     # 512 GB 可用 → 封顶 24
    assert stress_mod._mem_plan(None) == 1            # 拿不到数据 → 下限 1
    assert stress_mod._mem_plan(1024) == 1            # 1 GB 可用 → 下限 1


# ---------------------------------------------------------------------------
# API（fake registry，SSH 全 stub）
# ---------------------------------------------------------------------------

class StressSsh:
    def __init__(self, installed=True):
        self.installed = installed
        self.commands = []

    async def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "command -v stress-ng" in cmd:
            return "yes" if self.installed else ""
        if "apt-get install" in cmd:
            self.installed = True
            return ""
        if "setsid nohup stress-ng" in cmd:
            return "12345\n"
        if cmd.startswith("kill"):
            return None
        return ""


class StressMon:
    def __init__(self, mid, installed=True):
        self.cfg = types.SimpleNamespace(id=mid, name=mid)
        self.ssh = StressSsh(installed)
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
    mons = {"h1": StressMon("h1"), "h2": StressMon("h2", installed=False)}
    app.state.registry = FakeRegistry(mons)
    c._mons = mons
    yield c
    stress_mod.sessions.clear()
    stress_mod._available_cache.clear()


def test_status_no_session(client):
    r = client.get("/api/hosts/h1/sys-stress")
    assert r.status_code == 200
    assert r.json() == {"available": True, "running": None}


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
    assert "stress-ng --cpu 12" in client._mons["h1"].ssh.commands[-1]


def test_start_mem_uses_25pct_available(client):
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "mem", "duration_s": 60})
    assert r.status_code == 200
    # 8192 MB 可用 × 25% = 2 GB
    assert "--vm-bytes 2G" in client._mons["h1"].ssh.commands[-1]


def test_start_rejects_bad_duration(client):
    assert client.post("/api/hosts/h1/sys-stress/start",
                       json={"kind": "cpu", "duration_s": 1}).status_code == 400
    assert client.post("/api/hosts/h1/sys-stress/start",
                       json={"kind": "cpu", "duration_s": 9999}).status_code == 400


def test_start_rejects_unknown_kind(client):
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "gpu", "duration_s": 30})
    assert r.status_code == 400


def test_start_when_not_installed_409(client):
    r = client.post("/api/hosts/h2/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    assert r.status_code == 409
    assert "stress-ng" in r.json()["detail"]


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


def test_install_flow(client):
    # 未安装 → 探测不可用
    assert client.get("/api/hosts/h2/sys-stress").json()["available"] is False
    r = client.post("/api/hosts/h2/sys-stress/install")
    assert r.status_code == 200
    assert any("apt-get install -y -qq stress-ng" in c for c in client._mons["h2"].ssh.commands)
    # 安装后可用（install 内 force 重探测）
    assert client.get("/api/hosts/h2/sys-stress").json()["available"] is True
    # 重复安装 → 409
    assert client.post("/api/hosts/h2/sys-stress/install").status_code == 409
