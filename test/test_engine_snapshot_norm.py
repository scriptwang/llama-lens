"""P2a 归一化测试：snapshot_block() 补齐统一字段，上层因此不需要引擎名。"""
from backend.alerts import evaluate_alerts
from backend.config import DEFAULT_THRESHOLDS
from backend.engine.base import EngineAdapter


class _FakeSglang(EngineAdapter):
    type_name = "sglang"
    display_name = "SGLang"
    queue_key = "requests"

    def build_block(self, host_metrics, gen, prompt, source):
        return {"type": "sglang", "online": True, "requests": {"waiting": 8}, "ctx": {"pct": 50.0}}


class _FakeLlama(EngineAdapter):
    type_name = "llama_cpp"
    display_name = "llama.cpp"
    spec_accept_path = ("log", "mtp", "acceptance")

    def build_block(self, host_metrics, gen, prompt, source):
        return {"type": "llama_cpp", "online": True, "log": {"mtp": {"acceptance": 0.72}}}


def _hm():
    return {"reachable": True, "gpus": [], "cpu": {}, "mem": {}, "disk": {"mounts": []}}


def test_snapshot_block_adds_capabilities_and_display():
    b = _FakeSglang(None, None, None, None).snapshot_block({}, 1.0, 2.0, "api")
    assert b["display"] == "SGLang"
    assert "queue" in b["capabilities"] and "slots" not in b["capabilities"]
    assert all(isinstance(c, str) for c in b["capabilities"])   # JSON 可序列化


def test_queue_normalized_from_engine_specific_key():
    b = _FakeSglang(None, None, None, None).snapshot_block({}, 1.0, 2.0, "api")
    assert b["queue"]["waiting"] == 8
    m = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, b, _hm())}
    assert m["queue"] == "warn"          # 8 >= warn 8


def test_speculative_accept_rate_normalized_from_log():
    b = _FakeLlama(None, None, None, None).snapshot_block({}, 1.0, 2.0, "api")
    assert b["speculative"]["accept_rate"] == 0.72
    assert b["speculative"]["kind"] == "mtp"
    m = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, b, _hm())}
    assert m["mtp"] == "warn"            # 72% < 80 → warn（inverted）；未低于 65 故非 danger


def test_no_queue_field_means_no_queue_alert_not_engine_check():
    b = _FakeLlama(None, None, None, None).snapshot_block({}, 1.0, 2.0, "api")
    assert "queue" not in b
    m = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, b, _hm())}
    assert "queue" not in m


def test_offline_alert_metric_is_unified():
    b = _FakeLlama(None, None, None, None).snapshot_block({}, 1.0, 2.0, "api")
    b["online"] = False
    m = {x["metric"]: x["level"] for x in evaluate_alerts(DEFAULT_THRESHOLDS, b, _hm())}
    assert m["engine"] == "danger"
    assert "llama" not in m
