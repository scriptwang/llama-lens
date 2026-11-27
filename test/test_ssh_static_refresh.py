"""静态段（dmidecode 等）必须在 SSH 断线重连后重采。

背景（2026-11-17 tvai 实锤）：SshPoller 原先「静态信息只采一次」——主机重启后
SshConnection 原地重连，_static_done 仍为 True，静态段永不重采：重启后内存实际
2533→2400 MT/s，面板一直显示 2533。修复后「静态段每连接代一次」。
"""
import asyncio
import types

from backend.pollers.ssh_host import SshPoller, STATIC_CMD


def _static_out(speed: str, boot: str = "boot-1") -> str:
    return (
        f"==HOSTNAME==\ntvai\n==BOOTID==\n{boot}\n==MEMDMID==\n"
        "S1|Size: 32 GB\nS1|Type: DDR4\n"
        f"S1|Speed: {speed} MT/s\nS1|Configured Memory Speed: {speed} MT/s\n"
        "S1|Part Number: HMAA4GU6AFR8N\nS1|Serial Number: 60DCE9BE\n"
        "S1|Locator: Controller0-ChannelA-DIMM1\n"
    )


class FakeSSH:
    """按脚本弹出结果；顺带记录每次命令属于静态/带宽探测/批量。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def exec_command(self, cmd: str, timeout=None) -> str:
        if "MEMDMID" in cmd:
            kind = "STATIC"
        elif cmd == SshPoller.BW_PROBE_CMD:
            kind = "PROBE"    # _detect_bw：每连接代一次，紧跟静态采集成功之后
        else:
            kind = "BATCH"    # 注意：BATCH 模板注释里也含 uncore_imc 字样，不能按子串分类
        self.calls.append(kind)
        expected_kind, out = self.script.pop(0)
        assert kind == expected_kind, "命令类型与脚本不符: %s vs %s" % (kind, expected_kind)
        return out


def _make_poller(fake):
    cfg = types.SimpleNamespace(
        id="tvai", disk_mounts=["/"],
        engine=types.SimpleNamespace(port=8080),
        process_name="llama-server", process_cmdline="", systemd_unit="",
    )
    p = SshPoller(cfg, fake, diff=None, ring=None, events=None)
    p._parse_cycle = lambda sec, ts: None  # 隔离：本测试只看静态段重采时序
    return p


def _populated_speeds(p) -> list:
    return sorted({d.get("configured_speed") for d in p._mem_dmi["dimms"] if not d.get("empty")})


def test_static_refixed_on_reconnect():
    fake = FakeSSH([
        ("STATIC", _static_out("2533")),   # 启动：首采
        ("PROBE", ""),                     # _detect_bw：无 IMC → 空段
        ("BATCH", "==HOSTNAME==\ntvai\n"),
        ("BATCH", None),                   # 主机重启：断线
        ("BATCH", "==HOSTNAME==\ntvai\n"), # 重连成功 → 周期内应触发静态重采
        ("STATIC", _static_out("2400")),   # 重采后的新值
        ("PROBE", ""),
        ("BATCH", "==HOSTNAME==\ntvai\n"), # 后续周期：不得再触发静态重采
    ])
    p = _make_poller(fake)
    asyncio.run(_drive(p))
    assert fake.calls == ["STATIC", "PROBE", "BATCH", "BATCH",
                          "BATCH", "STATIC", "PROBE", "BATCH"], fake.calls
    assert _populated_speeds(p) == ["2400 MT/s"]  # 2533 旧值已被 2400 替换
    assert p.metrics["reachable"] is True
    assert p._static_done and p._static_fresh


async def _drive(p):
    await p._collect_static()   # start() 启动路径
    await p._cycle()
    await p._cycle()            # → None（断线）
    assert p.metrics["reachable"] is False
    await p._cycle()            # → 重连，应重采静态
    assert _populated_speeds(p) == ["2400 MT/s"]
    await p._cycle()            # → 不再重采


def test_static_not_doubled_at_startup():
    """启动路径静态采集一次后，首个成功周期不得二次采集。"""
    fake = FakeSSH([
        ("STATIC", _static_out("2400")),
        ("PROBE", ""),
        ("BATCH", "==HOSTNAME==\ntvai\n"),
        ("BATCH", "==HOSTNAME==\ntvai\n"),
    ])
    p = _make_poller(fake)
    asyncio.run(_drive_startup(p))
    assert fake.calls == ["STATIC", "PROBE", "BATCH", "BATCH"]


async def _drive_startup(p):
    await p._collect_static()
    await p._cycle()
    await p._cycle()


def test_static_collected_when_host_down_at_startup():
    """启动时主机离线：static 每轮循环重试（start 路径）；上线后静态必须到位。"""
    fake = FakeSSH([
        ("STATIC", None),    # 轮1：离线（static 失败不发 PROBE）
        ("BATCH", None),
        ("STATIC", None),    # 轮2：仍离线
        ("BATCH", None),
        ("STATIC", None),    # 轮3：仍离线
        ("BATCH", None),
        ("STATIC", _static_out("2400")),  # 轮4：上线，静态首采成功
        ("PROBE", ""),
        ("BATCH", "==HOSTNAME==\ntvai\n"),
    ])
    p = _make_poller(fake)
    asyncio.run(_drive_down(p))
    assert fake.calls == ["STATIC", "BATCH", "STATIC", "BATCH", "STATIC", "BATCH",
                          "STATIC", "PROBE", "BATCH"], fake.calls
    assert _populated_speeds(p) == ["2400 MT/s"]
    assert p.metrics["reachable"] is True


async def _drive_down(p):
    # 模拟 start() 循环：static 未完成就重试
    for _ in range(3):
        if not p._static_done:
            await p._collect_static()
        await p._cycle()
    assert p.metrics["reachable"] is False
    if not p._static_done:
        await p._collect_static()
    await p._cycle()


def test_boot_id_change_invalidates_services_cache(monkeypatch):
    """重启事件（boot_id 变）→ 清该主机 services_cache 行；首采只记不清。
    链路：重启断线 → _cycle 触发静态重采 → boot_id 变 → DELETE（2026-11-18 用户实报
    「机器重启了服务页还显旧数据」；TTL 45s 只是定时兜底，事件触发才是秒级）。"""
    from backend.ctl import database as ctl_db
    sqls = []
    monkeypatch.setattr(ctl_db, "query_one",
                        lambda sql, params=(): {"id": 7} if "FROM hosts" in sql else None)
    monkeypatch.setattr(ctl_db, "execute",
                        lambda sql, params=(): sqls.append((sql, params)))
    fake = FakeSSH([
        ("STATIC", _static_out("2533", "boot-A")),
        ("PROBE", ""),
        ("BATCH", "==HOSTNAME==\ntvai\n"),
        ("BATCH", None),                      # 重启：断线
        ("BATCH", "==HOSTNAME==\ntvai\n"),  # 重连 → 静态重采
        ("STATIC", _static_out("2533", "boot-B")),
        ("PROBE", ""),
        ("BATCH", "==HOSTNAME==\ntvai\n"),
    ])
    p = _make_poller(fake)
    asyncio.run(_drive_boot(p))
    assert p.metrics["sys"]["boot_id"] == "boot-B"
    dels = [(q, pr) for q, pr in sqls if "DELETE FROM services_cache" in q]
    assert dels and dels[0][1] == (7,), sqls   # mid 已换算成 ctl 整数 id


async def _drive_boot(p):
    await p._collect_static()   # 首采：只记录 boot_id，不触发失效
    await p._cycle()
    await p._cycle()            # 断线
    await p._cycle()            # 重连：重采静态 → boot_id 变 → 清缓存
