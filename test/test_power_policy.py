"""PowerScheduler 调度逻辑：空闲累计 → 动作、降级、窗口/离线重置、心跳自愈、报告触发。"""
import asyncio
import time
import types

import pytest

from backend.power.policy import PowerScheduler
from backend.power.store import PowerStore
from backend.store import RingBuffer


class FakeSsh:
    def __init__(self):
        self.commands = []

    async def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "suspend" in cmd or "poweroff" in cmd:
            return None  # 挂起/关机后连接断开（预期）
        return "ok"


class FakeMon:
    def __init__(self, mid, name, metrics):
        self.cfg = types.SimpleNamespace(id=mid, name=name)
        self.ssh = FakeSsh()
        self.ssh_poller = types.SimpleNamespace(metrics=metrics)
        self.ring_host = RingBuffer(100)


class FakeRegistry:
    def __init__(self, mons):
        self.monitors = mons

    def get(self, mid):
        return self.monitors.get(mid)


def _idle_metrics():
    return {
        "reachable": True,
        "gpus": [{"power_w": 20.0, "util_pct": 2.0}],
        "gpu_exit": 0,
        "cpu": {"usage_pct": 2.0},
        "sessions": {"peers": []},
    }


def _busy_metrics():
    m = _idle_metrics()
    m["gpus"] = [{"power_w": 200.0, "util_pct": 90.0}]
    return m


def _set_policy(pstore, action="log", enabled=1, idle_minutes=1, **over):
    d = {"enabled": enabled, "window_start": "00:00", "window_end": "23:59",
         "idle_minutes": idle_minutes, "action": action, "check_sessions": 1,
         "report_at": "23:58"}
    d.update(over)
    return pstore.set_policy(d)


def _arm(pstore, *mids):
    """三值填齐（2026-11-30 口径：任一缺值=永不判空闲）：GPU 20 / CPU 45 / 主板 40。
    1 卡空闲机 est=105 < 判定线 131.2；busy 机 GPU 200W est=285 顶线。"""
    for mid in mids:
        pstore.upsert_host_config(mid, gpu_idle_w=20, cpu_idle_w=45, mobo_idle_w=40)


@pytest.fixture
def pstore(tmp_path):
    return PowerStore(str(tmp_path / "power.db"))


@pytest.fixture
def in_window(monkeypatch):
    """恒在检测窗内（避免测试受真实时钟影响）。"""
    monkeypatch.setattr("backend.power.policy.in_window", lambda *a, **k: True)
    return True


def test_idle_start_then_log_action(pstore, in_window):
    """短空闲段（< SPELL_LOG_DELAY_S）不写 idle_start，但照样触发动作与累计。"""
    _set_policy(pstore, action="log")
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)

    asyncio.run(ps.tick_once())  # 首次空闲：开始累计（碎段闸门还没到，不写审计）
    assert ps.detectors["ai"].idle_since is not None
    assert pstore.list_actions() == []

    # 手动把 idle_since 推到超过阈值 → 下一 tick 触发动作
    ps.detectors["ai"].idle_since = time.time() - 70
    asyncio.run(ps.tick_once())
    acts = pstore.list_actions()
    assert acts[0]["action"] == "action_log"
    assert "dry-run" in acts[0]["detail"]
    # 70s < SPELL_LOG_DELAY_S：整段空闲不留 idle_start 噪音
    assert not [a for a in acts if a["action"] == "idle_start"]
    # 动作后 idle_since 重置为 now（可再次触发，与 idlehub 一致）
    assert time.time() - ps.detectors["ai"].idle_since < 5
    # 无真实 SSH 命令
    assert mon.ssh.commands == []


