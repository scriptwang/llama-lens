"""功耗模块 REST API（/api/power/*）：TestClient + 注入 fake registry。"""
import json
import time
import types

import pytest
from fastapi.testclient import TestClient

from backend.ctl import config as ctl_config
from backend.main import create_app
from backend.power.policy import PowerScheduler
from backend.power.store import PowerStore
from backend.store import RingBuffer


class FakeSsh:
    def __init__(self, mac_probe="", wol_flag="g", br_probe=""):
        self.mac_probe = mac_probe
        self.br_probe = br_probe
        self.wol_flag = wol_flag
        self.probe_out = ""      # 空闲三值探测（GPU/SOCK/RAPL 一条命令）的回包
        self.commands = []
        self.notified_wake = 0   # notify_wake() 被调次数（断言退避被清零）

    async def exec_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "energy_uj" in cmd:   # 空闲三值探测（含 RAPL 差分）
            return self.probe_out or None
        if "Wake-on:" in cmd:  # WoL 开关探测（ethtool）
            return self.wol_flag
        if "address" in cmd:  # MAC 探测
            return self.mac_probe
        if "addr show" in cmd:  # 广播地址探测（从 inet CIDR 计算）
            return self.br_probe
        if "suspend" in cmd or "poweroff" in cmd:
            return None
        return "ok"

    def notify_wake(self):
        self.notified_wake += 1


class FakeMon:
    def __init__(self, mid, name, metrics, mac_probe=""):
        self.cfg = types.SimpleNamespace(id=mid, name=name)
        self.ssh = FakeSsh(mac_probe)
        self.ssh_poller = types.SimpleNamespace(metrics=metrics)
        self.ring_host = RingBuffer(1800)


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
        "cpu": {"usage_pct": 0.0},
        "sessions": {"peers": []},
    }


class FakeHistory:
    def __init__(self):
        now = int(time.time())
        # raw 表 bw/temp 三列插入后 gpu 压尾=14（backend/power/api.py gpu_idx 同源，两处必须同步）
        self._raw_rows = [(now - i * 120, 0.0, None, None, None, None, None,
                           None, None, None, None, None, None, None,
                           json.dumps({"0": {"util": 2.0, "power": 20.0}}))
                          for i in range(300)]
        self._1m_rows = [(now - i * 3600, 0.0, None, None, None, None, None,
                          json.dumps({"0": {"util_avg": 2.0, "power_avg": 20.0}}))
                         for i in range(200)]

    def query_host(self, mid, t0, t1, stride=1):
        # fake 不模拟 stride 过滤（只验证 API 取数与合成逻辑）
        return [r for r in self._raw_rows if t0 <= r[0] <= t1]

    def query_host_1m(self, mid, t0, t1, stride=1):
        return [r for r in self._1m_rows if t0 <= r[0] <= t1]

    def query_events_range(self, mid, t0, t1, limit=500):
        return []


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    app = create_app(str(tmp_path))
    client = TestClient(app)
    client.__enter__()
    try:
        now = time.time()
        mon = FakeMon("ai", "AI主机", _idle_metrics())
        for i in range(300):
            ts = now - i * 2
            mon.ring_host.push("cpu", ts, 0.0)
            mon.ring_host.push("gpu_power_0", ts, 20.0)
        reg = FakeRegistry({"ai": mon})
        pstore = PowerStore(str(tmp_path / "power.db"))
        app.state.registry = reg
        app.state.power_store = pstore
        app.state.history = FakeHistory()
        app.state.power = PowerScheduler(reg, pstore, app.state.history)
        # 测试绝不能往局域网真发 WOL 魔法包：此前 3 个 wake 测试每跑一次套件，
        # 就向 10.0.0.255 广播一次魔法包（LAN 上开了 WoL 的机器真会被唤醒）。
        # 改成 stub 并断言传参，唤醒语义照样覆盖。
        sent_wol = []

        def fake_send_wol(mac, targets):
            sent_wol.append((mac, list(targets)))
            return len(targets)

        monkeypatch.setattr("backend.power.api.send_wol", fake_send_wol)
        client._test_power = (mon, pstore)
        client._test_wol_sent = sent_wol
        yield client
    finally:
        client.__exit__(None, None, None)


