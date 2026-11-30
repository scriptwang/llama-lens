"""空闲判定状态机（2026-11-30 三值口径：est=主板+CPU空闲×路数+GPU实测 < 待机线×1.25；
三值未填齐 / GPU 读数缺失 = 保守 busy）。"""
from backend.power.estimator import normalize_cfg
from backend.power.idle import PowerDetector, gpu_error, is_monitor_peer

# 三值填齐：待机线 20×1卡 + 40×1路 + 30 = 90，判定线 ×1.25 = 112.5
CFG = normalize_cfg({"gpu_idle_w": 20, "cpu_idle_w": 40, "mobo_idle_w": 30})
# 三值未填（新装机器默认）：没有线就没有判定
CFG_EMPTY = normalize_cfg(None)
MON_PEERS = {"10.0.0.11", "monhost"}


def _metrics(**over):
    m = {
        "reachable": True,
        "gpus": [{"power_w": 20.0, "util_pct": 2.0}],
        "gpu_exit": 0,
        "cpu": {"usage_pct": 2.0},
        "sessions": {"peers": []},
    }
    m.update(over)
    return m


def test_idle_all_conditions_met():
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(), CFG, True)
    assert ev["state"] == "idle"
    # mobo 30 + cpu 40×1 + gpu 实测 20 = 90 < 判定线 112.5
    assert ev["est_w"] == 90.0
    assert ev["details"]["power_th"] == 112.5
    assert ev["active_sessions"] == 0
    assert d.last_state == "idle"


def test_busy_gpu_power_high():
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(gpus=[{"power_w": 85.0, "util_pct": 2.0}]), CFG, True)
    assert ev["state"] == "busy"  # est 155 ≥ 112.5


def test_gpu_util_high_but_power_low_is_idle():
    # util 不参与判定：GPU 实测功率低（est 90 < 112.5）即空闲
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(gpus=[{"power_w": 20.0, "util_pct": 11.0}]), CFG, True)
    assert ev["state"] == "idle"


def test_three_values_missing_never_idle():
    # 未填三值 = 待机线不成立 = 永不空闲（不填不睡，永不瞎猜）——事故日的反面教材
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(), CFG_EMPTY, True)
    assert ev["state"] == "busy"
    assert ev["details"]["power_th"] is None
    assert ev["details"]["power_ok"] is False


def test_three_values_partial_never_idle():
    cfg = normalize_cfg({"gpu_idle_w": 20, "cpu_idle_w": 40})   # 缺主板
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(), cfg, True)
    assert ev["state"] == "busy"
    assert ev["details"]["power_th"] is None
    # 明细仍回传三值供 UI 定位缺哪一格
    by = {t["key"]: t for t in ev["details"]["idle_terms"]}
    assert by["mobo_idle_w"]["w"] is None


def test_cpu_load_not_in_judgement_constant_model():
    # 已知取舍（用户确认）：CPU 在 est 里是常数底耗，CPU 满载而 GPU 空闲读作空闲；
    # 真人会话检查（check_sessions）是第一道闸
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(cpu={"usage_pct": 98.0}), CFG, True)
    assert ev["state"] == "idle"          # 无会话时按口径判空闲
    ev2 = d.evaluate(_metrics(cpu={"usage_pct": 98.0}, sessions={"peers": ["10.9.9.9"]}), CFG, True)
    assert ev2["state"] == "busy"         # 有真人会话 → busy


def test_busy_cpu_missing():
    # CPU 已是常数项：CPU 读数缺失不影响 est，GPU 读数完整即可判
    d = PowerDetector("h", MON_PEERS)
    m = _metrics()
    m["cpu"] = {"usage_pct": None}
    assert d.evaluate(m, CFG, True)["state"] == "idle"


def test_busy_human_session():
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(sessions={"peers": ["10.9.9.9"]}), CFG, True)
    assert ev["state"] == "busy"
    assert ev["active_sessions"] == 1


def test_monitor_peers_excluded():
    # 本机出口 IP / hostname / 本地终端 不算真人会话
    d = PowerDetector("h", MON_PEERS)
    peers = ["10.0.0.11", "monhost", "localhost", "", "console", "(none)"]
    ev = d.evaluate(_metrics(sessions={"peers": peers}), CFG, True)
    assert ev["state"] == "idle"
    assert ev["active_sessions"] == 0
    assert is_monitor_peer("10.0.0.11", MON_PEERS)
    assert not is_monitor_peer("10.9.9.9", MON_PEERS)