def test_idle_start_logged_once_after_spell_delay(pstore, in_window):
    """空闲段满 SPELL_LOG_DELAY_S 才补写 idle_start，且整段只写一次。"""
    _set_policy(pstore, action="log", idle_minutes=600)  # 不触发动作，只看审计
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)

    asyncio.run(ps.tick_once())   # 空闲开始
    asyncio.run(ps.tick_once())   # 段长仍 < 5 分钟 → 不写
    assert pstore.list_actions() == []

    ps.detectors["ai"].idle_since = time.time() - 310
    asyncio.run(ps.tick_once())   # 满 5 分钟 → 补写一次
    assert [a["action"] for a in pstore.list_actions()] == ["idle_start"]
    assert ps.detectors["ai"].idle_start_logged is True

    ps.detectors["ai"].idle_since = time.time() - 600
    asyncio.run(ps.tick_once())   # 更久也不重复写（同一空闲段只记一次）
    assert len(pstore.list_actions()) == 1


def test_suspend_executes_without_legacy_gate(pstore, in_window):
    """2026-11-29 定稿：actions_allowed 闸门已删。策略开+达标 → 直接 suspend，无降级。"""
    _set_policy(pstore, action="suspend")   # 主机 config 默认 actions_allowed=0，不再影响
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    asyncio.run(ps.tick_once())  # 建立 detector + idle_since
    ps.detectors["ai"].idle_since = time.time() - 70
    asyncio.run(ps.tick_once())
    acts = pstore.list_actions()
    assert acts[0]["action"] == "action_suspend"
    assert "降级" not in acts[0]["detail"]
    assert any("suspend" in c for c in mon.ssh.commands)


def test_suspend_executed_when_authorized(pstore, in_window):
    _set_policy(pstore, action="suspend")
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    ps.detectors["ai"].idle_since = time.time() - 70
    asyncio.run(ps.tick_once())
    acts = pstore.list_actions()
    assert acts[0]["action"] == "action_suspend"
    assert mon.ssh.commands == ["systemctl suspend"]
    d = ps.detectors["ai"]
    assert d.last_action == "suspend"


def test_poweroff_executed_when_authorized(pstore, in_window):
    _set_policy(pstore, action="poweroff")
    _arm(pstore, "tvai")
    mon = FakeMon("tvai", "TV", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    ps.detectors["tvai"].idle_since = time.time() - 70
    asyncio.run(ps.tick_once())
    assert pstore.list_actions()[0]["action"] == "action_poweroff"
    assert mon.ssh.commands == ["systemctl poweroff"]


def _long_idle(ps, mid, seconds=310):
    """把当前空闲段拉长到超过 SPELL_LOG_DELAY_S（以便 idle_break 有对象）。"""
    ps.detectors[mid].idle_since = time.time() - seconds


def test_idle_break_on_busy(pstore, in_window):
    _set_policy(pstore, idle_minutes=60)
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)
    asyncio.run(ps.tick_once())
    assert ps.detectors["ai"].idle_since is not None
    _long_idle(ps, "ai")
    asyncio.run(ps.tick_once())  # 满 5 分钟 → idle_start 落审计
    assert pstore.list_actions()[0]["action"] == "idle_start"
    mon.ssh_poller.metrics = _busy_metrics()  # 负载恢复
    asyncio.run(ps.tick_once())
    assert ps.detectors["ai"].idle_since is None
    acts = pstore.list_actions()
    assert acts[0]["action"] == "idle_break"
    assert "中断" in acts[0]["detail"]


def test_short_spell_break_is_silent(pstore, in_window):
    """碎段（<5 分钟）：不打审计，但空闲累计必须立即清零（挂起安全性不受影响）。

    2026-11-06 00:02–00:32 tvai 在阈值线上抖出 30+ 对 idle_start/idle_break，
    这条锁死"沉默但不失守"的行为。
    """
    _set_policy(pstore, idle_minutes=60)
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)
    asyncio.run(ps.tick_once())
    assert ps.detectors["ai"].idle_since is not None
    mon.ssh_poller.metrics = _busy_metrics()
    asyncio.run(ps.tick_once())
    assert ps.detectors["ai"].idle_since is None
    assert pstore.list_actions() == []


