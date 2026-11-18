"""挂起/唤醒分步流水（power_flow 表）+ 开机事件失效 services_cache。

2026-11-18 用户点单两件事同批：
1) 点【立即挂起】/【WOL 唤醒】要看得见过程：检测内存→停服务→发指令 / 发唤醒包→上线→启动服务→读回；
   每步落库（power_flow），前端 after_id 增量拉取渲染时间线。
2) 机器重启后服务页仍显旧数据：poller 静态段带 boot_id，变化=重启 → 删 services_cache 行（事件触发）；
   TTL 45s 仍是兜底定时。
"""
import asyncio
import types

import pytest

from backend.power.policy import PowerScheduler
from backend.power.store import PowerStore
from backend.store import RingBuffer


class FakeSsh:
    def __init__(self, active="active"):
        self.commands = []
        self.active = active

    async def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "suspend" in cmd or "poweroff" in cmd:
            return None
        if "systemctl stop" in cmd:
            return "6100"          # free -m 读回（停服务后已用 MB）
        if "systemctl start" in cmd:
            return self.active
        return "ok"


class FakeMon:
    def __init__(self, mid, unit="llama-server.service", mem=(52566, 64108)):
        self.cfg = types.SimpleNamespace(id=mid, name=mid, systemd_unit=unit)
        self.ssh = FakeSsh()
        used, total = mem
        self.ssh_poller = types.SimpleNamespace(metrics={
            "reachable": True, "gpus": [{"power_w": 5.0, "util_pct": 0.0}],
            "gpu_exit": 0, "cpu": {"usage_pct": 1.0}, "sessions": {"peers": []},
            "mem": {"used_mb": used, "total_mb": total},
        })
        self.ring_host = RingBuffer(100)


class FakeRegistry:
    def __init__(self, mons):
        self.monitors = mons

    def get(self, mid):
        return self.monitors.get(mid)


@pytest.fixture
def pstore(tmp_path):
    return PowerStore(str(tmp_path / "power.db"))


def test_flow_store_roundtrip_and_cursor(pstore):
    a = pstore.add_flow("tvai", "suspend", "begin")
    b = pstore.add_flow("tvai", "suspend", "check_mem", detail="内存 82%")
    c = pstore.add_flow("tvai", "wake", "wol_sent")
    rows = pstore.list_flow("tvai")
    assert [r["id"] for r in rows] == [a, b, c]        # id 升序
    assert rows[1]["detail"] == "内存 82%"
    tail = pstore.list_flow("tvai", after_id=b)
    assert [r["step"] for r in tail] == ["wol_sent"]   # 游标增量
    assert pstore.list_flow("other") == []


def test_suspend_flow_high_mem_stops_service(pstore):
    """内存 82% ≥ 80%：flow = begin → check_mem(ok) → stop_unit(ok，含释放量) → send_cmd。"""
    mon = FakeMon("ai")
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    pstore.upsert_host_config("ai", actions_allowed=1)
    ok = asyncio.run(ps.manual_action("ai", "suspend"))
    assert ok == "suspend"
    steps = [(r["step"], r["status"]) for r in pstore.list_flow("ai")]
    assert steps == [("begin", "ok"), ("check_mem", "ok"), ("stop_unit", "ok"), ("send_cmd", "ok")]
    stop = pstore.list_flow("ai")[2]
    assert "llama-server.service" in stop["detail"] and "52566MB→6100MB" in stop["detail"]
    assert pstore.get_pending_restore("ai") is not None  # 挂号在，醒来恢复


def test_suspend_flow_low_mem_no_stop(pstore):
    """内存 50% < 保护线：check_mem ok（说明无需停），无 stop_unit 步骤。"""
    mon = FakeMon("ai", mem=(32000, 64108))
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    pstore.upsert_host_config("ai", actions_allowed=1)
    asyncio.run(ps.manual_action("ai", "suspend"))
    steps = [r["step"] for r in pstore.list_flow("ai")]
    assert steps == ["begin", "check_mem", "send_cmd"]
    assert "50%" in pstore.list_flow("ai")[1]["detail"]
    assert any("systemctl stop" not in c for c in mon.ssh.commands)
    assert not any("systemctl stop" in c for c in mon.ssh.commands)


def test_poweroff_flow_minimal(pstore):
    mon = FakeMon("ai")
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    pstore.upsert_host_config("ai", actions_allowed=1)
    asyncio.run(ps.manual_action("ai", "poweroff"))
    steps = [r["step"] for r in pstore.list_flow("ai")]
    assert steps == ["begin", "send_cmd"]   # 关机不做内存保护（RAM 随断电清零）


def test_wake_flow_restore_after_online(pstore):
    """上线跳变：wake flow = ssh_up → start_unit → verify(ok)；挂号清除。"""
    mon = FakeMon("tvai")
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    pstore.set_pending_restore("tvai", "llama-server.service", "挂起前内存 82%")
    pol = {"enabled": 0, "window_start": "00:00", "window_end": "23:59", "idle_minutes": 1,
           "action": "suspend", "check_sessions": 0, "report_at": "23:58"}
    # tick1：离线；tick2：上线跳变 → 恢复
    mon.ssh_poller.metrics["reachable"] = False
    asyncio.run(ps._tick_host("tvai", mon, pol, 1000.0))
    mon.ssh_poller.metrics["reachable"] = True
    asyncio.run(ps._tick_host("tvai", mon, pol, 1020.0))
    steps = [(r["step"], r["status"]) for r in pstore.list_flow("tvai") if r["flow"] == "wake"]
    assert steps == [("ssh_up", "ok"), ("start_unit", "ok"), ("verify", "ok")]
    assert pstore.get_pending_restore("tvai") is None


def test_wake_flow_restore_retry_keeps_pending(pstore, monkeypatch):
    """刚醒连接未稳：start 失败 → fail 步骤 + 挂号保留（下次上线再试）。"""
    mon = FakeMon("tvai")
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    pstore.set_pending_restore("tvai", "llama-server.service", "r")
    orig = mon.ssh.exec_command

    async def dead(cmd, timeout=None):
        if "systemctl start" in cmd:
            return None
        return await orig(cmd, timeout)
    monkeypatch.setattr(mon.ssh, "exec_command", dead)
    asyncio.run(ps._restore_pending("tvai", mon))
    steps = [(r["step"], r["status"]) for r in pstore.list_flow("tvai") if r["flow"] == "wake"]
    assert steps == [("start_unit", "fail")]
    assert pstore.get_pending_restore("tvai") is not None
