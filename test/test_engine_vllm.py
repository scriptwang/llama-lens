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


# ---------------------------------------------------------- 缓存命中率（十三批 cache_hit）
PC_A = "vllm:prefix_cache_hits_total 1000\nvllm:prefix_cache_queries_total 4000\n"
PC_B = "vllm:prefix_cache_hits_total 1400\nvllm:prefix_cache_queries_total 5000\n"


def test_cache_hit_window_delta():
    e = _engine()
    e._apply_metrics(parse(PC_A), 100.0)
    assert e.state["cache_hit_rate"] is None          # 首轮只建基线
    e._apply_metrics(parse(PC_B), 105.0)              # 窗 5s < 8s → 不更新
    assert e.state["cache_hit_rate"] is None
    e._apply_metrics(parse(PC_B), 109.0)              # 窗 9s：hits 400 / queries 1000
    assert e.state["cache_hit_rate"] == 0.4
    assert e.ring_extras()["cache_hit"] == 0.4


def test_cache_hit_stale_value_expires_after_traffic():
    e = _engine()
    e._apply_metrics(parse(PC_A), 100.0)
    e._apply_metrics(parse(PC_B), 109.0)              # 有流量 → 0.4
    assert e.state["cache_hit_rate"] == 0.4
    # 空拍把带流量的旧样本推出 deque（16 拍）后，dq=0 → 必须过期。
    # 不置 None 会把 0.4 每秒复读进 ring（2026-11-16 live 实锤满屏 0.0）。
    for t in range(110, 126):
        e._apply_metrics(parse(PC_B), float(t))
    assert e.state["cache_hit_rate"] is None
    assert "cache_hit" not in (e.ring_extras() or {})


def test_cache_hit_no_traffic_leaves_gap():
    e = _engine()
    e._apply_metrics(parse(PC_A), 100.0)
    e._apply_metrics(parse(PC_A), 120.0)              # 无新查询 → None 留洞，不伪造 0
    assert e.state["cache_hit_rate"] is None
    assert "cache_hit" not in (e.ring_extras() or {})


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


METRICS_V1_3 = """\
vllm:num_requests_running 3
vllm:num_requests_waiting 0
vllm:kv_cache_usage_perc 0.70
vllm:prompt_tokens_total 14000
vllm:generation_tokens_total 5800
vllm:spec_decode_num_draft_tokens_total 1200
vllm:spec_decode_num_accepted_tokens_total 800
"""


def test_speeds_from_counter_deltas():
    e = _engine()
    e._apply_metrics(parse(METRICS_V1_1), 100.0)
    assert e.state["gen_speed_tps"] == 0.0
    e._apply_metrics(parse(METRICS_V1_2), 102.0)
    assert e.state["gen_speed_tps"] == 0.0         # gen 窗下限 4s，2s 不更新（二十一批去锯齿）
    # prompt 不再吃逐秒差分：chunked prefill 1s 拍内完成会漏采恒 0（十一批改 10s 滑窗）
    assert e.state["prompt_speed_tps"] == 0.0      # 窗口仅 2s (<30s) 不更新
    e._apply_metrics(parse(METRICS_V1_3), 113.0)
    assert e.state["gen_speed_tps"] == 272.73      # (5800-2800)/(113-102)：100 锚点被 12s 滚窗剪掉
    assert e.state["prompt_speed_tps"] == 0.0      # 13s (<30s) 不更新
    e._apply_metrics(parse(METRICS_V1_3), 135.0)   # 同值再拍拉长窗
    assert e.state["prompt_speed_tps"] == 342.86   # (14000-2000)/(135-100) 30s 长窗