def test_idle_flap_needs_consecutive_idle_ticks(pstore, in_window):
    """进入 idle 需连续 settle_idle_ticks 个 tick；离开立即生效（迟滞只收紧挂起方向）。"""
    _set_policy(pstore, idle_minutes=60)
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)  # 默认 settle=3
    asyncio.run(ps.tick_once())            # 冷启动：无历史态，直接采纳即时判定
    d = ps.detectors["ai"]
    assert d.state == "idle" and d.idle_since is not None
    mon.ssh_poller.metrics = _busy_metrics()
    asyncio.run(ps.tick_once())            # 立即出 idle
    assert d.state == "busy" and d.idle_since is None

    mon.ssh_poller.metrics = _idle_metrics()
    asyncio.run(ps.tick_once())            # 1/3：即时 idle，稳定态仍 busy
    assert d.raw_state == "idle" and d.state == "busy" and d.idle_since is None
    asyncio.run(ps.tick_once())            # 2/3：仍未切换
    assert d.state == "busy" and d.idle_since is None
    asyncio.run(ps.tick_once())            # 3/3：切到 idle，重新开始累计
    assert d.state == "idle" and d.idle_since is not None
    assert pstore.list_actions() == []


def test_offline_resets_idle(pstore, in_window):
    _set_policy(pstore, idle_minutes=60)
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)
    asyncio.run(ps.tick_once())
    _long_idle(ps, "ai")
    asyncio.run(ps.tick_once())  # idle_start 落审计
    mon.ssh_poller.metrics = {"reachable": False}
    asyncio.run(ps.tick_once())
    assert ps.detectors["ai"].idle_since is None
    assert pstore.list_actions()[0]["action"] == "idle_break"


def test_window_exit_resets_idle(pstore, monkeypatch):
    _set_policy(pstore, idle_minutes=60)
    monkeypatch.setattr("backend.power.policy.in_window", lambda *a, **k: False)
    import backend.power.policy as pp
    d = pp.PowerDetector("ai", set())
    d.idle_since = time.time() - 400
    d.idle_start_logged = True   # 该段已写过 idle_start
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    ps.detectors["ai"] = d
    asyncio.run(ps.tick_once())
    assert d.idle_since is None
    assert pstore.list_actions()[0]["action"] == "idle_break"
    assert "检测窗口" in pstore.list_actions()[0]["detail"]


def test_policy_disabled_no_actions(pstore, in_window):
    _set_policy(pstore, action="poweroff", enabled=0)
    pstore.upsert_host_config("ai", actions_allowed=1)
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    assert mon.ssh.commands == []
    assert pstore.list_actions() == []
    assert ps.detectors["ai"].idle_since is None


def test_per_host_error_isolated(pstore, monkeypatch):
    """单主机 tick 异常不得影响其他主机（per-host try/except）。"""
    _set_policy(pstore, idle_minutes=1)

    class BoomMetrics:
        """metrics.get('cpu') 抛错（检测器只读 get，模拟该键解析失败）。"""

        def __init__(self, base):
            self._base = base

        def get(self, k, default=None):
            if k == "cpu":
                raise RuntimeError("boom")
            return self._base.get(k, default)

    _arm(pstore, "good")
    bad = FakeMon("bad", "坏主机", _idle_metrics())
    bad.ssh_poller.metrics = BoomMetrics(_idle_metrics())
    good = FakeMon("good", "好主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"bad": bad, "good": good}), pstore, None)

    asyncio.run(ps.tick_once())
    # bad 主机解析失败（evaluate 内取 cpu 抛错）→ 不累计空闲；good 正常开始累计
    assert ps.detectors["bad"].idle_since is None
    assert ps.detectors["good"].idle_since is not None
    assert ps.last_error is None  # per-host 隔离，不算 tick 级错误


def test_scheduler_heartbeat_survives_tick_error(pstore, monkeypatch):
    """idlehub 教训回归：tick 级异常只记 last_error + 心跳，任务绝不死亡。"""
    _set_policy(pstore, idle_minutes=1)
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)

    async def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(PowerScheduler, "tick_once", boom)
    monkeypatch.setattr("backend.power.policy.TICK_S", 0.05)

    async def run_loop():
        await ps.start()
        await asyncio.sleep(0.25)
        assert ps.last_tick > 0          # 心跳在推进
        assert ps.last_error and "boom" in ps.last_error
        assert ps.health()["running"]
        await ps.stop()

    asyncio.run(run_loop())
    assert ps.last_error is not None


