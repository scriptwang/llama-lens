"""功耗控制面 store 语义：时间窗口解析（含全天 24:00）、策略校验、主机配置 upsert 白名单。

窗口边界是"什么时候会挂起"的直接决定因素，故单独覆盖：
2026-11-08 需求要求"策略也支持全天"，此前 HH:MM 最大 23:59（漏掉 23:59），
而 00:00→00:00 在 [start,end) 语义下是空窗口（永不检测），静默失效。
兼容 Python 3.9。
"""
import time
from datetime import datetime

import pytest

from backend.power.store import (END_OF_DAY, in_window, parse_hhmm, parse_hm_end,
                                 PowerStore)


def _ts(hh, mm):
    """当天 hh:mm:00 的时间戳（用本地日历，与 in_window 的判定口径一致）。"""
    d = datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
    return time.mktime(d.timetuple())


# ---------------- 时间解析 ----------------

def test_parse_hhmm_basic():
    assert parse_hhmm("00:00") == 0
    assert parse_hhmm("09:30") == 570
    assert parse_hhmm("23:59") == 1439
    with pytest.raises(ValueError):
        parse_hhmm("24:00")     # 起点不接受 24:00
    with pytest.raises(ValueError):
        parse_hhmm("9:30")


def test_parse_hm_end_accepts_end_of_day():
    assert parse_hm_end(END_OF_DAY) == 1440
    assert parse_hm_end("23:59") == 1439
    with pytest.raises(ValueError):
        parse_hm_end("25:00")


# ---------------- 窗口判定 ----------------

def test_in_window_same_day_half_open():
    assert in_window("00:00", "09:00", _ts(3, 0)) is True
    assert in_window("00:00", "09:00", _ts(8, 59)) is True
    assert in_window("00:00", "09:00", _ts(9, 0)) is False   # [start, end)
    assert in_window("00:00", "09:00", _ts(23, 0)) is False


def test_in_window_cross_midnight():
    assert in_window("22:00", "06:00", _ts(23, 30)) is True
    assert in_window("22:00", "06:00", _ts(2, 0)) is True
    assert in_window("22:00", "06:00", _ts(12, 0)) is False


def test_in_window_all_day():
    """全天 = 00:00 → 24:00，任何时刻都在窗口内（含 23:59）。"""
    for hh in (0, 3, 12, 23):
        assert in_window("00:00", END_OF_DAY, _ts(hh, 0)) is True
    assert in_window("00:00", END_OF_DAY, _ts(23, 59)) is True


def test_in_window_end_of_day_tail():
    """22:00 → 24:00：夜里在窗内，白天不在。"""
    assert in_window("22:00", END_OF_DAY, _ts(23, 59)) is True
    assert in_window("22:00", END_OF_DAY, _ts(10, 0)) is False


# ---------------- 策略校验 ----------------

@pytest.fixture
def pstore(tmp_path):
    return PowerStore(str(tmp_path / "power.db"))


def test_set_policy_accepts_all_day(pstore):
    p = pstore.set_policy({"enabled": 1, "window_start": "00:00",
                           "window_end": END_OF_DAY, "idle_minutes": 30,
                           "action": "suspend", "check_sessions": 1,
                           "report_at": "09:05"})
    assert p["window_end"] == END_OF_DAY
    assert p["idle_minutes"] == 30


def test_set_policy_rejects_empty_window(pstore):
    """起止相同 = 永不检测：必须报错，不能静默存下。"""
    with pytest.raises(ValueError) as e:
        pstore.set_policy({"window_start": "00:00", "window_end": "00:00"})
    assert "永不检测" in str(e.value)


def test_set_policy_rejects_bad_values(pstore):
    with pytest.raises(ValueError):
        pstore.set_policy({"window_end": "25:00"})
    with pytest.raises(ValueError):
        pstore.set_policy({"idle_minutes": 0})
    with pytest.raises(ValueError):
        pstore.set_policy({"action": "reboot"})


