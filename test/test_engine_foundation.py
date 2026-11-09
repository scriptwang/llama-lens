"""P1 地基测试：引擎规格注册表 / 能力声明 / Prometheus 解析 / HTTP 骨架。

这些断言是"解耦"的可执行约束：能力矩阵写错、Prometheus 解析退化、退避逻辑失效，都在这里挡住。
兼容 Python 3.9。
"""
import asyncio

import pytest

from backend.engine import spec as spec_mod
from backend.engine import prom
from backend.engine.caps import (
    ALL_CAPS, CAP_CHAT_PROXY, CAP_CONTEXT, CAP_METRICS_SCRAPE, CAP_MODEL_INVENTORY,
    CAP_ONLINE, CAP_QUEUE, CAP_SLOTS, CAP_SPEED, CAP_SPECULATIVE, CAP_TASK_LOG, validate_caps,
)
from backend.engine.httpbase import (
    PollRunner, auth_headers, backoff_delay, base_url, is_permanent_status,
)
from backend.engine.spec import SPECS, SRC_JSON, default_port, get_spec, known_types


# ---------- 规格注册表 ----------

def test_known_types_covers_planned_engines():
    assert set(known_types()) >= {"llama_cpp", "sglang", "ninfer", "vllm", "strata"}


def test_get_spec_unknown_raises():
    with pytest.raises(ValueError):
        get_spec("nope")


def test_get_spec_case_insensitive():
    assert get_spec(" SGLang ").type == "sglang"


def test_default_ports_match_official_defaults():
    # llama-server 8080 / SGLang 30000 / NInfer 8080 / vLLM 8000 / Strata 8080
    assert default_port("llama_cpp") == 8080
    assert default_port("sglang") == 30000
    assert default_port("ninfer") == 8080
    assert default_port("vllm") == 8000
    assert default_port("strata") == 8080


def test_every_spec_caps_are_valid():
    for etype, s in SPECS.items():
        assert CAP_ONLINE in s.capabilities, etype
        assert s.probe.path.startswith("/"), etype
        assert s.display, etype


def test_probe_paths_are_engine_specific():
    assert get_spec("llama_cpp").probe.path == "/slots"
    assert get_spec("sglang").probe.path == "/v1/loads"
    assert get_spec("ninfer").probe.path == "/health"
    assert get_spec("vllm").probe.path == "/v1/models"
    # ninfer /health 有 JSON 判据（503 unavailable 不算在线）
    assert get_spec("ninfer").probe.json_field == "status"
    assert get_spec("ninfer").probe.json_equals == "ok"


def test_process_specs_no_hardcoded_llama_default():
    assert get_spec("ninfer").process.cmdline == "ninfer-serve"
    assert get_spec("sglang").process.cmdline == "sglang serve"
    assert get_spec("llama_cpp").process.comm == "llama-server"


# ---------- 能力矩阵 ----------

def test_capability_matrix_key_differences():
    llama = get_spec("llama_cpp").capabilities
    sglang = get_spec("sglang").capabilities
    ninfer = get_spec("ninfer").capabilities
    vllm = get_spec("vllm").capabilities
    strata = get_spec("strata").capabilities
    basalt = get_spec("basalt").capabilities

    assert CAP_SLOTS in llama and CAP_SLOTS not in sglang      # 只有 llama 有槽位明细
    assert CAP_TASK_LOG in llama and CAP_TASK_LOG not in sglang
    assert CAP_QUEUE in sglang and CAP_QUEUE in ninfer and CAP_QUEUE in vllm
    assert CAP_METRICS_SCRAPE in ninfer and CAP_METRICS_SCRAPE in vllm
    assert CAP_METRICS_SCRAPE not in llama and CAP_METRICS_SCRAPE not in sglang
    assert CAP_MODEL_INVENTORY in llama and CAP_MODEL_INVENTORY in ninfer
    assert CAP_MODEL_INVENTORY not in sglang and CAP_MODEL_INVENTORY not in vllm
    # 全部引擎都能做 OpenAI 兼容试玩
    for caps in (llama, sglang, ninfer, vllm, strata, basalt):
        assert CAP_CHAT_PROXY in caps
    # strata/basalt 的观测面 2026-11-09 在 2080ai 实抓确认（/metrics JSON + /slots）
    # → 速度/上下文/槽位/队列/投机都声明；任务级日志是 [server] key=value 行，
    #   无解析器 → 不声明 task_log；/metrics 是 JSON 不是 Prometheus → 不声明 metrics_scrape
    assert CAP_SPEED in strata and CAP_CONTEXT in strata
    assert CAP_SLOTS in strata and CAP_QUEUE in strata and CAP_SPECULATIVE in strata
    assert CAP_TASK_LOG not in strata and CAP_METRICS_SCRAPE not in strata
    assert basalt == strata
    assert get_spec("strata").metrics_source == SRC_JSON
    assert get_spec("strata").probe.path == "/health"      # 免 key 在线判据
    assert get_spec("strata").model_switchable is False    # pack+config，改 -m 不适用