def test_report_generation_trigger(pstore, monkeypatch):
    """report_at 时刻自动生成夜间报告（固定时钟，确定性）。"""
    from datetime import datetime

    # 固定"当前时刻" = 2026-11-04 09:05:00（本地时区）
    fixed_dt = datetime(2026, 11, 4, 9, 5, 0)
    fixed_ts = fixed_dt.timestamp()

    class FakeTime:
        @staticmethod
        def time():
            return fixed_ts

    class FakeDatetime:
        @staticmethod
        def fromtimestamp(ts, tz=None):   # 判窗可带显式 tz（power.timezone），测试固定本地
            return datetime.fromtimestamp(ts)

    monkeypatch.setattr("backend.power.policy.time", FakeTime)
    monkeypatch.setattr("backend.power.policy.datetime", FakeDatetime)

    from backend.power import report as report_mod
    w0, w1 = report_mod.report_window("2026-11-04")
    rows = []
    t = w0
    while t < w1:
        rows.append((t, 2.0, None, None, None, None, None,
                     '{"0": {"util_avg": 2.0, "power_avg": 20.0}}'))
        t += 60

    class FakeHistory:
        def query_host_1m(self, mid, a, b, stride=1):
            return [r for r in rows if a <= r[0] <= b]

        def query_events_range(self, mid, a, b, limit=500):
            return []

    _set_policy(pstore, action="log", idle_minutes=60, report_at="09:05")
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, FakeHistory())

    asyncio.run(ps.tick_once())
    rep = pstore.get_report("2026-11-04")
    assert rep is not None
    assert "夜间功耗报告" in rep["content"]
    # 窗口 12.5h × 105W（主板 40 + CPU 45 + GPU 实测 20）= 1312.5 Wh（±1 分钟边界）
    import re
    m = re.search(r"总估算能耗 \*\*([\d.]+) Wh", rep["content"])
    assert m, rep["content"]
    assert 1300 < float(m.group(1)) < 1340
    # 同分钟重复 tick 不重复生成
    asyncio.run(ps.tick_once())
    assert pstore.list_reports()[0]["generated_at"] == rep["generated_at"]


def test_report_backfill_when_minute_missed(pstore, monkeypatch):
    """错过 report_at 那一分钟也要补生成当天报告。

    旧写法 cur_min == report_at_min 等于把当天报告押在"面板正好在 09:05 那一分钟
    活着并且跑了一次 tick"上：09:05 前后重启/宕机，那天就永远没有夜间报告。
    报告窗口（D-1 21:00 → D 09:30）在 report_at 前已闭合，所以之后补算内容不变。
    """
    from datetime import datetime

    class FakeHistory:
        def query_host_1m(self, mid, a, b, stride=1):
            return []

        def query_events_range(self, mid, a, b, limit=500):
            return []

    def run_first_tick_at(hh, mm):
        fixed_ts = datetime(2026, 11, 4, hh, mm, 0).timestamp()

        class FakeTime:
            @staticmethod
            def time():
                return fixed_ts

        class FakeDatetime:
            @staticmethod
            def fromtimestamp(ts, tz=None):
                return datetime.fromtimestamp(ts)

        monkeypatch.setattr("backend.power.policy.time", FakeTime)
        monkeypatch.setattr("backend.power.policy.datetime", FakeDatetime)
        _set_policy(pstore, action="log", idle_minutes=60, report_at="09:05")
        mon = FakeMon("ai", "AI主机", _idle_metrics())
        ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, FakeHistory())
        asyncio.run(ps.tick_once())
        return pstore.get_report("2026-11-04")

    assert run_first_tick_at(8, 59) is None      # 窗口未闭合：不该生成
    rep = run_first_tick_at(14, 30)              # 错过 09:05：当天补生成
    assert rep is not None
    assert "夜间功耗报告 2026-11-04" in rep["content"]


# ---------------- 手动动作（功耗页「立即挂起/关机」按钮，2026-11-08）----------------