def test_default_policy_window_is_not_all_day(pstore):
    """默认策略必须是"看起来安全"的：仅夜间窗口 + action=log。"""
    p = pstore.get_policy()
    assert p["enabled"] == 0 and p["action"] == "log"
    assert in_window(p["window_start"], p["window_end"], _ts(15, 0)) is False


# ---------------- 主机配置 ----------------

def test_upsert_host_config_partial_and_whitelist(pstore):
    pstore.upsert_host_config("tvai", mac="30:c5:99:80:bb:68")
    c = pstore.get_host_config("tvai")
    assert c["mac"] == "30:c5:99:80:bb:68"
    assert c["broadcast"] == "10.0.0.255"      # 未提供的字段取列默认
    assert c["actions_allowed"] == 0           # 新增行不得默认开动作授权
    pstore.upsert_host_config("tvai", mac="aa:bb:cc:dd:ee:ff", evil="x")
    c2 = pstore.get_host_config("tvai")
    assert c2["mac"] == "aa:bb:cc:dd:ee:ff"
    assert not hasattr(c2, "evil") and "evil" not in c2   # 白名单外字段被忽略
    assert c2["base_w"] == c["base_w"]                    # 未提供的字段保持不变


# ---------------- 每主机策略 ----------------
# 2026-11-15：策略从「全局单行」改为「每主机一行 + 无行回退全局」。
# 用户报障原文：「改了一台主机的，其他主机的全部都被改掉了」——根因是
# power_policy 只有一行全局策略，前端却按主机页展示保存。

def test_host_policy_falls_back_to_global(pstore):
    g = pstore.get_policy()
    assert pstore.get_host_policy("ai") == g     # 无行 → 视图即全局行（含 report_at）


def test_host_policy_upsert_and_isolation(pstore):
    out = pstore.set_host_policy("tvai", {"enabled": 1, "window_start": "00:00",
                                          "window_end": END_OF_DAY, "idle_minutes": 30,
                                          "action": "suspend", "check_sessions": 0})
    assert out["idle_minutes"] == 30 and out["action"] == "suspend"
    # report_at 恒取全局行：全局变更后主机行视图的 report_at 跟着变
    pstore.set_policy({"enabled": 0, "window_start": "00:00", "window_end": "09:00",
                       "idle_minutes": 180, "action": "log", "check_sessions": 1,
                       "report_at": "10:00"})
    v = pstore.get_host_policy("tvai")
    assert v["idle_minutes"] == 30 and v["action"] == "suspend"   # 全局变更不带动主机行
    assert v["report_at"] == "10:00"                              # report_at 跟全局走
    # 其他主机依旧回退全局
    assert pstore.get_host_policy("ai")["idle_minutes"] == 180
    assert pstore.get_host_policy("ai")["action"] == "log"


def test_host_policy_rejects_bad_values(pstore):
    with pytest.raises(ValueError):
        pstore.set_host_policy("ai", {"window_start": "05:00", "window_end": "05:00"})
    with pytest.raises(ValueError):
        pstore.set_host_policy("ai", {"action": "reboot"})
    with pytest.raises(ValueError):
        pstore.set_host_policy("ai", {"idle_minutes": 0})
    # 校验失败的写入不得落库
    assert pstore.get_host_policy("ai")["action"] == "log"


def test_delete_host_config_removes_host_policy(pstore):
    pstore.set_host_policy("tvai", {"enabled": 1, "idle_minutes": 30, "action": "suspend"})
    pstore.upsert_host_config("tvai", mac="aa:bb:cc:dd:ee:ff")
    assert pstore.delete_host_config("tvai")
    assert pstore.get_host_config("tvai") is None
    # 删主机后策略行一并清掉 → 回退全局，防止同名 mid 重建继承上一台的策略
    assert pstore.get_host_policy("tvai")["idle_minutes"] == 180


