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
    assert "set_start_method('fork'" in script   # py3.14 默认 forkserver，-c 内联脚本必挂
    assert "multiprocessing" in script and "range(12)" in script
    assert "time.time() + 60" in script
    assert "stress-ng" not in cmd


def test_build_mem_speed_cmd():
    cmd = stress_mod.build_mem_speed_cmd(10, 4, 128)
    assert cmd.startswith("setsid nohup timeout 25 python3 -c ")
    assert "> /tmp/llmlens-memspeed.out" in cmd   # 结果写文件供面板回收
    script = shlex.split(cmd)[6]
    assert "b[:] = a" in script
    assert "set_start_method('fork'" in script   # 同上：py3.14 必须钉 fork                   # 整块 copy（读+写）
    assert "W = max(1, 4)" in script
    assert "MB = max(16, 128)" in script
    assert "print('RESULT'" in script
    assert "stress-ng" not in cmd


def test_parse_mem_speed():
    assert stress_mod.parse_mem_speed("") is None
    assert stress_mod.parse_mem_speed("garbage") is None
    assert stress_mod.parse_mem_speed("RESULT 0 5") is None
    r = stress_mod.parse_mem_speed("RESULT 4294967296 4.0\n")
    assert r == {"gbps": 1.1}     # 4 GiB / 4s = 1.074 GB/s（10 进制口径）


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
        if "llmlens-memspeed.out" in cmd:
            return getattr(self, "speed_out", "RESULT 4294967296 4.0\n")
        if "llmlens-vramspeed-g" in cmd:
            return getattr(self, "vram_out", "RESULT 8589934592 8.0\n")
        if "llmlens-gpucalc-g" in cmd:
            return getattr(self, "calc_out", "RESULT 200000000000 10.0\n")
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

    def snapshot(self):
        return {"mid": self.cfg.id, "mem": {"total_mb": 8192},
                "gpu": {"gpus": [{"index": 0}, {"index": 1}]}}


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
    monkeypatch.setattr(stress_mod, "_RESULT_DIR", str(tmp_path / "memspeed"))
    monkeypatch.setattr(stress_mod, "_VRAM_RESULT_DIR", str(tmp_path / "vramspeed"))
    app = create_app(str(tmp_path))
    c = TestClient(app)
    c.__enter__()
    mons = {"h1": StressMon("h1"), "h2": StressMon("h2", has_py=False)}
    app.state.registry = FakeRegistry(mons)
    c._mons = mons
    yield c
    # TestClient 必须 __exit__：blocking portal 的事件循环挂在共享 ThreadPoolExecutor
    # 的 worker 线程上，不关 portal，解释器退出时 _python_exit join 那个 worker → 永久挂死
    # （"假 40 分钟惨案"真身；691ef84 后 create_app lifespan 变重才暴露）
    c.__exit__(None, None, None)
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


def test_start_memspeed_sizing(client):
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "memspeed", "duration_s": 10})
    assert r.status_code == 200
    # 12 核 → 并发封顶 8；8192MB×25%=2GB 预算 → 每块 2048/(2×8)=128 MB（源+目标）
    cmd = client._mons["h1"].ssh.commands[-1]
    assert "W = max(1, 8)" in cmd and "MB = max(16, 128)" in cmd
    assert r.json()["summary"].startswith("内存测速 8 并发")


def test_start_kind_mem_rejected(client):
    # 旧的内存压测 kind 已退役（内存只测速不压测）
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "mem", "duration_s": 30})
    assert r.status_code == 400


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
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "memspeed", "duration_s": 30})
    assert r.status_code == 409
    assert "已有压测/测速" in r.json()["detail"]