def test_manual_action_no_legacy_gate(pstore, in_window):
    """手动按钮不再被 actions_allowed 拦：人按下按钮就是授权本身。"""
    _set_policy(pstore, action="suspend")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    asyncio.run(ps.manual_action("ai", "suspend"))
    assert any("suspend" in c for c in mon.ssh.commands)


def test_manual_action_ignores_window_and_idle_accumulation(pstore, monkeypatch):
    """手动动作不看检测窗口、也不要求空闲累计：用户就是要现在挂起。

    策略 action 是 log 也照样执行（手动意图优先于自动动作类型），
    但仍走同一条审计路径。
    """
    monkeypatch.setattr("backend.power.policy.in_window", lambda *a, **k: False)
    _set_policy(pstore, action="log")
    pstore.upsert_host_config("ai", actions_allowed=1)
    mon = FakeMon("ai", "AI主机", _busy_metrics())   # 繁忙主机：自动路径绝不会挂起它
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    assert ps.detectors["ai"].idle_since is None
    asyncio.run(ps.manual_action("ai", "suspend"))
    assert mon.ssh.commands == ["systemctl suspend"]
    acts = pstore.list_actions()
    assert acts[0]["action"] == "action_suspend"
    assert "手动" in acts[0]["detail"]
    # 手动动作后空闲累计被打断，不会紧接着再触发一次自动动作
    assert ps.detectors["ai"].idle_since is None


def test_manual_action_rejects_unknown_host_and_bad_action(pstore, in_window):
    pstore.upsert_host_config("ai", actions_allowed=1)
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    with pytest.raises(KeyError):
        asyncio.run(ps.manual_action("nope", "suspend"))
    with pytest.raises(ValueError):
        asyncio.run(ps.manual_action("ai", "reboot"))
    assert mon.ssh.commands == []


def test_manual_action_failure_is_audited_and_raised(pstore, in_window):
    """SSH 执行失败：写 action_error 审计，并让 API 侧拿到失败（不假装成功）。"""
    pstore.upsert_host_config("ai", actions_allowed=1)
    mon = FakeMon("ai", "AI主机", _idle_metrics())

    class BrokenSsh:
        async def exec_command(self, cmd, timeout=None):
            raise OSError("SSH session not active")

    mon.ssh = BrokenSsh()
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    with pytest.raises(RuntimeError):
        asyncio.run(ps.manual_action("ai", "poweroff"))
    assert pstore.list_actions()[0]["action"] == "action_error"


def test_auto_action_failure_does_not_kill_tick(pstore, in_window):
    """自动路径的执行失败仍被吞在 _do_action 内（调度任务不得因一次失败而死）。"""
    _arm(pstore, "ai")
    _set_policy(pstore, action="suspend")
    mon = FakeMon("ai", "AI主机", _idle_metrics())

    class BrokenSsh:
        async def exec_command(self, cmd, timeout=None):
            raise OSError("SSH session not active")

    mon.ssh = BrokenSsh()
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    ps.detectors["ai"].idle_since = time.time() - 70
    asyncio.run(ps.tick_once())          # 不抛异常
    assert pstore.list_actions()[0]["action"] == "action_error"
    assert ps.last_error is None         # tick 未被异常打断


