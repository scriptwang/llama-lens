"""P4：NInfer 适配器（/health 在线判据 + /metrics 计数器差分 + /v1/models 模型）。

指标名与语义取自官方文档（见 engine/spec.py ninfer 条目），不是推测：
ninfer_requests_* / ninfer_{prompt,generation}_tokens_total /
ninfer_spec_decode_{rounds,draft_tokens,accepted_tokens}_total /
ninfer_device_kv_{used,capacity}_pages / ninfer_max_context_tokens
"""
import asyncio
import types

from backend.engine.ninfer import NinferEngine
from backend.engine.prom import parse

HEALTH_OK = (True, 200, {"status": "ok"})
HEALTH_DOWN = (False, 503, {"status": "unavailable"})

METRICS_1 = """\
# HELP ninfer_requests_running Running requests
ninfer_requests_running 2
ninfer_requests_waiting 5
ninfer_requests_prefilling 1
ninfer_device_kv_used_pages 120
ninfer_device_kv_capacity_pages 1000
ninfer_max_context_tokens 32768
ninfer_prompt_tokens_total 1000
ninfer_generation_tokens_total 500
ninfer_spec_decode_rounds_total 100
ninfer_spec_decode_draft_tokens_total 400
ninfer_spec_decode_accepted_tokens_total 240
"""

METRICS_2 = """\
ninfer_requests_running 3
ninfer_requests_waiting 0
ninfer_device_kv_used_pages 320
ninfer_device_kv_capacity_pages 1000
ninfer_prompt_tokens_total 3000
ninfer_generation_tokens_total 1500
ninfer_spec_decode_rounds_total 200
ninfer_spec_decode_draft_tokens_total 800
ninfer_spec_decode_accepted_tokens_total 520
"""


class FakeEvents:
    def __init__(self):
        self.calls = []

    def set_engine_online(self, ts, online, model_name="", engine_name=""):
        self.calls.append(("online", online, engine_name))

    def set_model(self, ts, name):
        self.calls.append(("model", name))


class FakeHttp:
    def __init__(self, health=HEALTH_OK, metrics_text="", models=None):
        self.health = health
        self.metrics_text = metrics_text
        self.models = models
        self.closed = False

    async def get(self, path):
        if path == "/health":
            return self.health
        if path == "/v1/models" and self.models:
            return True, 200, self.models
        return False, None, None

    async def get_text(self, path):
        if path == "/metrics" and self.metrics_text:
            return True, self.metrics_text
        return False, None

    async def close(self):
        self.closed = True


def _cfg():
    eng = types.SimpleNamespace(type="ninfer", host="ninfer.lan", port=8080,
                                timeout=3.0, interval=1.0, slow_interval=30.0,
                                api_key=None)
    return types.SimpleNamespace(id="n1", engine=eng)


def _engine(http=None):
    e = NinferEngine(_cfg(), FakeEvents(), None, None)
    if http is not None:
        e._http = http
    return e


# ---------------------------------------------------------------- 在线判据
def test_online_uses_spec_probe_json_field():
    e = _engine(FakeHttp(health=HEALTH_OK))
    asyncio.run(e._fast_cycle())
    assert e.online is True


def test_offline_when_health_reports_unavailable():
    e = _engine(FakeHttp(health=HEALTH_DOWN))
    asyncio.run(e._fast_cycle())
    assert e.online is False


def test_metrics_scrape_alone_proves_online():
    e = _engine(FakeHttp(health=HEALTH_DOWN, metrics_text=METRICS_1))
    asyncio.run(e._fast_cycle())
    assert e.online is True


def test_online_transition_emits_event_once():
    http = FakeHttp(health=HEALTH_OK)
    e = _engine(http)
    asyncio.run(e._fast_cycle())
    asyncio.run(e._fast_cycle())
    online_calls = [c for c in e.events.calls if c[0] == "online"]
    assert len(online_calls) == 1
    assert online_calls[0][2] == "NInfer"