def test_stop(client):
    client.post("/api/hosts/h1/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    r = client.post("/api/hosts/h1/sys-stress/stop")
    assert r.status_code == 200 and r.json()["stopped"] == 12345
    # 按进程组杀（setsid 后 PID 即组长）
    assert client._mons["h1"].ssh.commands[-1].startswith("kill -- -12345")
    assert client.get("/api/hosts/h1/sys-stress").json()["running"] is None


def test_stop_without_session_404(client):
    assert client.post("/api/hosts/h1/sys-stress/stop").status_code == 404


def test_memspeed_result_flow_and_persistence(client):
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "memspeed", "duration_s": 5})
    assert r.status_code == 200
    sess = stress_mod.sessions["h1"]
    sess["end"] = __import__("time").time() - 1   # 模拟已到点
    body = client.get("/api/hosts/h1/sys-stress").json()["running"]
    assert body["running"] is False
    assert body["result"] == {"gbps": 1.1}
    # 持久化：重启面板后 overview 仍带上次实测带宽
    assert stress_mod.last_result("h1")["gbps"] == 1.1
    ov = client.get("/api/hosts/h1/overview").json()
    assert ov["mem"]["speed_test"]["gbps"] == 1.1


def test_memspeed_result_missing_after_window(client):
    client.post("/api/hosts/h1/sys-stress/start", json={"kind": "memspeed", "duration_s": 5})
    sess = stress_mod.sessions["h1"]
    now = __import__("time").time()
    sess["end"] = now - (stress_mod.RESULT_LATE_S + 5)
    client._mons["h1"].ssh.speed_out = ""          # 结果文件空（被杀/失败）
    body = client.get("/api/hosts/h1/sys-stress").json()["running"]
    assert body["running"] is False and body.get("result") is None
    cats = [c for c in client._mons["h1"].ssh.commands if "cat " in c]
    client.get("/api/hosts/h1/sys-stress")
    cats2 = [c for c in client._mons["h1"].ssh.commands if "cat " in c]
    assert len(cats) == 1 and len(cats2) == 1      # 过窗口后不再反复 cat


def test_restart_allowed_after_natural_end(client):
    """到点后 timeout 已杀进程，会话自动腾位——用户实报「第二次永远开不了」的根因。"""
    client.post("/api/hosts/h1/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    stress_mod.sessions["h1"]["end"] = __import__("time").time() - 5   # 模拟已到点
    r = client.post("/api/hosts/h1/sys-stress/start", json={"kind": "cpu", "duration_s": 30})
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# 显存测速（vram：ctypes→libcuda D2D 互拷，零安装；主机没有 torch，不可依赖）
# ---------------------------------------------------------------------------

def test_build_vram_cmd():
    cmd = stress_mod.build_vram_cmd(10, 1)
    assert cmd.startswith("setsid nohup timeout 25 python3 -c ")
    assert "> /tmp/llmlens-vramspeed-g1.out" in cmd
    script = shlex.split(cmd)[6]
    assert "libcuda.so" in script                       # 走驱动自带 CUDA
    assert "cuMemcpyDtoDAsync" in script and "cuStreamSynchronize" in script
    assert "byref(dev), 1)" in script                   # 按卡序号选卡
    assert "time.time() + 10" in script
    assert "torch" not in script


def test_start_vram(client):
    r = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "vram", "duration_s": 10, "gpu": 1})
    assert r.status_code == 200
    assert r.json()["summary"].startswith("显存测速 GPU1")
    assert "byref(dev), 1)" in client._mons["h1"].ssh.commands[-1]
    assert stress_mod.sessions["h1#g1"]["gpu"] == 1
    # 主机槽（cpu/memspeed 的坑）看不到 GPU 槽的会话——按钮各查各槽
    assert client.get("/api/hosts/h1/sys-stress").json()["running"] is None
    st = client.get("/api/hosts/h1/sys-stress?gpu=1").json()["running"]
    assert st["kind"] == "vram" and st["running"]
    assert client.get("/api/hosts/h1/sys-stress?gpu=0").json()["running"] is None