def test_tick_uses_per_host_policy(pstore, in_window):
    """2026-11-15：空闲判定必须按各主机自己的策略（power_host_policy）走。

    报障原文：「改了一台主机的，其他主机的全部都被改掉了」——tick 原来一次
    get_policy() 全局行套所有主机。本测试锁死隔离：ai 有 1 分钟/挂起的
    主机策略，tvai 没保存过（回退全局 999 分钟/log）；同时空闲 70 秒，
    只有 ai 被挂起，tvai 只累计不动作。
    """
    _set_policy(pstore, action="log", idle_minutes=999)   # 全局兜底：保守到不会动手
    pstore.set_host_policy("ai", {"enabled": 1, "window_start": "00:00",
                                  "window_end": "24:00", "idle_minutes": 1,
                                  "action": "suspend", "check_sessions": 1})
    _arm(pstore, "ai", "tvai")
    mon_ai = FakeMon("ai", "AI主机", _idle_metrics())
    mon_tvai = FakeMon("tvai", "TVAI", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon_ai, "tvai": mon_tvai}), pstore, None,
                        settle_idle_ticks=1)

    asyncio.run(ps.tick_once())                    # 两台都开始累计空闲
    ps.detectors["ai"].idle_since = time.time() - 70
    ps.detectors["tvai"].idle_since = time.time() - 70
    asyncio.run(ps.tick_once())

    assert mon_ai.ssh.commands == ["systemctl suspend"]   # ai 按自己的 1 分钟阈值真挂起
    acts = pstore.list_actions()
    assert [a for a in acts if a["mid"] == "ai" and a["action"] == "action_suspend"]
    assert mon_tvai.ssh.commands == []                    # tvai 仍按全局 999 分钟：只累计
    assert not [a for a in acts if a["mid"] == "tvai"]


# ---------------------------------------------------------------------------
# 挂起前内存保护（2026-11-18 用户实报：RAM 高占用直接 suspend 会拖死系统）
# ---------------------------------------------------------------------------

def _mem_metrics(used=53368, total=64108):
    m = _busy_metrics()
    m["mem"] = {"total_mb": total, "used_mb": used}
    return m


class _GuardSsh(FakeSsh):
    async def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "suspend" in cmd or "poweroff" in cmd:
            return None
        if "systemctl start" in cmd:
            return "active"
        if "systemctl stop" in cmd:
            return "ok\n6100"   # free 读回：停后占用 6100MB
        return "ok"


def _guard_mon(mid="tvai", unit="llama-tvai", metrics=None):
    mon = FakeMon(mid, mid.upper(), metrics or _mem_metrics())
    mon.cfg.systemd_unit = unit
    mon.ssh = _GuardSsh()
    return mon


def test_suspend_guard_stops_engine_when_mem_high(pstore, in_window):
    """83% 内存 + 已配置 unit：先 stop（带 free 读回）再 suspend，挂号落库，审计可见。"""
    _set_policy(pstore, action="suspend")
    pstore.upsert_host_config("tvai", actions_allowed=1)
    mon = _guard_mon()
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    asyncio.run(ps.tick_once())   # 建立在线基线
    asyncio.run(ps.manual_action("tvai", "suspend"))
    stop_idx = [i for i, c in enumerate(mon.ssh.commands) if "systemctl stop llama-tvai" in c]
    susp_idx = [i for i, c in enumerate(mon.ssh.commands) if c == "systemctl suspend"]
    assert stop_idx and susp_idx and stop_idx[0] < susp_idx[0], mon.ssh.commands
    pend = pstore.get_pending_restore("tvai")
    assert pend and pend["unit"] == "llama-tvai"
    acts = pstore.list_actions()
    assert "已先停 llama-tvai" in acts[0]["detail"] and "53368MB→6100MB" in acts[0]["detail"]


def test_suspend_guard_skips_when_mem_low(pstore, in_window):
    """内存充裕（12%）：不 stop、不挂号——保护只在需要时出手。"""
    _set_policy(pstore, action="suspend")
    pstore.upsert_host_config("tvai", actions_allowed=1)
    mon = _guard_mon(metrics=_mem_metrics(used=8000))
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    asyncio.run(ps.manual_action("tvai", "suspend"))
    assert not any("systemctl stop" in c for c in mon.ssh.commands)
    assert pstore.get_pending_restore("tvai") is None


def test_suspend_guard_no_unit_configured(pstore, in_window):
    """内存高但主机没配 systemd_unit：无从停起——只审计提示，不阻断挂起。"""
    _set_policy(pstore, action="suspend")
    pstore.upsert_host_config("tvai", actions_allowed=1)
    mon = _guard_mon(unit="")
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    asyncio.run(ps.manual_action("tvai", "suspend"))
    assert mon.ssh.commands == ["systemctl suspend"]
    assert pstore.get_pending_restore("tvai") is None
    assert "未配置 systemd 服务" in pstore.list_actions()[0]["detail"]