def test_gen_window_kills_counter_sawtooth():
    """vLLM 计数 ~1Hz 批量更新：逐拍差分是 0↔200 方波（2080ai ts_engine 实锤）。
    滑窗后真值 ~100 恒定可见。"""
    e = _engine()
    seq = [100.0, 101.0, 102.0, 103.0, 104.0]
    gens = [0, 200, 200, 400, 400]
    for t, g in zip(seq, gens):
        m = parse("vllm:num_requests_running 1\nvllm:generation_tokens_total %d\n" % g)
        e._apply_metrics(m, t)
    assert e.state["gen_speed_tps"] == 100.0       # (400-0)/(104-100)
    # 停流：running=0 gauge 立即归零，窗不拖稀释尾巴
    m = parse("vllm:num_requests_running 0\nvllm:generation_tokens_total 400\n")
    e._apply_metrics(m, 108.0)
    assert e.state["gen_speed_tps"] == 0.0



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
    # vLLM 的 KV 只有百分比 → kv_pct 独立序列（趋势图 kind=kv 走 % 轴）；队列并发同批入库
    assert extras["kv_pct"] == 67.0
    assert extras["req_running"] == 6 and extras["req_waiting"] == 2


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


# ---------------------------------------------------------------- 模型元数据探针（十一批）
def test_parse_meta_hf_dir_fields_and_size_fallback():
    import json as _json
    from backend.engine.meta import parse_meta
    raw = {"num_hidden_layers": 48, "hidden_size": 5120, "vocab_size": 151936,
           "num_key_value_heads": 4, "num_nextn_predict_layers": 1,
           "num_local_experts": 512, "num_experts_per_tok": 10,
           "model_type": "qwen3_next", "arch": "Qwen3NextForCausalLM",
           "quant_quant_method": "modelopt", "quant_bits": 4,
           "weight_bytes": 13500000000, "dir_bytes": 14200000000}
    out = parse_meta("META " + _json.dumps(raw))
    assert out["n_layers"] == 48 and out["n_vocab"] == 151936
    assert out["mtp_layers"] == 1                      # MTP 头
    assert out["n_experts"] == 512 and out["n_experts_active"] == 10
    assert out["quantization"] == "modelopt"
    assert out["weight_bytes"] == 13500000000
    assert out["file_size"] == 14200000000             # 目录字节兜底卡片体积口径


def test_parse_meta_junk_returns_none():
    from backend.engine.meta import parse_meta
    assert parse_meta("") is None
    assert parse_meta("nothing here") is None
    assert parse_meta("META not-json") is None
    assert parse_meta("META {}") is None


class _FakeSsh:
    def __init__(self, text):
        self.text = text
        self.cmd = None

    async def exec_command(self, cmd, timeout=None):
        self.cmd = cmd
        return self.text


def test_probe_model_meta_pure_python_and_cached_per_path():
    from backend.engine.meta import probe_model_meta
    ssh = _FakeSsh('META {"num_hidden_layers": 64}')
    out = asyncio.run(probe_model_meta(ssh, "/root/models/Qwen"))
    assert out == {"n_layers": 64}
    assert ssh.cmd.startswith("python3 -c ")           # 纯 python3，监控机免安装
    assert "/root/models/Qwen" in ssh.cmd
    assert asyncio.run(probe_model_meta(_FakeSsh(None), "/x")) is None


def test_slow_cycle_attaches_meta_once_per_path():
    models = (True, 200, {"object": "list",
                          "data": [{"id": "q", "root": "/root/models/q",
                                    "max_model_len": 262144}]})
    e = _engine(FakeHttp(models=models))
    ssh = _FakeSsh('META {"num_hidden_layers": 48, "dir_bytes": 14000000000}')
    e.ssh = ssh
    asyncio.run(e._slow_cycle())
    m = e.state["model"]
    assert m["n_layers"] == 48 and m["file_size"] == 14000000000
    n = len(ssh.cmd or "")
    asyncio.run(e._slow_cycle())
    assert ssh.cmd and len(ssh.cmd) == n               # 第二次不再重新探针（按 path 缓存）


# ---------------------------------------------------------------- prefill 有效口径
METRICS_C1 = """\
vllm:num_requests_running 1
vllm:prompt_tokens_total 2000
vllm:prompt_tokens_cached_total 1500
vllm:generation_tokens_total 300
vllm:prefix_cache_queries_total 2000
vllm:prefix_cache_hits_total 1500
"""
METRICS_C2 = """\
vllm:num_requests_running 1
vllm:prompt_tokens_total 14000
vllm:prompt_tokens_cached_total 12000
vllm:generation_tokens_total 900
vllm:prefix_cache_queries_total 14000
vllm:prefix_cache_hits_total 12000
"""
METRICS_OLDPC1 = """\
vllm:num_requests_running 1
vllm:prompt_tokens_total 2000
vllm:generation_tokens_total 300
vllm:prefix_cache_queries_total 2000
vllm:prefix_cache_hits_total 1500
"""
METRICS_OLDPC2 = """\
vllm:num_requests_running 1
vllm:prompt_tokens_total 14000
vllm:generation_tokens_total 900
vllm:prefix_cache_queries_total 14000
vllm:prefix_cache_hits_total 12000
"""