def test_report_summary_roundtrip_and_legacy_column(tmp_path):
    """旧库 power_reports 无 summary 列 → PowerStore 打开时 ALTER 补列；summary 回环。"""
    import json as _json
    import sqlite3 as _sqlite3
    db = str(tmp_path / "legacy-power.db")
    conn = _sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE power_reports (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " date TEXT NOT NULL UNIQUE, generated_at INTEGER NOT NULL, content TEXT NOT NULL);")
    conn.execute("INSERT INTO power_reports (date, generated_at, content)"
                 " VALUES ('2026-11-01', 1730000000, 'old markdown')")
    conn.commit()
    conn.close()
    ps = PowerStore(db)
    row = ps.get_report("2026-11-01")
    assert "summary" in row and row["summary"] is None   # 旧行：列已补、值为空
    ps.save_report("2026-11-02", "md", {"total_wh": 12.3, "hosts": [{"mid": "ai"}]})
    got = ps.get_report("2026-11-02")
    assert _json.loads(got["summary"])["total_wh"] == 12.3
    # upsert 覆盖 summary（regenerate 语义）
    ps.save_report("2026-11-02", "md2", {"total_wh": 99.0})
    assert _json.loads(ps.get_report("2026-11-02")["summary"])["total_wh"] == 99.0
    # 不带 summary 的 save（旧调用方兼容）：列清空而不是残留旧摘要
    ps.save_report("2026-11-02", "md3")
    assert ps.get_report("2026-11-02")["summary"] is None


# ---------------------------------------------------------------------------
# 判窗时区（2026-11-28 prod 事故回归：容器 TZ=UTC → 00:00-09:00 窗口执行成
# 北京白天 08:00-17:00，白天把 2080ai poweroff / tvai suspend）
# ---------------------------------------------------------------------------

def test_in_window_tz_beijing_day_utc_window():
    """prod 事故时刻（北京 11-28 16:45 = UTC 08:45）：按 UTC 判在窗内（误杀路径），
    按上海判窗外（16:45 不在 00:00-09:00）。"""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    ts = datetime(2026, 11, 28, 8, 45, tzinfo=timezone.utc).timestamp()
    assert in_window("00:00", "09:00", ts, ZoneInfo("UTC")) is True       # 事故态
    assert in_window("00:00", "09:00", ts, ZoneInfo("Asia/Shanghai")) is False  # 修复态