def test_pending_restore_on_wake(pstore, in_window):
    """断线→上线跳变：挂号服务自动 start（is-active=active），挂号清号，审计落一条。"""
    _set_policy(pstore, action="log", enabled=0)  # 策略关了也要认旧账
    metrics = _mem_metrics()
    metrics["reachable"] = False
    mon = _guard_mon(metrics=metrics)
    pstore.set_pending_restore("tvai", "llama-tvai", "挂起前内存 83%")
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    asyncio.run(ps.tick_once())   # 离线基线
    mon.ssh_poller.metrics["reachable"] = True
    asyncio.run(ps.tick_once())   # 上线跳变 → 恢复
    assert any("systemctl start llama-tvai" in c for c in mon.ssh.commands)
    assert pstore.get_pending_restore("tvai") is None
    assert pstore.list_actions()[0]["action"] == "restore_ok"


def test_pending_restore_kept_when_ssh_flaps(pstore, in_window):
    """刚上线连接又断：start 未确认——挂号保留，下次上线跳变再试。"""
    _set_policy(pstore, action="log", enabled=0)
    metrics = _mem_metrics()
    metrics["reachable"] = False
    mon = _guard_mon(metrics=metrics)

    class _FlapSsh(FakeSsh):
        async def exec_command(self, cmd, timeout=None):
            self.commands.append(cmd)
            return None   # 一切命令都不确认
    mon.ssh = _FlapSsh()
    pstore.set_pending_restore("tvai", "llama-tvai", "x")
    ps = PowerScheduler(FakeRegistry({"tvai": mon}), pstore, None)
    asyncio.run(ps.tick_once())
    mon.ssh_poller.metrics["reachable"] = True
    asyncio.run(ps.tick_once())
    assert any("systemctl start" in c for c in mon.ssh.commands)
    assert pstore.get_pending_restore("tvai") is not None   # 未确认不清号
    asyncio.run(ps.tick_once())   # 仍在线：不重复恢复
    assert sum("systemctl start" in c for c in mon.ssh.commands) == 1


# ---------------------------------------------------------------------------
# power.timezone 接线（prod 事故 2026-11-28：判窗时区必须可显式配置）
# ---------------------------------------------------------------------------

def test_scheduler_timezone_wiring(pstore):
    ps = PowerScheduler(FakeRegistry({}), pstore, None, timezone="Asia/Shanghai")
    assert ps.tz is not None and str(ps.tz) == "Asia/Shanghai"
    ps2 = PowerScheduler(FakeRegistry({}), pstore, None)          # 未配置=旧行为
    assert ps2.tz is None
    ps3 = PowerScheduler(FakeRegistry({}), pstore, None, timezone="Bad/Zone")
    assert ps3.tz is None                                         # 坏名回退不炸


def test_idle_start_detail_uses_whole_machine_line(pstore, in_window):
    """idle_start 主指标=整机估算 vs 判定线（与页面「估算功耗」同口径）。"""
    _set_policy(pstore, action="log", idle_minutes=600)
    pstore.upsert_host_config("ai", gpu_idle_w=20, cpu_idle_w=45, mobo_idle_w=40)
    m = _idle_metrics()
    m["gpus"] = [{"power_w": 17.8, "util_pct": 0.0}, {"power_w": 7.2, "util_pct": 0.0}]
    mon = FakeMon("ai", "AI主机", m)
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)
    asyncio.run(ps.tick_once())
    ps.detectors["ai"].idle_since = time.time() - 310
    asyncio.run(ps.tick_once())
    rows = [a for a in pstore.list_actions() if a["action"] == "idle_start"]
    # est = 40 + 45 + 17.8 + 7.2 = 110.0；判定线 = (20×2卡 + 45 + 40)×1.25 = 156.2
    assert rows and "整机估算 110.0 W < 判定线 156.2 W" in rows[0]["detail"]
    assert "GPU 合计 25.0 W" in rows[0]["detail"]