def test_prompt_speed_excludes_cached_tokens():
    """cached 直给版本：prefill=Δ(prompt−cached)。2080ai 实况 9.34M 里 8.44M 是命中，
    不减则 13k 假峰；减后 1500/13=115.4。"""
    e = _engine()
    e._apply_metrics(parse(METRICS_C1), 100.0)
    assert e._resolved["prompt_cached"] == "vllm:prompt_tokens_cached_total"
    e._apply_metrics(parse(METRICS_C2), 135.0)
    assert e.state["prompt_speed_tps"] == 42.86    # (14000-12000)-(2000-1500) = 1500 / 35s


def test_prompt_speed_fallback_pc_hits():
    """旧版无 prompt_tokens_cached_total：退 prefix_cache_hits_total 作减项（同义近似）。"""
    e = _engine()
    e._apply_metrics(parse(METRICS_OLDPC1), 100.0)
    assert e._resolved["prompt_cached"] == "vllm:prefix_cache_hits_total"
    e._apply_metrics(parse(METRICS_OLDPC2), 135.0)
    assert e.state["prompt_speed_tps"] == 42.86


def test_prompt_speed_all_cached_is_zero():
    """整段 prompt 全缓存命中：有效 prefill=0，不吹峰值。"""
    e = _engine()
    e._apply_metrics(parse(METRICS_C1), 100.0)
    m2 = METRICS_C2.replace("vllm:prompt_tokens_cached_total 12000",
                            "vllm:prompt_tokens_cached_total 13500")  # eff 保持 500
    e._apply_metrics(parse(m2), 135.0)
    assert e.state["prompt_speed_tps"] == 0.0


# ------------------------------------------------- by_source local_compute 直读（二十一批续）
METRICS_SRC1 = """\
vllm:num_requests_running 1
vllm:prompt_tokens_total 2000
vllm:prompt_tokens_cached_total 1500
vllm:prompt_tokens_by_source_total{source="local_compute"} 500
vllm:prompt_tokens_by_source_total{source="local_cache_hit"} 1500
vllm:generation_tokens_total 300
"""
METRICS_SRC_INFLIGHT = """\
vllm:num_requests_running 1
vllm:prompt_tokens_total 64000
vllm:prompt_tokens_cached_total 1500
vllm:prompt_tokens_by_source_total{source="local_compute"} 500
vllm:prompt_tokens_by_source_total{source="local_cache_hit"} 1500
vllm:generation_tokens_total 300
"""
METRICS_SRC_DONE = """\
vllm:num_requests_running 1
vllm:prompt_tokens_total 64000
vllm:prompt_tokens_cached_total 59000
vllm:prompt_tokens_by_source_total{source="local_compute"} 3000
vllm:prompt_tokens_by_source_total{source="local_cache_hit"} 59000
vllm:generation_tokens_total 300
"""


def test_prompt_speed_by_source_survives_inflight_burst():
    """实锤场景（2080ai 11:51:17）：62k prompt 在飞，total 入账而 cached/compute
    未入账——旧口径 total−cached 出 7.5k 假峰；local_compute 直读不动=0，
    请求完成后按真计算量 2500/13s=192.31 入账。"""
    e = _engine()
    e._apply_metrics(parse(METRICS_SRC1), 100.0)
    e._apply_metrics(parse(METRICS_SRC_INFLIGHT), 105.0)
    assert e.state["prompt_speed_tps"] == 0.0     # 窗仅 5s(<8s)不更新；compute 本来也没动
    e._apply_metrics(parse(METRICS_SRC_DONE), 135.0)
    assert e.state["prompt_speed_tps"] == 71.43   # (3000-500)/(135-100) 30s 长窗