def test_overview(client):
    import asyncio
    # 默认策略 enabled=0 会跳过 tick；先开启再 tick，检测器才评估出实时态
    client.app.state.power_store.set_policy({"enabled": 1})
    client.app.state.power_store.upsert_host_config(
        "ai", gpu_idle_w=20, cpu_idle_w=45, mobo_idle_w=40)
    # 窗口外不累计空闲，但实时态照常更新
    asyncio.run(client.app.state.power.tick_once())
    r = client.get("/api/power/overview")
    assert r.status_code == 200
    body = r.json()
    assert body["policy"]["action"] == "log"
    assert body["total_est_w"] == 105.0  # 主板 40 + CPU空闲 45 + GPU 实测 20（三值口径）
    h = body["hosts"][0]
    assert h["mid"] == "ai"
    assert h["name"] == "AI主机"
    assert h["state"] == "idle"
    assert h["est_w"] == 105.0
    assert h["details"]["gpu_ok"] is True
    assert h["mac_valid"] is False
    assert "scheduler" in body and body["scheduler"]["running"] is False
    assert "now_local" in body


def test_policy_get_put(client):
    r = client.get("/api/power/policy")
    assert r.status_code == 200
    assert r.json()["idle_minutes"] == 180
    r = client.put("/api/power/policy", json={
        "enabled": 1, "window_start": "01:00", "window_end": "08:00",
        "idle_minutes": 90, "action": "suspend", "check_sessions": 1,
        "report_at": "09:10"})
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] == 1 and body["idle_minutes"] == 90
    assert body["action"] == "suspend" and body["report_at"] == "09:10"
    # 持久化
    mon, pstore = client._test_power
    assert pstore.get_policy()["action"] == "suspend"


def test_policy_put_invalid(client):
    assert client.put("/api/power/policy", json={"action": "reboot"}).status_code == 400
    assert client.put("/api/power/policy", json={"window_start": "9:5"}).status_code == 400
    assert client.put("/api/power/policy", json={"idle_minutes": 0}).status_code == 400