def test_gpu_sessions_per_card_isolated(client):
    """两卡可同时跑（曾按主机一坑：GPU0 在测，GPU1 按钮既显示倒计时又开不了新的）。"""
    a = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "vram", "duration_s": 10, "gpu": 0})
    b = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "vram", "duration_s": 10, "gpu": 1})
    assert a.status_code == 200 and b.status_code == 200
    # 同卡才互斥（同一块 GPU 排队，不互踩）
    c = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "gpucalc", "duration_s": 10, "gpu": 1})
    assert c.status_code == 409
    # 与主机槽（cpu）互不占用
    d = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "cpu", "duration_s": 10})
    assert d.status_code == 200
    # 停止按卡：杀 gpu1 不动 gpu0
    s = client.post("/api/hosts/h1/sys-stress/stop?gpu=1")
    assert s.status_code == 200
    assert client.get("/api/hosts/h1/sys-stress?gpu=1").json()["running"] is None
    st0 = client.get("/api/hosts/h1/sys-stress?gpu=0").json()["running"]
    assert st0["kind"] == "vram" and st0["gpu"] == 0


def test_vram_result_per_gpu_persistence(client):
    r = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "vram", "duration_s": 5, "gpu": 1})
    assert r.status_code == 200
    sess = stress_mod.sessions["h1#g1"]
    sess["end"] = __import__("time").time() - 1   # 模拟已到点
    body = client.get("/api/hosts/h1/sys-stress?gpu=1").json()["running"]
    assert body["running"] is False
    assert body["result"] == {"gbps": 1.1}        # 8 GiB/8s，与内存测速同口径
    assert stress_mod.last_result("h1", kind="vram", gpu=1)["gbps"] == 1.1
    assert stress_mod.last_result("h1", kind="vram", gpu=0) is None   # 每卡独立存档
    ov = client.get("/api/hosts/h1/overview").json()
    g1 = [g for g in ov["gpu"]["gpus"] if g["index"] == 1][0]
    assert g1["speed_test"]["gbps"] == 1.1


def test_build_gpu_calc_cmd():
    cmd = stress_mod.build_gpu_calc_cmd(10, 1)
    assert cmd.startswith("setsid nohup timeout 25 python3 -c ")
    assert "> /tmp/llmlens-gpucalc-g1.out" in cmd
    script = shlex.split(cmd)[6]
    assert "libcuda.so" in script                       # 走驱动自带 CUDA（Driver API）
    assert "lens_fma" in script and "fma.rn.f32" in script   # 手写 PTX kernel
    assert "cuModuleLoadData" in script and "cuLaunchKernel" in script
    assert "byref(dev), 1)" in script                   # 按卡序号选卡
    assert "torch" not in script


def test_parse_gpu_calc():
    assert stress_mod.parse_gpu_calc("") is None
    assert stress_mod.parse_gpu_calc("RESULT 0 5") is None
    assert stress_mod.parse_gpu_calc("RESULT x y") is None
    r = stress_mod.parse_gpu_calc("RESULT 200000000000 10.0\n")
    assert r == {"gflops": 20.0}


def test_start_gpucalc(client):
    r = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "gpucalc", "duration_s": 10, "gpu": 1})
    assert r.status_code == 200
    assert r.json()["summary"].startswith("GPU 算力压测 GPU1")
    assert "lens_fma" in client._mons["h1"].ssh.commands[-1]
    assert stress_mod.sessions["h1#g1"]["gpu"] == 1


def test_gpucalc_result_persistence(client):
    r = client.post("/api/hosts/h1/sys-stress/start",
                    json={"kind": "gpucalc", "duration_s": 5, "gpu": 1})
    assert r.status_code == 200
    sess = stress_mod.sessions["h1#g1"]
    sess["end"] = __import__("time").time() - 1
    body = client.get("/api/hosts/h1/sys-stress?gpu=1").json()["running"]
    assert body["running"] is False
    assert body["result"] == {"gflops": 20.0}
    assert stress_mod.last_result("h1", kind="gpucalc", gpu=1)["gflops"] == 20.0
    assert stress_mod.last_result("h1", kind="gpucalc", gpu=0) is None
    ov = client.get("/api/hosts/h1/overview").json()
    g1 = [g for g in ov["gpu"]["gpus"] if g["index"] == 1][0]
    assert g1["calc_test"]["gflops"] == 20.0
