"""P4b：vLLM 适配器（候选指标名解析 + 计数器差分）。

覆盖 v1（*_total、kv_cache_usage_perc）与 v0（无 _total、gpu_cache_usage_perc）
两种命名，因为面板无法假设用户装的 vLLM 版本。
"""
import asyncio
import types

from backend.engine.prom import parse
from backend.engine.vllm import VllmEngine

MODELS_OK = (True, 200, {"object": "list", "data": [{"id": "qwen2.5-7b-instruct", "max_model_len": 32768}]})

METRICS_V1_1 = """\
# HELP vllm:num_requests_running Number of requests currently running on GPU.
vllm:num_requests_running 4
vllm:num_requests_waiting 11
vllm:kv_cache_usage_perc 0.42
vllm:prompt_tokens_total 2000
vllm:generation_tokens_total 800
vllm:spec_decode_num_draft_tokens_total 500
vllm:spec_decode_num_accepted_tokens_total 300
"""

METRICS_V1_2 = """\
vllm:num_requests_running 6
vllm:num_requests_waiting 2
vllm:kv_cache_usage_perc 0.67
vllm:prompt_tokens_total 6000
vllm:generation_tokens_total 2800
vllm:spec_decode_num_draft_tokens_total 1000
vllm:spec_decode_num_accepted_tokens_total 650
"""

METRICS_V0 = """\
vllm:num_requests_running 1
vllm:num_requests_waiting 0
vllm:gpu_cache_usage_perc 25
vllm:prompt_tokens 100
vllm:generation_tokens 50
"""


class FakeEvents:
    def __init__(self):
        self.calls = []

    def set_engine_online(self, ts, online, model_name="", engine_name=""):
        self.calls.append(("online", online, engine_name))

    def set_model(self, ts, name):
        self.calls.append(("model", name))


class FakeHttp:
    def __init__(self, models=MODELS_OK, metrics_text=""):
        self.models = models
        self.metrics_text = metrics_text

    async def get(self, path):
        if path == "/v1/models" and self.models:
            return self.models
        return False, None, None

    async def get_text(self, path):
        if path == "/metrics" and self.metrics_text:
            return True, self.metrics_text
        return False, None

    async def close(self):
        return None


def _cfg():
    eng = types.SimpleNamespace(type="vllm", host="v.lan", port=8000, timeout=3.0,
                                interval=1.0, slow_interval=30.0, api_key=None)
    return types.SimpleNamespace(id="v1", engine=eng)


def _engine(http=None):
    e = VllmEngine(_cfg(), FakeEvents(), None, None)
    if http is not None:
        e._http = http
    return e


# ---------------------------------------------------------------- 指标名兼容
def test_v1_metric_names_resolved_and_remembered():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    assert e._resolved["prompt_tokens"] == "vllm:prompt_tokens_total"
    assert e._resolved["kv_pct"] == "vllm:kv_cache_usage_perc"


def test_v0_metric_names_fallback():
    e = _engine()
    e._apply_metrics(parse(METRICS_V0), 100.0)
    assert e._resolved["prompt_tokens"] == "vllm:prompt_tokens"
    assert e._resolved["kv_pct"] == "vllm:gpu_cache_usage_perc"
    assert e.state["kv"]["pct"] == 25.0            # 已是百分数，不再 ×100


# ---------------------------------------------------------------- 数值
def test_queue_and_kv_pct():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    assert e.state["requests"]["running"] == 4
    assert e.state["requests"]["waiting"] == 11
    assert e.state["kv"]["pct"] == 42.0            # 0.42 → 42.0
    assert e.state["kv"]["used"] is None           # vLLM 不给 used/total，留空不硬造


def test_speeds_from_counter_deltas():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    assert e.state["gen_speed_tps"] == 0.0
    e._apply_metrics(parse(METRICS_V1_2), 102.0)
    assert e.state["gen_speed_tps"] == 1000.0      # (2800-800)/2
    assert e.state["prompt_speed_tps"] == 2000.0   # (6000-2000)/2


def test_counter_reset_keeps_last_speed():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_2), 100.0)
    e._apply_metrics(parse(METRICS_V1_1), 102.0)   # 计数器回退
    assert e.state["gen_speed_tps"] == 0.0         # 不出现负值


def test_speculative_accept_rate():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    e._apply_metrics(parse(METRICS_V1_2), 102.0)
    assert e.state["speculative"]["accept_rate"] == 0.7   # (650-300)/(1000-500)


def test_ring_extras_use_persisted_series_names():
    """ring_extras 的键必须是 history.ENGINE_SERIES 里的列名。

    此前自造 accept_rate：ts_engine 没有该列，HistoryWriter 静默丢弃，
    表现为面板实时值正常但历史 mtp_acceptance 恒空。
    """
    from backend.history import ENGINE_SERIES
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    e._apply_metrics(parse(METRICS_V1_2), 102.0)
    extras = e.ring_extras()
    assert extras and set(extras) <= set(ENGINE_SERIES)
    assert extras["mtp_acceptance"] == 0.7     # 序列口径是 0–1 比值（前端 ×100），不得写百分比


def test_missing_metrics_leaves_fields_empty_not_zero():
    e = _engine()
    e._apply_metrics(parse("unrelated_metric 1\n"), 100.0)
    assert e.state["requests"]["waiting"] is None
    assert e.state["kv"]["pct"] is None


# ---------------------------------------------------------------- 快照契约
def test_snapshot_block_capabilities():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    b = e.snapshot_block({}, 1.0, 2.0, "metrics")
    assert b["display"] == "vLLM"
    assert "queue" in b["capabilities"] and "metrics_scrape" in b["capabilities"]
    assert "slots" not in b["capabilities"]
    assert b["ctx"]["kind"] == "kv"
    assert b["queue"]["waiting"] == 11


def test_portal_extra_reports_queue_depth():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    b = e.snapshot_block({}, 0.0, 0.0, "metrics")
    assert e.portal_extra(b) == {"queued": 11}


# ---------------------------------------------------------------- 在线与模型
def test_models_endpoint_marks_online():
    e = _engine(FakeHttp(models=MODELS_OK))
    asyncio.run(e._fast_cycle())
    assert e.online is True


def test_metrics_only_marks_online():
    e = _engine(FakeHttp(models=None, metrics_text=METRICS_V1_1))
    asyncio.run(e._fast_cycle())
    assert e.online is True


def test_model_name_and_event():
    e = _engine(FakeHttp(models=MODELS_OK))
    asyncio.run(e._slow_cycle())
    assert e.state["model"]["name"] == "qwen2.5-7b-instruct"
    assert e.state["model"]["max_model_len"] == 32768
    assert ("model", "qwen2.5-7b-instruct") in e.events.calls


def test_factory_resolves_vllm_adapter():
    from backend.engine import create_engine
    eng = create_engine(_cfg(), FakeEvents(), None, None)
    assert eng.type_name == "vllm"
    assert eng.display_name == "vLLM"
