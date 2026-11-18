from backend.alerts import evaluate_alerts
from backend.config import DEFAULT_THRESHOLDS


def _llama(online=True):
    return {"type": "llama_cpp", "online": online, "model": {}, "ctx": {}, "log": {}}


def _hm(reachable=True, gpus=None, cpu=None, mem=None, disk=None):
    return {
        "reachable": reachable,
        "gpus": gpus or [],
        "cpu": {"usage_pct": cpu},
        "mem": mem or {},
        "disk": {"mounts": disk or []},
    }


def test_offline_alerts():
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _llama(False), _hm(False))
    m = {x["metric"]: x["level"] for x in a}
    assert m["engine"] == "danger"
    assert m["ssh"] == "warn"


def test_unidentified_auto_host_no_engine_danger():
    """auto 表单、端口从未自证出引擎（dev 面板机这类）：没引擎≠引擎坏了。"""
    eng = {"type": "llama_cpp", "online": False, "type_auto": True,
           "detected_type": None, "display": "未识别"}
    a = evaluate_alerts(DEFAULT_THRESHOLDS, eng, _hm())
    assert "engine" not in {x["metric"] for x in a}


def test_detected_auto_host_offline_still_danger():
    """auto 但识别过（detected_type 有值）→ 离线是故障，danger 照发。"""
    eng = {"type": "vllm", "online": False, "type_auto": True, "detected_type": "vllm"}
    m = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, eng, _hm())}
    assert m["engine"] == "danger"


def test_gpu_thresholds():
    gpus = [{"index": 0, "util_pct": 95.0, "mem_used_mb": 960, "mem_total_mb": 1000,
             "temp_c": 88.0, "power_w": 320.0, "power_limit_w": 350.0}]
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _llama(), _hm(gpus=gpus))
    m = {x["metric"]: x["level"] for x in a}
    # 2026-11-17 口径：util/power/mem 负荷项无 danger（满负荷≠坏），温度保留物理红线
    assert m["gpu0.util"] == "warn"      # 95 >= 80，无 danger 级
    assert m["gpu0.mem"] == "warn"       # 96% >= 85；danger 要 >=98
    assert m["gpu0.temp"] == "danger"    # 88 >= 85（红线仍在）
    assert m["gpu0.power"] == "warn"     # 91.4% >= 85，无 danger 级
    # 显存逼近 OOM 才 danger
    g2 = [{"index": 1, "util_pct": 10.0, "mem_used_mb": 985, "mem_total_mb": 1000,
           "temp_c": 60.0, "power_w": 100.0, "power_limit_w": 350.0}]
    m2 = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, _llama(), _hm(gpus=g2))}
    assert m2["gpu1.mem"] == "danger"    # 98.5 >= 98


def test_cpu_mem_disk():
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _llama(), _hm(cpu=85.0, mem={"total_mb": 100, "used_mb": 90},
                                          disk=[{"mount": "/", "use_pct": 82.0}]))
    m = {x["metric"]: x["level"] for x in a}
    assert m["cpu"] == "warn"
    assert m["mem"] == "warn"
    assert m["disk:/"] == "warn"


def test_mtp_inverted_and_ctx():
    eng = _llama()
    eng["ctx"] = {"pct": 85.0}
    eng["speculative"] = {"kind": "mtp", "accept_rate": 0.60}
    a = evaluate_alerts(DEFAULT_THRESHOLDS, eng, _hm())
    m = {x["metric"]: x["level"] for x in a}
    assert m["mtp"] == "warn"     # 60% < 80；接受率无 danger（效率≠故障，2026-11-17）
    assert m["ctx"] == "warn"     # 85% >= 80；ctx 无 danger（真事故走 kv.exhausted_delta）


# ---------------- KV 池语义（kind=kv）：高水位=缓存热，只有准入伤害才告警 ----------------
def _kv_engine(pct, exhausted_delta=0, waiting=0):
    eng = _llama()
    eng["ctx"] = {"pct": pct, "kind": "kv", "exhausted_delta": exhausted_delta}
    eng["queue"] = {"waiting": waiting}
    return eng


def test_kv_high_water_no_pressure_no_alert():
    """97.3% 满池 + 无排队 + 无失败 → 不告警（缓存满是正常且有益）。"""
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _kv_engine(97.3), _hm())
    assert not [x for x in a if x["metric"] == "ctx"]