def test_model_switch_only_where_safe():
    assert get_spec("llama_cpp").model_switchable is True
    assert get_spec("llama_cpp").model_arg_flags == ("-m", "--mmproj")
    # ninfer 制品启动时固定 GPU 驻留；sglang/vllm 走 HF 参数 → 都不做一键切换
    assert get_spec("ninfer").model_switchable is False


def test_validate_caps_rejects_unknown_and_missing_online():
    with pytest.raises(ValueError):
        validate_caps({CAP_ONLINE, "made_up"})
    with pytest.raises(ValueError):
        validate_caps({CAP_SPEED})
    assert validate_caps({CAP_ONLINE, CAP_SPEED}) == frozenset({CAP_ONLINE, CAP_SPEED})
    assert CAP_ONLINE in ALL_CAPS


# ---------- Prometheus 解析 ----------

NINFER_SAMPLE = """
# HELP ninfer_requests_running Requests currently running.
# TYPE ninfer_requests_running gauge
ninfer_requests_running 2
# TYPE ninfer_requests_waiting gauge
ninfer_requests_waiting 0
ninfer_requests_paused 1
ninfer_requests_prefilling 1
# TYPE ninfer_generation_tokens_total counter
ninfer_generation_tokens_total 123456
ninfer_prompt_tokens_total 987654
ninfer_spec_decode_rounds_total 400
ninfer_spec_decode_draft_tokens_total 1200
ninfer_spec_decode_accepted_tokens_total 780
ninfer_device_kv_used_pages 640
ninfer_device_kv_capacity_pages 2400
ninfer_max_context_tokens 240000
ninfer_time_to_first_token_seconds_sum 12.5
ninfer_time_to_first_token_seconds_count 50
ninfer_model_info{model="qwen3_8_27b_nvfp4",quant="nvfp4"} 1
ninfer_nan_thing nan
ninfer_bad_line notanumber
"""


def test_prom_parse_basic_gauges_and_counters():
    m = prom.parse(NINFER_SAMPLE)
    assert prom.gauge(m, "ninfer_requests_running") == 2
    assert prom.gauge(m, "ninfer_requests_waiting") == 0
    assert prom.gauge(m, "ninfer_generation_tokens_total") == 123456
    assert prom.gauge(m, "ninfer_device_kv_capacity_pages") == 2400
    assert prom.gauge(m, "ninfer_max_context_tokens") == 240000
    # nan 与非数值行静默跳过（上游格式变化不能炸采集）
    assert prom.gauge(m, "ninfer_nan_thing") is None
    assert "ninfer_bad_line" not in m


def test_prom_labels_and_multi_series_sum():
    m = prom.parse('x{rank="0"} 30\nx{rank="1"} 46\n')
    assert prom.gauge(m, "x") == 76                      # 多 rank 求和
    assert prom.gauge(m, "x", rank="1") == 46
    assert prom.gauge(m, "x", rank="9") is None


def test_prom_histogram_sum_count():
    m = prom.parse(NINFER_SAMPLE)
    s, c = prom.histogram_rate(m, "ninfer_time_to_first_token_seconds")
    assert s == 12.5 and c == 50