def test_host_config_get_put(client):
    r = client.get("/api/power/hosts/ai/config")
    assert r.status_code == 200
    body = r.json()
    # 默认三值全 None：没有兜底瓦数，不填就不判空闲
    assert body["gpu_idle_w"] is None and body["cpu_idle_w"] is None
    assert body["mobo_idle_w"] is None and body["cpu_count"] is None
    r = client.put("/api/power/hosts/ai/config",
                   json={"mac": "52:54:00:aa:bb:cc", "gpu_idle_w": 42, "cpu_idle_w": 55,
                         "mobo_idle_w": 30, "cpu_count": 2, "actions_allowed": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["mac"] == "52:54:00:aa:bb:cc" and body["gpu_idle_w"] == 42.0
    assert body["cpu_idle_w"] == 55.0 and body["mobo_idle_w"] == 30.0
    assert body["cpu_count"] == 2 and body["actions_allowed"] == 1
    # 空串 = 清除：判定线随之不成立（不是回落到某个默认值）
    r = client.put("/api/power/hosts/ai/config", json={"mobo_idle_w": ""})
    assert r.status_code == 200 and r.json()["mobo_idle_w"] is None
    mon, pstore = client._test_power
    assert pstore.get_host_config("ai")["mac"] == "52:54:00:aa:bb:cc"


def test_host_config_invalid(client):
    assert client.put("/api/power/hosts/ai/config",
                      json={"mac": "52:54:00:aa:bb"}).status_code == 400
    # 单项空闲 >2000W = 打错数字（静默入库=判定线永远满足=随时被挂起）
    assert client.put("/api/power/hosts/ai/config",
                      json={"gpu_idle_w": 9999}).status_code == 400
    assert client.put("/api/power/hosts/ai/config",
                      json={"mobo_idle_w": -1}).status_code == 400
    assert client.put("/api/power/hosts/ai/config",
                      json={"cpu_idle_w": "abc"}).status_code == 400
    # 路数越界（主板双路以上已是稀有形态，8 封顶防呆）
    assert client.put("/api/power/hosts/ai/config",
                      json={"cpu_count": 0}).status_code == 400
    assert client.put("/api/power/hosts/ai/config",
                      json={"cpu_count": 9}).status_code == 400
    # 旧字段已退役：不在白名单，等价于空请求
    assert client.put("/api/power/hosts/ai/config",
                      json={"base_w": 42, "cpu_max_w": 100}).status_code == 400
    assert client.put("/api/power/hosts/ai/config", json={}).status_code == 400
    assert client.get("/api/power/hosts/nope/config").status_code == 404


def test_history_memory_window(client):
    client.app.state.power_store.upsert_host_config(
        "ai", gpu_idle_w=20, cpu_idle_w=45, mobo_idle_w=40)
    r = client.get("/api/power/hosts/ai/history", params={"window": 3600})
    assert r.status_code == 200
    body = r.json()
    assert body["tier"] == "memory"
    s = body["series"]
    assert "power_est" in s and "gpu_power" in s and "cpu" in s
    assert s["power_est"]["values"][0] == 105.0
    assert s["gpu_power"]["values"][0] == 20.0
    assert s["cpu"]["values"][0] == 0.0


def test_history_raw_window(client):
    client.app.state.power_store.upsert_host_config(
        "ai", gpu_idle_w=20, cpu_idle_w=45, mobo_idle_w=40)
    r = client.get("/api/power/hosts/ai/history", params={"window": 86400})
    assert r.status_code == 200
    body = r.json()
    assert body["tier"] == "raw"
    assert body["series"]["power_est"]["values"][0] == 105.0


def test_history_1m_window(client):
    client.app.state.power_store.upsert_host_config(
        "ai", gpu_idle_w=20, cpu_idle_w=45, mobo_idle_w=40)
    r = client.get("/api/power/hosts/ai/history", params={"window": 2592000})
    assert r.status_code == 200
    body = r.json()
    assert body["tier"] == "1m"
    assert body["series"]["power_est"]["values"][0] == 105.0


def test_history_custom_range(client):
    now = int(time.time())
    r = client.get("/api/power/hosts/ai/history",
                   params={"start": now - 3600, "end": now})
    assert r.status_code == 200
    assert r.json()["tier"] == "raw"
    # 范围太短
    assert client.get("/api/power/hosts/ai/history",
                      params={"start": now - 30, "end": now}).status_code == 400
    # 未知主机
    assert client.get("/api/power/hosts/nope/history",
                      params={"window": 3600}).status_code == 404


def test_broadcast_refresh_fills_and_persists(client):
    mon, pstore = client._test_power
    mon.ssh.br_probe = "10.0.0.255"
    r = client.post("/api/power/hosts/ai/broadcast-refresh")
    assert r.status_code == 200
    assert r.json()["new"] == "10.0.0.255"
    assert pstore.get_host_config("ai")["broadcast"] == "10.0.0.255"


def test_broadcast_refresh_offline_502(client):
    mon, pstore = client._test_power
    mon.ssh.br_probe = ""  # 探测失败（SSH 不可达/无默认路由子网）
    r = client.post("/api/power/hosts/ai/broadcast-refresh")
    assert r.status_code == 502
    assert any(a["action"] == "broadcast_refresh_error" for a in pstore.list_actions())


def test_wake_with_stored_mac(client):
    client.put("/api/power/hosts/ai/config", json={"mac": "52:54:00:aa:bb:cc"})
    r = client.post("/api/power/hosts/ai/wake")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["mac"] == "52:54:00:aa:bb:cc"
    mon, pstore = client._test_power
    assert pstore.list_actions()[0]["action"] == "wake"
    # wake 现在无条件先探一次网卡（戳穿「合法但陈旧」MAC）：fake 探测为空 → 仍用存储值
    assert len(mon.ssh.commands) == 1 and "address" in mon.ssh.commands[0]
    # 只发 stub 记录的包，且广播目标来自主机配置
    assert client._test_wol_sent == [("52:54:00:aa:bb:cc", ["10.0.0.255"])]
    # 发完 WOL 必须清零 SSH 退避，机器一爬坡就重连（消除「醒着却显示离线」假死窗口）
    assert mon.ssh.notified_wake == 1


def test_wake_corrects_stale_but_valid_mac(client):
    """换网卡（2026-11-14 tvai 实锤）：存的 MAC 格式合法但已不是现网卡——
    旧逻辑照发旧 MAC 且审计记「已发送」；现在醒着实测，不符即纠正。"""
    mon, pstore = client._test_power
    client.put("/api/power/hosts/ai/config", json={"mac": "30:c5:99:80:bb:68"})
    mon.ssh.mac_probe = "a0:36:bc:24:68:df"
    r = client.post("/api/power/hosts/ai/wake")
    assert r.status_code == 200
    assert r.json()["mac"] == "a0:36:bc:24:68:df"
    assert pstore.get_host_config("ai")["mac"] == "a0:36:bc:24:68:df"
    assert any(a["action"] == "mac_corrected" for a in pstore.list_actions())
    assert client._test_wol_sent == [("a0:36:bc:24:68:df", ["10.0.0.255"])]


def test_wake_auto_probes_mac(client):
    # 未配 MAC：经 SSH 探测目标网卡真实 MAC 并自动纠正
    mon, pstore = client._test_power
    mon.ssh.mac_probe = "aa:bb:cc:dd:ee:ff"
    r = client.post("/api/power/hosts/ai/wake")
    assert r.status_code == 200
    assert r.json()["mac"] == "aa:bb:cc:dd:ee:ff"
    assert pstore.get_host_config("ai")["mac"] == "aa:bb:cc:dd:ee:ff"
    # 动作列表倒序：wake 最后记录；mac_corrected 应存在
    assert any(a["action"] == "mac_corrected" for a in pstore.list_actions())
    assert client._test_wol_sent == [("aa:bb:cc:dd:ee:ff", ["10.0.0.255"])]


def test_wake_fails_without_mac_unreachable(client):
    mon, pstore = client._test_power
    mon.ssh.mac_probe = ""  # 探测失败（主机不可达）
    r = client.post("/api/power/hosts/ai/wake")
    assert r.status_code == 400
    assert "MAC" in r.json()["detail"]
    assert pstore.list_actions()[0]["action"] == "wake_error"
    assert client._test_wol_sent == []   # MAC 无效时不得发包
    assert mon.ssh.notified_wake == 0    # 没发 WOL 就不该清退避（退避清零只跟随真实发包）


# ----------------------------------------------------------------------
# MAC 刷新（手动，换网卡场景的主入口）
# ----------------------------------------------------------------------
def test_mac_refresh_updates_stale_valid_mac(client):
    mon, pstore = client._test_power
    client.put("/api/power/hosts/ai/config", json={"mac": "30:c5:99:80:bb:68"})
    mon.ssh.mac_probe = "a0:36:bc:24:68:df"
    mon.ssh.wol_flag = "g"
    r = client.post("/api/power/hosts/ai/mac-refresh")
    assert r.status_code == 200
    body = r.json()
    assert body["changed"] is True and body["new"] == "a0:36:bc:24:68:df"
    assert body["wol_flag"] == "g" and body["wol_disabled"] is False
    assert pstore.get_host_config("ai")["mac"] == "a0:36:bc:24:68:df"
    assert any(a["action"] == "mac_refresh" for a in pstore.list_actions())


def test_mac_refresh_flags_wol_disabled(client):
    """MAC 对但 ethtool Wake-on=d：醒不来不是 MAC 的锅，必须明示。"""
    mon, pstore = client._test_power
    mon.ssh.mac_probe = "aa:bb:cc:dd:ee:ff"
    mon.ssh.wol_flag = "d"
    r = client.post("/api/power/hosts/ai/mac-refresh")
    assert r.status_code == 200
    body = r.json()
    assert body["wol_flag"] == "d" and body["wol_disabled"] is True
    assert pstore.get_host_config("ai")["mac"] == "aa:bb:cc:dd:ee:ff"


def test_mac_refresh_same_mac_no_write(client):
    mon, pstore = client._test_power
    client.put("/api/power/hosts/ai/config", json={"mac": "AA:BB:CC:DD:EE:FF"})
    mon.ssh.mac_probe = "aa:bb:cc:dd:ee:ff"
    r = client.post("/api/power/hosts/ai/mac-refresh")
    body = r.json()
    assert body["changed"] is False and body["new"] == "aa:bb:cc:dd:ee:ff"
    assert not any(a["action"] == "mac_refresh" for a in pstore.list_actions())


def test_mac_refresh_unreachable_502(client):
    mon, pstore = client._test_power
    mon.ssh.mac_probe = ""
    r = client.post("/api/power/hosts/ai/mac-refresh")
    assert r.status_code == 502
    assert pstore.list_actions()[0]["action"] == "mac_refresh_error"


# ----------------------------------------------------------------------
# 手动挂起 / 关机（功耗页按钮）
# ----------------------------------------------------------------------
def test_manual_suspend_endpoint_no_legacy_gate(client):
    """2026-11-29 定稿：actions_allowed 闸门已删——默认配置的主机手动挂起也直接执行。"""
    r = client.post("/api/power/hosts/ai/action", json={"action": "suspend"})
    assert r.status_code == 200
    mon, pstore = client._test_power
    assert mon.ssh.commands == ["systemctl suspend"]
    assert pstore.list_actions()[0]["action"] == "action_suspend"


def test_manual_suspend_endpoint_executes_and_audits(client):
    client.put("/api/power/hosts/ai/config", json={"actions_allowed": 1})
    r = client.post("/api/power/hosts/ai/action", json={"action": "suspend"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "mid": "ai", "action": "suspend"}
    mon, pstore = client._test_power
    assert mon.ssh.commands == ["systemctl suspend"]
    acts = pstore.list_actions()
    assert acts[0]["action"] == "action_suspend"
    assert "手动" in acts[0]["detail"]


def test_manual_poweroff_endpoint(client):
    client.put("/api/power/hosts/ai/config", json={"actions_allowed": 1})
    r = client.post("/api/power/hosts/ai/action", json={"action": "poweroff"})
    assert r.status_code == 200
    mon, _ = client._test_power
    assert mon.ssh.commands == ["systemctl poweroff"]


def test_manual_action_endpoint_validates(client):
    client.put("/api/power/hosts/ai/config", json={"actions_allowed": 1})
    # 动作白名单：不能借这个接口跑别的命令
    assert client.post("/api/power/hosts/ai/action",
                       json={"action": "reboot"}).status_code == 400
    assert client.post("/api/power/hosts/ai/action",
                       json={"action": "systemctl poweroff; rm -rf /"}).status_code == 400
    assert client.post("/api/power/hosts/nope/action",
                       json={"action": "suspend"}).status_code == 404
    mon, _ = client._test_power
    assert mon.ssh.commands == []


def test_policy_all_day_and_empty_window(client):
    """全天窗口 00:00→24:00 存得下且 overview 判定恒在窗内；起止相同 = 400。"""
    r = client.put("/api/power/policy", json={
        "enabled": 1, "window_start": "00:00", "window_end": "24:00",
        "idle_minutes": 30, "action": "suspend"})
    assert r.status_code == 200
    assert r.json()["window_end"] == "24:00"
    ov = client.get("/api/power/overview").json()
    assert ov["in_window"] is True
    assert ov["policy"]["idle_minutes"] == 30
    r = client.put("/api/power/policy", json={
        "window_start": "00:00", "window_end": "00:00"})
    assert r.status_code == 400
    assert "永不检测" in r.json()["detail"]


def test_history_accepts_short_windows(client):
    """功耗页近端窗口 5/15/30 分钟必须是合法窗口（走内存层）。"""
    for w in (300, 900, 1800):
        r = client.get("/api/power/hosts/ai/history", params={"window": w})
        assert r.status_code == 200, w
        body = r.json()
        assert body["window"] == w and body["tier"] == "memory"
        assert body["series"]["power_est"]["ts"], w


def test_reports_flow(client):
    mon, pstore = client._test_power
    # 空列表
    assert client.get("/api/power/reports").json() == []
    assert client.get("/api/power/reports/2026-11-01").status_code == 404
    pstore.save_report("2026-11-04", "# 报告内容")
    r = client.get("/api/power/reports")
    assert r.json()[0]["date"] == "2026-11-04"
    r = client.get("/api/power/reports/2026-11-04")
    assert r.json()["content"] == "# 报告内容"
    # 重新生成（fake history 有 1m 数据）。报告日期必须相对 now 取「今天」：
    # FakeHistory 的小时行以 now 为锚往回 200 行，而报告窗口是日历日 (D-1 21:00, D 09:30)。
    # 写死日历日期是定时炸弹——2026-11-11 起 fake 数据再也盖不住写死的 2026-11-03 窗口，
    # total_wh 恒 0，测试每天起床准时变红（2026-11-12 全量套件实锤）。
    today = time.strftime("%Y-%m-%d")
    r = client.post("/api/power/reports/%s/regenerate" % today)
    assert r.status_code == 200
    assert r.json()["total_wh"] > 0
    assert client.get("/api/power/reports/%s" % today).status_code == 200
    # 非法日期：400 而不是 500，且不往 power_reports 里种幽灵行
    for bad in ("2026-13-45", "yesterday", "2026-11-03-11"):
        assert client.post("/api/power/reports/%s/regenerate" % bad).status_code == 400
    dates = [r["date"] for r in client.get("/api/power/reports").json()]
    assert all(d in ("2026-11-04", today) for d in dates), dates


def test_report_host_view_only_own_host(client):
    """?mid= 只回该主机结构化数据：hourly 13 桶、content=None、他机数据不外泄。"""
    today = time.strftime("%Y-%m-%d")
    r = client.post("/api/power/reports/%s/regenerate" % today)
    assert r.status_code == 200
    r = client.get("/api/power/reports/%s?mid=ai" % today)
    assert r.status_code == 200
    body = r.json()
    h = body["host"]
    assert h["mid"] == "ai" and h["name"] == "AI主机"
    assert len(h["hourly"]) == 13 and h["energy_wh"] > 0
    assert isinstance(h["events"], list)
    assert body["window"] and body["window"][1] > body["window"][0]
    assert body["content"] is None
    # 报告里没这台主机 → 404，不是空对象
    assert client.get("/api/power/reports/%s?mid=nope" % today).status_code == 404


def test_report_legacy_row_backfilled(client):
    """旧行（summary NULL）：读时按现配置重算并回填；再读走缓存的 summary。"""
    mon, pstore = client._test_power
    pstore.save_report("2026-11-03", "# 只有 markdown 的老行")
    r = client.get("/api/power/reports/2026-11-03?mid=ai")
    assert r.status_code == 200
    assert r.json()["host"]["mid"] == "ai"
    row = pstore.get_report("2026-11-03")
    assert row["summary"], "summary 应已回填"
    assert json.loads(row["summary"])["hosts"][0]["mid"] == "ai"
    # 重算回填后 content 也在（供回落视图），date 没长幽灵行
    assert row["content"].startswith("# 夜间功耗报告")

def test_actions_endpoint(client):
    mon, pstore = client._test_power
    pstore.record_action("ai", "idle_start", "测试")
    r = client.get("/api/power/actions")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 1
    assert body["rows"][0]["action"] == "idle_start"


def test_actions_endpoint_paginates_per_host(client):
    """分页必须按主机过滤 + 翻页拿得到更早的记录（老写法拉 100 条全局再过滤，
    别的主机刷屏就把这台的历史挤出窗口）。"""
    mon, pstore = client._test_power
    for i in range(6):
        pstore.record_action("tvai", "idle_start", "tvai-%d" % i)
        pstore.record_action("ai", "idle_start", "ai-%d" % i)
    for _ in range(40):
        pstore.record_action("other", "idle_start", "noise")

    r = client.get("/api/power/actions?mid=tvai&limit=3")
    assert r.status_code == 200
    page1 = r.json()
    assert page1["total"] == 6, page1
    assert [x["detail"] for x in page1["rows"]] == ["tvai-5", "tvai-4", "tvai-3"]
    assert all(x["mid"] == "tvai" for x in page1["rows"])

    page2 = client.get("/api/power/actions?mid=tvai&limit=3&offset=3").json()
    assert [x["detail"] for x in page2["rows"]] == ["tvai-2", "tvai-1", "tvai-0"]

    page3 = client.get("/api/power/actions?mid=tvai&limit=3&offset=6").json()
    assert page3["rows"] == [] and page3["total"] == 6

    assert client.get("/api/power/actions?limit=0").status_code == 422
    assert client.get("/api/power/actions?offset=-1").status_code == 422


# ----------------------------------------------------------------------
# 每主机策略（/api/power/hosts/{mid}/policy）
# 2026-11-15 报障：「改了一台主机的，其他主机的全部都被改掉了」
# —— 策略原是全局单行，前端按主机页保存，改谁都是改那唯一一行。
# ----------------------------------------------------------------------
def _add_host(client, mid):
    """往测试 registry 里补一台主机（fixture 默认只有 ai）。"""
    mon = FakeMon(mid, mid, _idle_metrics())
    client.app.state.registry.monitors[mid] = mon
    return mon


def test_host_policy_get_falls_back_to_global(client):
    """没保存过的主机读到的必须是全局行的值（含 report_at），行为与旧版一致。"""
    mon, pstore = client._test_power
    pstore.set_policy({"enabled": 1, "window_start": "01:00", "window_end": "02:00",
                       "idle_minutes": 45, "action": "suspend", "check_sessions": 0,
                       "report_at": "09:40"})
    r = client.get("/api/power/hosts/ai/policy")
    assert r.status_code == 200
    b = r.json()
    assert b["window_start"] == "01:00" and b["idle_minutes"] == 45
    assert b["action"] == "suspend" and b["check_sessions"] == 0
    assert b["report_at"] == "09:40"


def test_host_policy_put_is_per_host(client):
    """核心验收：改一台，另一台不受影响。"""
    mon, pstore = client._test_power
    _add_host(client, "tvai")

    r1 = client.put("/api/power/hosts/ai/policy", json={
        "enabled": 1, "window_start": "00:00", "window_end": "24:00",
        "idle_minutes": 30, "action": "suspend", "check_sessions": 0})
    assert r1.status_code == 200
    assert r1.json()["idle_minutes"] == 30 and r1.json()["action"] == "suspend"

    # tvai 从没保存过 → 继续读全局默认，不被 ai 的改动带跑
    r2 = client.get("/api/power/hosts/tvai/policy").json()
    assert r2["idle_minutes"] == 180 and r2["action"] == "log"

    # tvai 保存自己的 → 两台彻底分家，回读互不串
    r3 = client.put("/api/power/hosts/tvai/policy", json={
        "enabled": 1, "idle_minutes": 90, "action": "poweroff"})
    assert r3.json()["idle_minutes"] == 90 and r3.json()["action"] == "poweroff"
    again = client.get("/api/power/hosts/ai/policy").json()
    assert again["idle_minutes"] == 30 and again["action"] == "suspend"

    # 主机策略行不存 report_at（面板级设置）
    row = pstore._conn.execute(
        "SELECT * FROM power_host_policy WHERE mid='tvai'").fetchone()
    assert row is not None and "report_at" not in row.keys()


def test_host_policy_partial_put_merges(client):
    """PUT 缺字段 → 与当前（回退全局的）视图合并，不丢字段。"""
    mon, pstore = client._test_power
    pstore.set_policy({"enabled": 1, "window_start": "01:00", "window_end": "02:00",
                       "idle_minutes": 45, "action": "suspend", "check_sessions": 0,
                       "report_at": "09:40"})
    r = client.put("/api/power/hosts/ai/policy", json={"idle_minutes": 30})
    assert r.status_code == 200
    b = r.json()
    assert b["idle_minutes"] == 30 and b["action"] == "suspend"   # 其余字段保留


def test_host_policy_report_at_is_panel_level(client):
    """report_at 只决定夜间报告几点生成（全面板一张报告）：改了写全局行，
    其他主机立即可见，且从不落进主机策略行。"""
    mon, pstore = client._test_power
    _add_host(client, "tvai")
    r = client.put("/api/power/hosts/ai/policy",
                   json={"enabled": 1, "idle_minutes": 30, "report_at": "10:00"})
    assert r.json()["report_at"] == "10:00"
    assert pstore.get_policy()["report_at"] == "10:00"
    row = pstore._conn.execute(
        "SELECT * FROM power_host_policy WHERE mid='ai'").fetchone()
    assert row is not None and "report_at" not in row.keys()
    assert client.get("/api/power/hosts/tvai/policy").json()["report_at"] == "10:00"


def test_host_policy_invalid_rejected(client):
    mon, pstore = client._test_power
    r = client.put("/api/power/hosts/ai/policy",
                   json={"window_start": "09:00", "window_end": "09:00"})
    assert r.status_code == 400                      # 起止相同 = 永不检测
    r = client.put("/api/power/hosts/ai/policy", json={"action": "reboot"})
    assert r.status_code == 400                      # 动作不在白名单
    # 写失败不得改动已保存值
    assert client.get("/api/power/hosts/ai/policy").json()["action"] == "log"


def test_host_policy_unknown_host_404(client):
    assert client.get("/api/power/hosts/ghost/policy").status_code == 404
    assert client.put("/api/power/hosts/ghost/policy", json={}).status_code == 404


# ---------------- 空闲三值探测（POST /hosts/{mid}/idle-probe，2026-11-30）----------------

def _probe_out(gpu="3, 18.5\n1, 7.2", sock="2", rapl="100000000 140000000"):
    # RAPL 差分 40J/5s = 8W（÷2 路 = 4 W/路）
    return "@@GPU\n%s\n@@SOCK\n%s\n@@RAPL\n%s" % (gpu, sock, rapl)


def test_idle_probe_fills_gpu_and_cpu(client):
    mon, pstore = client._test_power
    mon.ssh.probe_out = _probe_out()
    r = client.post("/api/power/hosts/ai/idle-probe")
    assert r.status_code == 200
    body = r.json()
    assert body["gpu"]["value"] == 18.5          # 空闲读数中位（单卡值）
    assert body["cpu"]["value"] == 4.0           # 8W ÷ 2 路
    assert body["mobo"]["value"] is None         # 主板永远测不到
    assert "手动填写" in body["mobo"]["reason"]
    # 路数是机器事实：直接落库（瓦数不动，入不入库由用户保存决定）
    assert body["cpu_count"] == 2
    assert pstore.get_host_config("ai")["cpu_count"] == 2
    assert any(a["action"] == "idle_probe" for a in pstore.list_actions())


def test_idle_probe_rejects_loaded_gpu(client):
    mon, pstore = client._test_power
    mon.ssh.probe_out = _probe_out(gpu="80, 240.0\n1, 7.2")
    r = client.post("/api/power/hosts/ai/idle-probe")
    body = r.json()
    assert body["gpu"]["value"] is None          # 有负载时拒采（不采脏）
    assert "有负载" in body["gpu"]["reason"]
    assert body["cpu"]["value"] == 4.0           # CPU 探测不受影响


def test_idle_probe_rapl_broken_reads_rejected(client):
    """ai 的 E5-ES 形态：RAPL 计数几乎不动（3.9J/5s=0.78W）→ 判坏，让人手填。"""
    mon, pstore = client._test_power
    mon.ssh.probe_out = _probe_out(rapl="100000000 103900000")
    r = client.post("/api/power/hosts/ai/idle-probe")
    body = r.json()
    assert body["cpu"]["value"] is None
    assert "读数异常" in body["cpu"]["reason"]


def test_idle_probe_no_rapl_says_so(client):
    mon, pstore = client._test_power
    mon.ssh.probe_out = _probe_out(rapl="NO_RAPL")
    r = client.post("/api/power/hosts/ai/idle-probe")
    body = r.json()
    assert body["cpu"]["value"] is None
    assert "无 RAPL" in body["cpu"]["reason"]


def test_idle_probe_offline_502(client):
    mon, pstore = client._test_power
    mon.ssh.probe_out = ""    # FakeSsh：空 = SSH 不可达
    r = client.post("/api/power/hosts/ai/idle-probe")
    assert r.status_code == 502
