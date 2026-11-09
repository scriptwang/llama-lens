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