def test_break_idle_detail_names_the_blocking_condition(pstore, in_window):
    """负载恢复点名具体条件（判定线口径：GPU 真忙抬高 est 顶线，审计写明数字）。"""
    _set_policy(pstore, action="log", idle_minutes=600)
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)
    asyncio.run(ps.tick_once())
    ps.detectors["ai"].idle_since = time.time() - 310
    asyncio.run(ps.tick_once())                       # idle_start 已写，段够长
    mon.ssh_poller.metrics = _busy_metrics()          # GPU 200W → est=40+45+200=285 顶线
    asyncio.run(ps.tick_once())
    brk = [a for a in pstore.list_actions() if a["action"] == "idle_break"]
    assert brk and "整机估算 285 W 达到/超过判定线 131.2 W" in brk[-1]["detail"]


def test_break_idle_detail_names_missing_three_values(pstore, in_window):
    """三值被清空后空闲被打断：审计直说「三值未填齐」，不含糊（升级当天就是这个形态）。"""
    _set_policy(pstore, action="log", idle_minutes=600)
    _arm(pstore, "ai")
    mon = FakeMon("ai", "AI主机", _idle_metrics())
    ps = PowerScheduler(FakeRegistry({"ai": mon}), pstore, None, settle_idle_ticks=1)
    asyncio.run(ps.tick_once())
    ps.detectors["ai"].idle_since = time.time() - 310
    asyncio.run(ps.tick_once())                       # idle_start 已写
    pstore.upsert_host_config("ai", gpu_idle_w=None, cpu_idle_w=None, mobo_idle_w=None)
    asyncio.run(ps.tick_once())
    brk = [a for a in pstore.list_actions() if a["action"] == "idle_break"]
    assert brk and "待机三值未填齐" in brk[-1]["detail"]


# ----------------------------------------------------------------------
# 凌晨观测 vs 三值判定线（纯函数：观测与判定同一把尺）
# ----------------------------------------------------------------------
def test_observe_idle_power_warns_never_sleep():
    """三值填得比凌晨真实估算低 → 永远不会触发休眠，warn 明说。"""
    from backend.power.api import observe_idle_power
    from backend.power.estimator import idle_line_w, idle_threshold_w, normalize_cfg
    cfg = normalize_cfg({"gpu_idle_w": 25, "cpu_idle_w": 45, "mobo_idle_w": 40})
    # 待机线 = 25×2 + 45 + 40 = 135；凌晨 GPU 实测中位 110 → est_idle=195 ≥ 判定线
    samples = [110.0] * 30 + [900.0] * 5
    r = observe_idle_power(cfg, samples, gpu_count=2)
    assert r["gpu_med"] == 110.0 and r["samples"] == 35
    assert r["line_w"] == idle_line_w(cfg, 2)
    assert r["threshold_w"] == idle_threshold_w(cfg, 2)
    assert r["est_idle_w"] == 195.0
    assert "永远不会触发休眠" in (r["warn"] or "")


def test_observe_idle_power_few_samples_no_median():
    """样本不足（<20）不出中位，也不 warn（观测缺失 ≠ 配置错误）。"""
    from backend.power.api import observe_idle_power
    from backend.power.estimator import normalize_cfg
    cfg = normalize_cfg({"gpu_idle_w": 25, "cpu_idle_w": 45, "mobo_idle_w": 40})
    r = observe_idle_power(cfg, [100.0] * 5, gpu_count=2)
    assert r["gpu_med"] is None and r["est_idle_w"] is None
    assert r["samples"] == 5
    assert r["warn"] is None


def test_observe_idle_power_warns_line_too_high():
    """判定线远高于凌晨真实估算 → 轻度负载也会误判空闲，warn 明说。"""
    from backend.power.api import observe_idle_power
    from backend.power.estimator import normalize_cfg
    cfg = normalize_cfg({"gpu_idle_w": 40, "cpu_idle_w": 45, "mobo_idle_w": 40})
    r = observe_idle_power(cfg, [40.0] * 40, gpu_count=2)   # line 165→th 206.2；est_idle 125×1.5=187.5 < 206.2
    assert r["est_idle_w"] == 125.0
    assert "误判空闲" in (r["warn"] or "")
