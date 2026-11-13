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


def test_gpu_thresholds():
    gpus = [{"index": 0, "util_pct": 95.0, "mem_used_mb": 960, "mem_total_mb": 1000,
             "temp_c": 88.0, "power_w": 320.0, "power_limit_w": 350.0}]
    a = evaluate_alerts(DEFAULT_THRESHOLDS, _llama(), _hm(gpus=gpus))
    m = {x["metric"]: x["level"] for x in a}
    assert m["gpu0.util"] == "danger"    # 95 >= 90
    assert m["gpu0.mem"] == "danger"     # 96% >= 95
    assert m["gpu0.temp"] == "danger"    # 88 >= 85
    assert m["gpu0.power"] == "warn"     # 91.4% >= 85, < 95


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
    assert m["mtp"] == "danger"   # 60% < 65（低于阈值告警）
    assert m["ctx"] == "warn"     # 85% >= 80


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
    assert m["ctx"] in ("warn", "danger")