# ---------------------------------------------------------------- 计数器差分
def test_speeds_from_counter_deltas():
    e = _engine()
    e._apply_metrics(parse(METRICS_1), 100.0)      # 首轮只建基线，不产速度
    assert e.state["gen_speed_tps"] == 0.0
    e._apply_metrics(parse(METRICS_2), 102.0)      # dt=2s
    assert e.state["gen_speed_tps"] == 500.0       # (1500-500)/2
    assert e.state["prompt_speed_tps"] == 1000.0   # (3000-1000)/2


def test_counter_reset_does_not_produce_negative_speed():
    e = _engine()
    e._apply_metrics(parse(METRICS_2), 100.0)
    assert e.state["gen_speed_tps"] == 0.0         # 首轮建基线
    e._apply_metrics(parse(METRICS_1), 102.0)      # 计数器回退（引擎重启）
    assert e.state["gen_speed_tps"] == 0.0         # 不出现负值
    e._apply_metrics(parse(METRICS_2), 104.0)      # 基线已重建为 METRICS_1 的值
    assert e.state["gen_speed_tps"] == 500.0       # (1500-500)/2


def test_queue_kv_and_speculative_parsed():
    e = _engine()
    e._apply_metrics(parse(METRICS_1), 100.0)
    e._apply_metrics(parse(METRICS_2), 102.0)
    req = e.state["requests"]
    assert req["running"] == 3 and req["waiting"] == 0
    kv = e.state["kv"]
    assert kv["used"] == 320 and kv["total"] == 1000
    assert kv["pct"] == 32.0 and kv["remaining"] == 680
    spec = e.state["speculative"]
    assert spec["accept_rate"] == 0.7              # (520-240)/(800-400)
    assert spec["accept_length"] == 3.8            # 1 + 280/100


def test_max_context_tokens_into_model():
    e = _engine()
    e._apply_metrics(parse(METRICS_1), 100.0)
    assert e.state["model"]["max_context_tokens"] == 32768


# ---------------------------------------------------------------- 快照契约
def test_snapshot_block_capabilities_and_semantics():
    e = _engine()
    e._apply_metrics(parse(METRICS_1), 100.0)
    e._apply_metrics(parse(METRICS_2), 102.0)
    b = e.snapshot_block({}, 500.0, 1000.0, "metrics")
    assert b["display"] == "NInfer"
    assert "queue" in b["capabilities"] and "metrics_scrape" in b["capabilities"]
    assert "slots" not in b["capabilities"]        # ninfer 无 slot 概念
    assert b["ctx"]["kind"] == "kv"
    assert b["speculative"]["kind"] == "mtp"       # 有 accept_rate → 百分比口径
    assert b["queue"]["waiting"] == 0


def test_portal_extra_reports_queue_depth():
    e = _engine()
    e._apply_metrics(parse(METRICS_1), 100.0)
    b = e.snapshot_block({}, 0.0, 0.0, "metrics")
    assert e.portal_extra(b) == {"queued": 5}


# ---------------------------------------------------------------- 模型清单
def test_model_from_v1_models_and_event():
    e = _engine(FakeHttp(models={"data": [{"id": "qwen3-32b.ninfer", "max_model_len": 32768}]}))
    asyncio.run(e._slow_cycle())
    assert e.state["model"]["name"] == "qwen3-32b.ninfer"
    assert e.state["model"]["max_model_len"] == 32768
    assert ("model", "qwen3-32b.ninfer") in e.events.calls


def test_slow_cycle_tolerates_missing_endpoint():
    e = _engine(FakeHttp())
    asyncio.run(e._slow_cycle())                   # 不抛异常
    assert e.state["model"] == {}


def test_factory_resolves_ninfer_adapter():
    from backend.engine import create_engine
    ev = FakeEvents()
    eng = create_engine(_cfg(), ev, None, None)
    assert eng.type_name == "ninfer"
    assert eng.display_name == "NInfer"