def test_kv_exhausted_is_danger():
    """Δexhausted>0：引擎真的因池放不下拒绝请求 → danger（与水位无关）。"""
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _kv_engine(60.0, exhausted_delta=1), _hm())
    m = {x["metric"]: x["level"] for x in a}
    assert m["ctx"] == "danger"


def test_kv_high_water_with_waiting_warn():
    """池 ≥98% 且有请求排队 → warn。"""
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _kv_engine(98.5, waiting=2), _hm())
    m = {x["metric"]: x["level"] for x in a}
    assert m["ctx"] == "warn"


def test_kv_missing_exhausted_field_still_safe():
    """sglang/vllm 无 exhausted 指标（字段缺失）：只按 高水位+排队 规则，不崩不误报。"""
    eng = _kv_engine(99.0)
    del eng["ctx"]["exhausted_delta"]
    a = evaluate_alerts(DEFAULT_THRESHOLDS, eng, _hm())
    assert not [x for x in a if x["metric"] == "ctx"]   # waiting=0 → 无排队压力
    eng2 = _kv_engine(99.0, waiting=1)
    del eng2["ctx"]["exhausted_delta"]
    m2 = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, eng2, _hm())}
    assert m2["ctx"] == "warn"


# ---------------- ninfer 2026-11-13：ctx=会话(kind=ctx) + kv=池分离 ----------------
def _ninfer_engine(ctx_pct, exhausted_delta=0):
    """ctx 块是会话语义（kind=ctx，走阈值告警），池 exhausted 计数器挪到 kv 块。"""
    eng = _llama()
    eng["ctx"] = {"pct": ctx_pct, "kind": "ctx", "used": 70575, "total": 262144}
    eng["kv"] = {"exhausted_delta": exhausted_delta, "used": 174080, "pct": 100.0}
    eng["queue"] = {"waiting": 0}
    return eng


def test_ninfer_pool_exhausted_still_danger_via_kv():
    """会话语义引擎的池准入失败（kv.exhausted_delta>0）仍触发 ctx danger，不因口径切换丢信号。"""
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _ninfer_engine(26.9, exhausted_delta=1), _hm())
    m = {x["metric"]: x["level"] for x in a}
    assert m["ctx"] == "danger"


def test_ninfer_session_pct_uses_threshold():
    """无准入失败时，ctx 按会话占用百分比走阈值（90% → danger），与 llama.cpp 同口径。"""
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _ninfer_engine(92.0), _hm())
    m = {x["metric"]: x["level"] for x in a}
    assert m["ctx"] == "warn"   # 会话语义无 danger 级（2026-11-17 口径）


def test_full_load_engine_has_no_danger():
    """用户实报场景（2080ai 双卡满载）：util 95-100 / power ~95-100 / mem 93 / mtp 42.9
    ——旧口径 5 个 danger，新口径应 0 个 danger（全是 warn）。红只留给真事故。"""
    eng = _llama()
    eng["speculative"] = {"kind": "mtp", "accept_rate": 0.429}
    gpus = [
        {"index": 0, "util_pct": 95.0, "mem_used_mb": 20958, "mem_total_mb": 22528,
         "temp_c": 70.0, "power_w": 190.0, "power_limit_w": 200.0},
        {"index": 1, "util_pct": 95.0, "mem_used_mb": 20958, "mem_total_mb": 22528,
         "temp_c": 68.0, "power_w": 199.6, "power_limit_w": 200.0},
    ]
    a = evaluate_alerts(DEFAULT_THRESHOLDS, eng, _hm(gpus=gpus))
    assert not [x for x in a if x["level"] == "danger"], a
    assert len([x for x in a if x["level"] == "warn"]) >= 5   # 黄可以提醒，红必须沉默


def test_queue_32_and_disk_95_are_danger():
    eng = _llama()
    eng["queue"] = {"waiting": 32}
    m = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, eng, _hm())}
    assert m["queue"] == "danger"
    eng2 = _llama()
    eng2["queue"] = {"waiting": 20}
    m2 = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, eng2, _hm())}
    assert m2["queue"] == "warn"      # 20 < 32：批量灌入不算堵死
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _llama(), _hm(disk=[{"mount": "/data", "use_pct": 92.0}]))
    assert {x["metric"]: x["level"] for x in a}["disk:/data"] == "warn"   # 92 < 95