def test_in_window_tz_cross_midnight_follows_tz():
    """跨午夜窗口同样按传入时区判：北京 23:30 = UTC 15:30，窗口 22:00-06:00。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    ts = datetime(2026, 11, 28, 23, 30, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    assert in_window("22:00", "06:00", ts, ZoneInfo("Asia/Shanghai")) is True
    assert in_window("22:00", "06:00", ts, ZoneInfo("UTC")) is False


def test_resolve_tz_semantics():
    from backend.power.store import resolve_tz
    assert resolve_tz("") is None                 # 空=系统本地（旧行为不变）
    assert resolve_tz("  ") is None
    assert resolve_tz("Asia/Shanghai") is not None
    assert resolve_tz("Not/AZone") is None        # 坏名=告警+回退，不炸调度器


def test_host_config_three_value_roundtrip_and_clear(pstore):
    """三值（GPU/CPU/主板空闲）+ 路数：写入、读回、显式清空为 NULL。"""
    pstore.upsert_host_config("ai", gpu_idle_w=18.5, cpu_idle_w=95,
                              mobo_idle_w=42, cpu_count=2)
    c = pstore.get_host_config("ai")
    assert c["gpu_idle_w"] == 18.5 and c["cpu_idle_w"] == 95.0
    assert c["mobo_idle_w"] == 42.0 and c["cpu_count"] == 2
    # 显式 None = 清除（判定线随之不成立），不是「保持不变」
    pstore.upsert_host_config("ai", gpu_idle_w=None, cpu_idle_w=None, mobo_idle_w=None)
    c2 = pstore.get_host_config("ai")
    assert c2["gpu_idle_w"] is None and c2["cpu_idle_w"] is None
    assert c2["mobo_idle_w"] is None
    assert c2["cpu_count"] == 2      # 未提供的字段保持不变


def test_legacy_db_upgrade_adds_columns_and_clears_guessed_45(tmp_path):
    """旧库升级：补三列；旧 cpu_idle_w 是 NOT NULL DEFAULT 45（软件猜的瓦数）——
    UPDATE 置 NULL 会撞 IntegrityError，必须重建表清成 NULL；用户填的非 45 值保留。
    重建前留 .pre3v 备份，二次打开幂等。"""
    import os
    import sqlite3
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE power_host_config (
        mid TEXT PRIMARY KEY, mac TEXT NOT NULL DEFAULT '',
        broadcast TEXT NOT NULL DEFAULT '10.0.0.255',
        base_w REAL NOT NULL DEFAULT 40.0,
        cpu_idle_w REAL NOT NULL DEFAULT 45.0,
        cpu_max_w REAL NOT NULL DEFAULT 135.0,
        gpu_power_w REAL NOT NULL DEFAULT 25.0,
        gpu_util_pct REAL NOT NULL DEFAULT 10.0,
        cpu_pct REAL NOT NULL DEFAULT 5.0,
        idle_power_w REAL NOT NULL DEFAULT 0,
        actions_allowed INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '')""")
    conn.execute("INSERT INTO power_host_config(mid) VALUES ('ai')")
    conn.execute("INSERT INTO power_host_config(mid, cpu_idle_w) VALUES ('tvai', 60)")
    conn.commit()
    conn.close()

    st = PowerStore(db)
    ai = st.get_host_config("ai")
    tv = st.get_host_config("tvai")
    assert ai["cpu_idle_w"] is None                 # 默认猜测被清 → 不填不判
    assert tv["cpu_idle_w"] == 60.0                 # 手填值保留
    assert ai["gpu_idle_w"] is None and ai["mobo_idle_w"] is None  # 新列已补
    assert ai["cpu_count"] is None
    st.close()

    conn = sqlite3.connect(db)
    info = {r[1]: r for r in conn.execute(
        "PRAGMA table_info(power_host_config)").fetchall()}
    assert info["cpu_idle_w"][3] == 0               # NOT NULL 已解除（重建生效）
    assert info["mid"][5] == 1                      # 主键保留
    assert os.path.exists(db + ".pre3v")            # 重建前留了备份
    conn.close()
    st2 = PowerStore(db)                            # 二次打开幂等
    assert st2.get_host_config("tvai")["cpu_idle_w"] == 60.0
    # 迁移后用户手填 45：标记在，不会被误清
    st2.upsert_host_config("ai", cpu_idle_w=45)
    st2.close()
    st3 = PowerStore(db)
    assert st3.get_host_config("ai")["cpu_idle_w"] == 45.0
    st3.close()


def test_half_migrated_db_still_clears_45(tmp_path):
    """半途库（三列已补、45 未清——dev 实测就是这个状态）：靠迁移标记补做，
    不靠「列缺失」判定。"""
    import sqlite3
    db = str(tmp_path / "half.db")
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE power_host_config (
        mid TEXT PRIMARY KEY, mac TEXT NOT NULL DEFAULT '',
        broadcast TEXT NOT NULL DEFAULT '10.0.0.255',
        base_w REAL NOT NULL DEFAULT 40.0,
        cpu_idle_w REAL NOT NULL DEFAULT 45.0,
        cpu_max_w REAL NOT NULL DEFAULT 135.0,
        gpu_power_w REAL NOT NULL DEFAULT 25.0,
        gpu_util_pct REAL NOT NULL DEFAULT 10.0,
        cpu_pct REAL NOT NULL DEFAULT 5.0,
        idle_power_w REAL NOT NULL DEFAULT 0,
        actions_allowed INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        gpu_idle_w REAL, mobo_idle_w REAL, cpu_count INTEGER)""")
    conn.execute("INSERT INTO power_host_config(mid) VALUES ('ai')")
    conn.execute("INSERT INTO power_host_config(mid, cpu_idle_w) VALUES ('tvai', 60)")
    conn.commit()
    conn.close()

    st = PowerStore(db)
    assert st.get_host_config("ai")["cpu_idle_w"] is None
    assert st.get_host_config("tvai")["cpu_idle_w"] == 60.0
    st.close()