def test_check_sessions_disabled_ignores_peers():
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(sessions={"peers": ["10.9.9.9"]}), CFG, False)
    assert ev["state"] == "idle"
    assert ev["details"]["sess_ok"] is True


def test_offline():
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate({"reachable": False}, CFG, True)
    assert ev["state"] == "offline"
    assert ev["est_w"] is None


def test_no_gpu_host_conservative_busy():
    # 无 nvidia-smi（exit 127，pve/devbox）→ GPU 实测缺位，整机功耗无从核实 → 保守不判空闲
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(gpus=[], gpu_exit=127), CFG, True)
    assert ev["state"] == "busy"
    assert ev["details"]["gpu_ok"] is False


def test_gpu_driver_error_counts_busy():
    # nvidia-smi 存在但读数失败（exit 非 0/127 且无数据）→ 按 busy 防误挂起
    d = PowerDetector("h", MON_PEERS)
    m = _metrics(gpus=[], gpu_exit=9)
    assert gpu_error(m)
    assert d.evaluate(m, CFG, True)["state"] == "busy"


def test_gpu_exit_zero_empty_list_busy():
    # exit 0 但空列表同样无读数 → 保守 busy
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(gpus=[], gpu_exit=0), CFG, True)
    assert ev["state"] == "busy"


def test_gpu_power_none_busy():
    # 有卡但 power_w 读数缺失（None）→ 读数不完整，保守 busy
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(gpus=[{"power_w": None, "util_pct": 0.0}]), CFG, True)
    assert ev["state"] == "busy"
    assert ev["details"]["gpu_ok"] is False


def test_gpu_exit_absent_no_assumption():
    d = PowerDetector("h", MON_PEERS)
    m = _metrics(gpus=[], gpu_exit=None)
    assert not gpu_error(m)
    assert d.evaluate(m, CFG, True)["state"] == "busy"  # 无读数不假设空闲


def test_snapshot_and_reset():
    import time
    d = PowerDetector("h", MON_PEERS)
    d.idle_since = time.time() - 300
    snap = d.snapshot(time.time())
    assert snap["idle_sec"] == 300
    assert snap["suspended"] is False
    d.last_action = "suspend"
    d.last_state = "offline"
    assert d.snapshot(time.time())["suspended"] is True
    d.idle_start_logged = True
    d.reset_idle()
    assert d.idle_since is None
    assert d.idle_start_logged is False   # 下一段空闲要重新记一次 idle_start


def test_settle_hysteresis_enter_idle_needs_consecutive_ticks():
    """进 idle 需连续 3 tick（防抖）；出 idle 立即生效（不给安全方向加延迟）。

    2026-11-06 00:02–00:32 tvai 在 GPU 功耗阈值线上抖出 30+ 对 idle_start/idle_break。
    """
    busy_m = _metrics(gpus=[{"power_w": 85.0, "util_pct": 5.0}])
    d = PowerDetector("h", MON_PEERS)
    ev = d.evaluate(_metrics(), CFG, True)   # 冷启动无历史态：采纳即时判定
    assert ev["state"] == "idle" and ev["settled"] == "idle"

    d.evaluate(busy_m, CFG, True)            # busy → 立即出 idle
    assert d.state == "busy"

    for _ in range(2):                       # 抖回 idle 的前两 tick 不切换稳定态
        ev = d.evaluate(_metrics(), CFG, True)
        assert ev["state"] == "idle"         # 即时判定照旧返回，便于取证
        assert ev["settled"] == "busy"
        assert d.raw_state == "idle" and d.state == "busy"

    ev = d.evaluate(_metrics(), CFG, True)   # 第 3 个连续 tick → 稳定态才 idle
    assert ev["settled"] == "idle" and d.state == "idle"
    snap = d.snapshot(0.0)
    assert snap["state"] == "idle" and snap["raw_state"] == "idle"


def test_settle_ticks_configurable_and_offline_is_immediate():
    busy_m = _metrics(gpus=[{"power_w": 85.0, "util_pct": 5.0}])
    d = PowerDetector("h", MON_PEERS, settle_idle_ticks=1)
    d.evaluate(busy_m, CFG, True)
    d.evaluate(_metrics(), CFG, True)
    assert d.state == "idle"                 # settle=1 → 无防抖延迟
    d.evaluate({"reachable": False}, CFG, True)
    assert d.state == "offline" and d.raw_state == "offline"   # 离线不等凑数