def test_prom_counter_reset_returns_none_not_negative():
    # 引擎重启后计数器归零：必须让调用方重置基线，而不是得到负速度
    assert prom.counter_delta(1000.0, 10.0) is None
    assert prom.counter_delta(10.0, 30.0) == 20.0
    assert prom.counter_delta(None, 30.0) is None
    assert prom.rate(100.0, 300.0, 2.0) == 100.0
    assert prom.rate(300.0, 100.0, 2.0) is None
    assert prom.rate(100.0, 200.0, 0.0) is None


# ---------- HTTP 骨架 ----------

def test_base_url_ipv6_literal():
    assert base_url("fe80::1", 8080) == "http://[fe80::1]:8080"
    assert base_url("10.0.0.11", 30000) == "http://10.0.0.11:30000"


def test_auth_headers_styles():
    assert auth_headers(None) == {}
    assert auth_headers("k") == {"Authorization": "Bearer k"}
    assert auth_headers("k", "x-api-key") == {"x-api-key": "k"}


def test_poll_runner_backoff_is_bounded_exponential():
    r = PollRunner(lambda: None, lambda: None, fast_interval=1.0, label="t")
    seq = []
    for _ in range(8):
        r._fails += 1
        seq.append(r.backoff())
    assert seq == [2, 4, 8, 16, 30, 30, 30, 30]
    r._fails = 0
    assert r.backoff() == 1.0


def test_backoff_delay_never_faster_than_interval():
    """退避只能拉长、不能缩短节奏：慢循环 interval 可大于 30s cap。

    2026-11-08 实测：SGLang 端口拒连时按 1s 猛撞 4.4 万次，等于把"重连"做成了
    DDoS 自己。修好后同一故障最多 30s 一次探测。
    """
    assert backoff_delay(1.0, 0) == 1.0
    assert backoff_delay(1.0, 1) == 2.0
    assert backoff_delay(1.0, 5) == 30.0      # 1*32 → 被 cap 30 夹住
    assert backoff_delay(1.0, 500) == 30.0    # 计数再大也不无限翻倍
    assert backoff_delay(20.0, 1) == 30.0     # 20*2=40 → cap 30
    assert backoff_delay(60.0, 3) == 60.0     # interval 60 > cap：保持 60，不加速
    assert backoff_delay(60.0, 0) == 60.0
    assert backoff_delay(1.0, 2, cap=10.0) == 4.0


def test_permanent_status_only_auth():
    """401/403 = 改配置才会好；5xx/连接错误 = 瞬态，需退避重试。"""
    assert is_permanent_status(401)
    assert is_permanent_status(403)
    assert not is_permanent_status(500)
    assert not is_permanent_status(404)
    assert not is_permanent_status(None)


def test_poll_runner_backs_off_on_false_and_keeps_loops_independent():
    """回调返回 False 也要退避；慢循环的成功不得清零快循环的退避计数。

    旧实现里两循环共用 _fails，30s 一次的慢循环成功会把快循环累积的退避打回
    1s，等于永远退不起来（2026-11-08 复查发现）。
    """
    async def fast():
        return False

    async def slow():
        return True

    async def main():
        r = PollRunner(fast, slow, fast_interval=0.01, slow_interval=5.0, label="t")
        await r.start()
        await asyncio.sleep(0.15)
        await r.stop()
        return r

    r = asyncio.run(main())
    assert r._fails >= 3          # False 被计为失败并累积
    assert r._fails_slow == 0     # 慢循环成功不受快循环牵连


def test_poll_runner_survives_raising_cycle():
    """单周期异常不得杀死采集任务（已验证的必要行为，回归保护）。"""
    calls = {"fast": 0}

    async def fast():
        calls["fast"] += 1
        raise RuntimeError("畸形响应")

    async def slow():
        return None

    async def main():
        r = PollRunner(fast, slow, fast_interval=0.01, slow_interval=1.0, label="t")
        await r.start()
        await asyncio.sleep(0.1)
        await r.stop()
        return r

    r = asyncio.run(main())
    assert calls["fast"] >= 3          # 异常后仍在继续跑
    assert not r._tasks                # stop 后不残留任务
    r2 = asyncio.run(main())           # 重复 start/stop 不报错、不串 loop
    assert not r2._tasks
