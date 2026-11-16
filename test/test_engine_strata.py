"""Strata / Basalt 适配器（/health 免 key 在线判据 + /metrics JSON + /slots /props 慢采）。

fixture 来自 **2026-11-09 2080ai.lan:8080 实抓**（Strata 0.1.58，unit strata-iq3-2p，
--parallel 2，256K）：
- /health（无 key）→ {"status":"ok","max_context":262144,"model":…,"api_key":true,"service":"strata"}
- /metrics（Bearer）→ JSON：engine / live / requests / totals（**不是 Prometheus 文本**）
- /slots → [{"id":0,"n_ctx":262144,"is_processing":false,"n_prompt_tokens":26324}]
锁死三条口径（都是真机上会算错的地方）：
1. 生成速度 = Δtotals.output_tokens / Δtotals.decode_ms（跨槽聚合），
   实测 1070 tok / 13360.6 ms = 80.09 ≈ 该请求自报 decode_tok_s 80.1。
2. 预填充速度只算**新读**的 token：prompt_tokens 含 reused（97.5% 命中），
   用 Δprompt_tokens/Δprompt_ms 会得到 26322 tok/s 的假速度；正解是
   本窗口完成请求的 Σprompt_read / Σprompt_ms = 1043/2.5626 = 407.01。
3. 空闲（live.state=idle 且窗口无完成）→ 速度写 0，不退回 tok_s_mean（累计平均永不衰减）。
兼容 Python 3.9。
"""
import asyncio
import copy
import types

from backend.engine.spec import SRC_JSON, get_spec
from backend.engine.strata import (
    BasaltEngine, StrataEngine, merge_slot_rows, slot_draft_totals, slot_held_tokens,
)

# 2026-11-09 2080ai /health 原样（免鉴权）
HEALTH_OK = (True, 200, {
    "status": "ok", "max_context": 262144,
    "model": "2080TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S",
    "images": True, "api_key": True, "image_generation": False,
    "loaded": True, "service": "strata",
})

MODELS_OK = {"object": "list", "data": [{
    "id": "2080TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S",
    "status": {"value": "loaded"},
    "meta": {"n_ctx": 262144},
    "architecture": {"input_modalities": ["text", "image"]},
}]}

PROPS_OK = {"total_slots": 2, "model_alias": "2080TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S",
            "model_path": "/share/AI/strata/data/packs/iq3_s",
            "default_generation_settings": {"n_ctx": 262144, "params": {"temp": 0.6}}}

SLOTS_OK = [{"id": 0, "n_ctx": 262144, "is_processing": False, "n_prompt_tokens": 26324},
            {"id": 1, "n_ctx": 262144, "is_processing": False, "n_prompt_tokens": 130602}]

# 空闲快照（原样，hardware/history 等无关块略去）
METRICS_IDLE = {
    "engine": {"model": "2080TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S", "max_context": 262144,
               "context": 262144, "version": "0.1.58", "kv": "int8", "drafting": "mtp",
               "spec": 6, "mtp_max": 4, "lookup": 3, "batch_slots": 2},
    "live": {"state": "idle", "queued": 0, "phase": None, "prompt_tokens": None,
             "generated": None, "tok_s": None, "tok_s_mean": None,
             "prefill_tok_s_mean": None, "parallel": 2, "running": 0,
             "slots": [{"slot": 0, "state": "idle", "held_tokens": 26324},
                       {"slot": 1, "state": "idle", "held_tokens": 130602}],
             "outside_slots": 0, "waiting": 0, "admitting": 0},
    "totals": {"since": 1794151715.3, "requests": 661, "prompt_tokens": 62490571,
               "reused": 61165863, "output_tokens": 251549, "prompt_ms": 1350572.8,
               "decode_ms": 3092953.6, "drafts_offered": 255886, "drafts_accepted": 161121},
    "requests": [{"id": "249622c2bfe0", "time": 1794200637.664, "duration_s": 15.9,
                  "finish": "stop", "prompt_tokens": 67453, "reused": 66410,
                  "output_tokens": 1070, "prompt_read": 1043, "prompt_ms": 2562.6,
                  "decode_ms": 13360.6, "decode_tok_s": 80.1, "hit_rate": 0.975,
                  "drafts_offered": 1125, "drafts_accepted": 641}],
}

# 同一台机器 2s 后的快照：一个槽在 decode、一个空闲；totals 前进一个请求的量
METRICS_BUSY = {
    "engine": dict(METRICS_IDLE["engine"]),
    "live": {"state": "generating", "queued": 3, "phase": "decode", "prompt_tokens": 67453,
             "generated": 900, "tok_s": 84.0, "tok_s_mean": 81.3,
             "prefill_tok_s_mean": None, "parallel": 2, "running": 1,
             "slots": [{"slot": 0, "state": "decoding", "prompt_tokens": 67453,
                        "generated": 900, "tok_s": 84.0},
                       {"slot": 1, "state": "idle", "held_tokens": 130602}],
             "outside_slots": 0, "waiting": 3, "admitting": 0},
    "totals": {"since": 1794151715.3, "requests": 662, "prompt_tokens": 62558024,
               "reused": 61232273, "output_tokens": 252619, "prompt_ms": 1353135.4,
               "decode_ms": 3106314.2, "drafts_offered": 257011, "drafts_accepted": 161762},
    "requests": [{"id": "b71c0d4e2a11", "time": 1794200651.900, "duration_s": 15.4,
                  "finish": "stop", "prompt_tokens": 67453, "reused": 66410,
                  "output_tokens": 1070, "prompt_read": 1043, "prompt_ms": 2562.6,
                  "decode_ms": 13360.6, "decode_tok_s": 80.1, "hit_rate": 0.975,
                  "drafts_offered": 1125, "drafts_accepted": 641}] + METRICS_IDLE["requests"],
}

# 正在读 prompt（尚未生成）：live.prefill_tok_s_mean 才有值
METRICS_READING = {
    "engine": dict(METRICS_IDLE["engine"]),
    "live": {"state": "reading", "queued": 0, "phase": "prefill", "prompt_tokens": 12000,
             "prompt_read": 8000, "prompt_total": 12000, "generated": None, "tok_s": None,
             "tok_s_mean": None, "prefill_tok_s_mean": 1180.5, "parallel": 2, "running": 1,
             "slots": [{"slot": 0, "state": "reading", "prompt_tokens": 12000,
                        "prompt_read": 8000, "generated": None, "tok_s": None},
                       {"slot": 1, "state": "idle", "held_tokens": 130602}],
             "outside_slots": 0, "waiting": 0, "admitting": 0},
    "totals": dict(METRICS_BUSY["totals"]),      # 与上轮相同 → 窗口内无完成请求
    "requests": list(METRICS_BUSY["requests"]),
}

# 2026-11-10 复核 0.1.58：live 里已经没有 slots / running / parallel，engine 里也没有
# batch_slots，槽位明细只有 /slots（30s 慢采）有。以下按当时真实键名录入。
METRICS_0158 = {
    "engine": {k: v for k, v in METRICS_IDLE["engine"].items() if k != "batch_slots"},
    "live": {"elapsed_s": 4.2, "generated": 120, "max_tokens": 4096, "phase": "decode",
             "prefill_tok_s_mean": None, "prompt_read": 107984, "prompt_tokens": 107984,
             "prompt_total": 107984, "queued": 0, "state": "generating", "tok_s": 95.6,
             "tok_s_mean": 92.4, "tok_s_window_s": 2.0},
    "totals": dict(METRICS_BUSY["totals"]),
    "requests": list(METRICS_BUSY["requests"]),
}
METRICS_0158_IDLE = {
    "engine": dict(METRICS_0158["engine"]),
    "live": {"elapsed_s": None, "generated": None, "max_tokens": None, "phase": None,
             "prefill_tok_s_mean": None, "prompt_read": None, "prompt_tokens": None,
             "prompt_total": None, "queued": 0, "state": "idle", "tok_s": None,
             "tok_s_mean": None, "tok_s_window_s": None},
    "totals": dict(METRICS_0158["totals"]),
    "requests": list(METRICS_0158["requests"]),
}
SLOTS_BUSY = [{"id": 0, "n_ctx": 262144, "is_processing": True, "n_prompt_tokens": 107984}]
# 空闲槽照样报 n_prompt_tokens：实测 state=idle 时仍是 126812，那是该槽驻留对话的 prompt
# 数（conversation_cache parked=2），与下方槽位明细显示的是同一个值
SLOTS_IDLE_STALE = [{"id": 0, "n_ctx": 262144, "is_processing": False, "n_prompt_tokens": 126812}]

# --- Basalt 0.3.0：2026-11-10 11:06–11:07 tvai.lan:8080 实抓（hardware/history 等无关块略去）
# 路由与 Strata 同源，返回却不同形：/metrics 没有 totals/conversation_cache，
# live.slots 是 {total,active,queue_depth} 汇总对象；/slots 反而多 ctx_used/state/drafts_*。
BASALT_HEALTH = (True, 200, {
    "status": "ok", "max_context": 262144,
    "model": "5070TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S",
    "images": True, "api_key": True, "loaded": True, "service": "basalt",
})
BASALT_ENGINE = {"model": "5070TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S", "max_context": 262144,
                 "version": "0.3.0", "context": 262144, "kv": "int8", "kv_resident": 0,
                 "spec": 4, "mtp_max": 4, "lookup": 3, "arena_mib": 48711}
SLOTS_BASALT_IDLE = [{"id": 0, "n_ctx": 262144, "is_processing": False, "state": "idle",
                      "api": None, "model": None, "tok_s": 0.0, "generated": 0,
                      "max_tokens": None, "prompt_tokens": 0, "prefill_done": 0,
                      "reused": None, "ttft_s": None, "draft_len": None,
                      "ctx_used": 80550, "drafts_offered": 832, "drafts_accepted": 619}]
SLOTS_BASALT_PREFILL = [dict(SLOTS_BASALT_IDLE[0], is_processing=True, state="prefill",
                             api="openai", max_tokens=32768, prompt_tokens=80618,
                             ctx_used=80618)]
METRICS_BASALT_IDLE = {
    "engine": dict(BASALT_ENGINE),
    "live": {"state": "idle", "load": None, "queued": 0,
             "slots": {"total": 1, "active": 0, "queue_depth": 0}, "queue": [],
             "prompt_tokens": None, "generated": None, "elapsed_s": None,
             "tok_s": None, "prefill_tok_s_mean": None},
    "requests": [], "models": [],
}
METRICS_BASALT_PREFILL = {
    "engine": dict(BASALT_ENGINE),
    "live": {"state": "reading", "load": None, "queued": 0,
             "slots": {"total": 1, "active": 1, "queue_depth": 0}, "queue": [],
             "prompt_tokens": 80618, "generated": 0, "elapsed_s": 0.2,
             "tok_s": None, "prefill_tok_s_mean": None},
    "requests": [], "models": [],
}


class FakeEvents:
    def __init__(self):
        self.calls = []

    def set_engine_online(self, ts, online, model_name="", engine_name=""):
        self.calls.append(("online", online, engine_name))

    def set_model(self, ts, name):
        self.calls.append(("model", name))


class FakeHttp:
    """按路径回放；记录被请求过的路径，用于断言不存在的端点不会被瞎调。"""

    def __init__(self, health=HEALTH_OK, metrics=None, models=None, props=None, slots=None):
        self.health = health
        self.metrics = metrics
        self.models = models
        self.props = props
        self.slots = slots
        self.paths = []
        self.closed = False

    async def get(self, path):
        self.paths.append(path)
        if path == "/health":
            return self.health
        if path == "/metrics" and self.metrics is not None:
            return True, 200, self.metrics
        if path == "/v1/models" and self.models is not None:
            return True, 200, self.models
        if path == "/props" and self.props is not None:
            return True, 200, self.props
        if path == "/slots" and self.slots is not None:
            return True, 200, self.slots
        return False, None, None

    async def close(self):
        self.closed = True


def _cfg(etype="strata", api_key="k"):
    eng = types.SimpleNamespace(type=etype, host="2080ai.lan", port=8080,
                                timeout=3.0, interval=1.0, slow_interval=30.0,
                                api_key=api_key)
    return types.SimpleNamespace(id="s1", engine=eng)


def _engine(http=None, etype="strata"):
    cls = BasaltEngine if etype == "basalt" else StrataEngine
    e = cls(_cfg(etype), FakeEvents(), None, None)
    if http is not None:
        e._http = http
    return e


# ---------------------------------------------------------------- 在线判据 / 规格
def test_spec_probe_is_key_free_health_and_json_metrics():
    spec = get_spec("strata")
    assert spec.probe.path == "/health"
    assert spec.probe.json_field == "status" and spec.probe.json_equals == "ok"
    assert spec.metrics_source == SRC_JSON          # /metrics 是 JSON，不是 Prometheus
    assert "slots" in spec.capabilities and "queue" in spec.capabilities
    assert "task_log" not in spec.capabilities      # 无 [server] 日志解析器 → 不声明
    assert get_spec("basalt").display == "Basalt"


def test_online_from_health_without_key_and_metrics_adds_detail():
    e = _engine(FakeHttp(health=HEALTH_OK, metrics=METRICS_IDLE))
    assert asyncio.run(e._fast_cycle()) is True
    assert e.online is True
    assert e.state["server"]["service"] == "strata"
    assert e.state["server"]["version"] == "0.1.58"
    assert e.state["model"]["name"] == "2080TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S"
    assert e.state["ctx"]["used"] == 26324 + 130602
    assert e.state["ctx"]["total"] == 262144
    assert e.state["ctx"]["pct"] == 59.9


def test_metrics_401_still_online_from_health():
    """没配 key 时 /metrics 401，但 /health 免 key → 仍判在线（只是细节缺失）。"""
    e = _engine(FakeHttp(health=HEALTH_OK))
    assert asyncio.run(e._fast_cycle()) is True
    assert e.state["gen_speed_tps"] == 0.0


def test_wrong_service_is_flagged_once_not_per_second():
    """主机配成 Strata 但实机跑 Basalt：/health.service 自证 → 只告警一次。"""
    http = FakeHttp(health=(True, 200, dict(HEALTH_OK[2], service="basalt")))
    e = _engine(http)
    for _ in range(5):
        asyncio.run(e._fast_cycle())
    assert "svc" in e._warned
    assert len([c for c in e._warned if c == "svc"]) == 1


def test_missing_api_key_is_warned_once():
    e = _engine(FakeHttp(health=HEALTH_OK), )
    e.cfg.engine.api_key = None
    asyncio.run(e._fast_cycle())
    assert "key" in e._warned


# ---------------------------------------------------------------- 速度口径
def test_gen_speed_is_aggregated_totals_window():
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)          # 首轮只建基线
    e._apply_metrics(METRICS_BUSY, 2.0)
    # Δoutput 1070 / Δdecode_ms 13360.6 → 80.09（与该请求 decode_tok_s 80.1 一致）
    assert e.state["gen_speed_tps"] == 80.09


def test_prompt_speed_counts_only_newly_read_tokens():
    """prompt_tokens 含 reused（97.5% 命中）→ 用 prompt_read 才不自欺（407 而非 26322）。"""
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    e._apply_metrics(METRICS_BUSY, 2.0)
    assert e.state["prompt_speed_tps"] == 407.01        # 1043 / 2.5626 s
    # 若误用 Δprompt_tokens/Δprompt_ms 会得到 2.6 万 tok/s（2080Ti 不可能）→ 断言量级
    assert e.state["prompt_speed_tps"] < 1000


def test_reading_state_uses_engine_prefill_mean():
    e = _engine()
    e._apply_metrics(METRICS_BUSY, 0.0)
    e._apply_metrics(METRICS_READING, 2.0)      # 正在 prefill → 用引擎自报即时值
    assert e.state["prompt_speed_tps"] == 1180.5


def test_prompt_speed_aggregates_cold_prefill_request():
    """实抓证据（2026-11-09 13:20, 2080ai）：冷读 31795 tok / 19574.3 ms = 1624 tok/s。

    同一批数据里 hit_rate 96% 的请求只有 188 tok/s（prompt_ms 含 KV 恢复/排队），
    所以 prefill 必须跨请求聚合，而不是拿最后完成的那一条冒充当前速度。
    """
    busy = {
        "engine": dict(METRICS_IDLE["engine"]),
        "live": dict(METRICS_BUSY["live"]),
        "totals": dict(METRICS_BUSY["totals"]),
        "requests": [
            {"id": "f16f9a99f8bf", "time": 1794201423.986, "finish": "stop",
             "prompt_tokens": 48179, "reused": 16384, "prompt_read": 31795,
             "prompt_ms": 19574.3, "decode_ms": 3017.2, "decode_tok_s": 76.6,
             "hit_rate": 0.945},
            {"id": "4a8b388ce29f", "time": 1794201459.434, "finish": "stop",
             "prompt_tokens": 50218, "reused": 50179, "prompt_read": 39,
             "prompt_ms": 315.4, "decode_ms": 2753.8, "decode_tok_s": 75.9,
             "hit_rate": 0.96},
        ],
    }
    e = _engine()
    e._apply_metrics(busy, 0.0)
    # (31795 + 39) / ((19574.3 + 315.4)/1000) = 1600.53
    assert e.state["prompt_speed_tps"] == 1600.53
    # 单独看那条命中请求只有 123.7 tok/s → 聚合值必须远高于它，否则等于没跨请求
    assert e.state["prompt_speed_tps"] > 1000


def test_prompt_speed_window_drops_stale_requests():
    """超出 _PREFILL_WINDOW_S 的旧请求不能留在窗口里，否则 prefill 数字永远不衰减。"""
    from backend.engine.strata import _PREFILL_WINDOW_S
    base = copy.deepcopy(METRICS_BUSY)
    base["requests"][0]["time"] -= (_PREFILL_WINDOW_S + 30.0)   # 旧到窗口外
    e = _engine()
    e._apply_metrics(base, 0.0)
    assert e.state["prompt_speed_tps"] == 407.01                 # 只剩最近那条


def test_idle_reports_zero_not_lifetime_mean():
    e = _engine()
    e._apply_metrics(METRICS_BUSY, 0.0)         # 先建基线（busy）
    e._apply_metrics(METRICS_IDLE, 2.0)         # 排空且窗口无完成
    assert e.state["gen_speed_tps"] == 0.0
    assert e.state["prompt_speed_tps"] == 0.0


def test_counter_reset_never_yields_negative_speed():
    e = _engine()
    e._apply_metrics(METRICS_BUSY, 0.0)
    e._apply_metrics(METRICS_IDLE, 2.0)         # totals 倒退 = 引擎重启
    assert e.state["gen_speed_tps"] >= 0.0
    assert e.state["prompt_speed_tps"] >= 0.0
    e._apply_metrics(METRICS_BUSY, 4.0)         # 基线重建 → 又能算
    assert e.state["gen_speed_tps"] == 80.09


# ---------------------------------------------------------------- 队列 / 上下文 / 投机
def test_queue_and_slots_from_live_block():
    e = _engine()
    e._apply_metrics(METRICS_BUSY, 0.0)
    q = e.state["requests"]
    assert q["running"] == 1 and q["waiting"] == 3
    assert q["max_running"] == 2                 # live.parallel
    assert q["prefilling"] == 0                  # 没有 reading 槽
    by_id = {s["id"]: s for s in e.state["slots"]}
    assert by_id[0]["is_processing"] is True
    assert by_id[0]["ctx_used"] == 67453 + 900   # 忙槽无 held_tokens → prompt+generated
    assert by_id[1]["ctx_used"] == 130602
    assert by_id[0]["gen_speed_tps"] == 84.0


def test_ctx_does_not_drop_when_a_slot_goes_busy():
    """空闲 156926 → 该槽开跑：占用不能掉到只剩另一空闲槽。"""
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    idle_used = e.state["ctx"]["used"]
    e._apply_metrics(METRICS_BUSY, 2.0)
    assert e.state["ctx"]["used"] > idle_used


def test_0158_metrics_without_live_slots_backfills_from_slow_slots():
    """0.1.58 的 /metrics 不给槽位汇总 → 用 /slots + live 聚合补上，别再显示「—」。"""
    http = FakeHttp(health=HEALTH_OK, metrics=METRICS_0158, slots=SLOTS_BUSY)
    e = _engine(http)
    asyncio.run(e._fast_cycle())
    assert e.state["ctx"]["used"] is None          # /slots 还没采到，此时确实不知道
    asyncio.run(e._slow_cycle())
    asyncio.run(e._fast_cycle())                   # 稳态：快采带 live 聚合
    ctx = e.state["ctx"]
    assert ctx["used"] == 107984 + 120             # live.prompt_total + generated（含已生成）
    assert ctx["total"] == 262144
    assert ctx["pct"] == 41.2
    assert ctx["remaining"] == 154040
    assert e.state["requests"]["running"] == 1
    assert e.state["requests"]["prefilling"] is None   # /slots 无 state 字段 → 不猜
    blk = e.snapshot_block({}, 95.6, 0.0, "metrics")
    assert blk["kv"]["used"] == 108104                 # SglangStateCard 那张条也得有数
    assert blk["queue"]["running"] == 1


def test_idle_slot_reports_parked_conversation_not_blank():
    """空闲槽照样报 n_prompt_tokens：那是该槽驻留对话的 prompt 数（conversation_cache parked），
    下方槽位明细显示的就是它。顶栏留「—」会让人以为采集坏了。"""
    http = FakeHttp(health=HEALTH_OK, metrics=METRICS_0158_IDLE, slots=SLOTS_IDLE_STALE)
    e = _engine(http)
    asyncio.run(e._fast_cycle())
    asyncio.run(e._slow_cycle())
    ctx = e.state["ctx"]
    assert ctx["used"] == 126812
    assert ctx["pct"] == 48.4
    assert ctx["remaining"] == 135332
    assert e.state["requests"]["running"] == 0       # 空闲：没有活跃槽，但驻留照报


def test_zero_live_aggregate_does_not_erase_parked_context():
    """空闲时 live.prompt_total 实测是 None；万一引擎改成报 0，也不能把槽位里驻留的
    对话抹成 0%——顶栏必须和下方槽位明细同一个数，否则又是「有数却显示没有」。"""
    metrics = dict(METRICS_0158_IDLE)
    metrics["live"] = dict(METRICS_0158_IDLE["live"], prompt_total=0, prompt_tokens=0)
    http = FakeHttp(health=HEALTH_OK, metrics=metrics, slots=SLOTS_IDLE_STALE)
    e = _engine(http)
    asyncio.run(e._slow_cycle())
    asyncio.run(e._fast_cycle())
    assert e.state["ctx"]["used"] == 126812
    assert e.state["ctx"]["pct"] == 48.4


def test_backfilled_values_follow_slots_instead_of_freezing():
    """兜底值每轮重算：第一版用 `is None` 守卫，空闲时写死的 running=0 会永久冻结，
    槽位开跑后「运行中」还是 0。"""
    http = FakeHttp(health=HEALTH_OK, metrics=METRICS_0158_IDLE, slots=SLOTS_IDLE_STALE)
    e = _engine(http)
    asyncio.run(e._fast_cycle())
    asyncio.run(e._slow_cycle())
    assert e.state["requests"]["running"] == 0

    http.metrics = METRICS_0158                 # 引擎开跑（/slots 只有慢采会更新，30s 一次）
    http.slots = SLOTS_BUSY
    asyncio.run(e._fast_cycle())
    assert e.state["requests"]["running"] == 0  # 槽位表还是上一轮的慢采结果
    asyncio.run(e._slow_cycle())
    asyncio.run(e._fast_cycle())
    assert e.state["requests"]["running"] == 1
    assert e.state["ctx"]["used"] == 107984 + 120

    http.metrics = METRICS_0158_IDLE            # 又空了：占用退回驻留值，running 归 0
    http.slots = SLOTS_IDLE_STALE
    asyncio.run(e._slow_cycle())
    asyncio.run(e._fast_cycle())
    assert e.state["requests"]["running"] == 0
    assert e.state["ctx"]["used"] == 126812


def test_basalt_reports_ctx_from_slots_ctx_used():
    """Basalt 0.3.0 的 /slots 用 ctx_used 报占用（Strata 那边叫 n_prompt_tokens）。
    2026-11-10 的 bug：merge_slot_rows 的 /slots 侧只抄 n_ctx / n_prompt_tokens，
    ctx_used 直接被丢掉，于是它一边推理顶栏一边显示「上下文 —」。"""
    http = FakeHttp(health=BASALT_HEALTH, metrics=METRICS_BASALT_IDLE,
                    slots=SLOTS_BASALT_IDLE, props={"total_slots": 1})
    e = _engine(http, "basalt")
    asyncio.run(e._fast_cycle())
    asyncio.run(e._slow_cycle())
    ctx = e.state["ctx"]
    assert ctx["used"] == 80550
    assert ctx["pct"] == 30.7
    assert ctx["remaining"] == 181594
    row = e.state["slots"][0]
    # 槽位卡「上下文占用」那一行吃的是 ctx_used + ctx_pct，ctx_pct 只有 llama.cpp 侧在算，
    # 这里不补就会永远显示「—」（分子分母都是引擎自己给的，不算造数）
    assert row["ctx_used"] == 80550 and row["ctx_pct"] == 30.73
    assert row["n_prompt_tokens"] == 0          # Basalt 空闲时 prompt_tokens 就是 0，别外推


def test_basalt_prefill_state_gives_running_and_prefilling():
    """Basalt 的 live.slots 是 {total,active,queue_depth} 汇总（不是逐槽数组），
    逐槽 state 只在 /slots 有 → prefilling 必须从槽位状态退回计数，不能永远「—」。"""
    http = FakeHttp(health=BASALT_HEALTH, metrics=METRICS_BASALT_PREFILL,
                    slots=SLOTS_BASALT_PREFILL, props={"total_slots": 1})
    e = _engine(http, "basalt")
    asyncio.run(e._fast_cycle())
    asyncio.run(e._slow_cycle())
    asyncio.run(e._fast_cycle())
    q = e.state["requests"]
    assert q["running"] == 1
    assert q["prefilling"] == 1
    assert e.state["ctx"]["used"] == 80618      # live.prompt_tokens 与槽位 ctx_used 同源
    assert e.state["ctx"]["pct"] == 30.8


def test_basalt_mtp_is_on_and_must_not_display_as_unknown():
    """tvai 上 MTP 是开着的（engine.spec=4 / mtp_max=4，/slots 计数 832/619 还在涨），
    但 /metrics 没有 totals，接受率以前只能留 null → MTP 卡片显示「—」，
    等于把在跑的功能判了死刑。计数在 /slots 里，就去那儿取。"""
    http = FakeHttp(health=BASALT_HEALTH, metrics=METRICS_BASALT_IDLE,
                    slots=SLOTS_BASALT_IDLE, props={"total_slots": 1})
    e = _engine(http, "basalt")
    asyncio.run(e._fast_cycle())      # 填 spec_blk 的 num_draft_tokens / mtp_max
    asyncio.run(e._slow_cycle())      # /slots 的 drafts_* 在这里
    spec = e.state["speculative"]
    assert spec["draft_tokens"] == 832 and spec["accepted_tokens"] == 619
    assert spec["accept_rate"] == 0.744        # 619/832 累计口径（跨两次采样的窗口差分会假 >100%）
    assert spec["kind"] == "mtp"               # 前端按 kind==='mtp' 门控卡片与趋势图
    assert e.state["slots"][0]["speculative"] is True   # 槽位卡「投机解码」不再显示「—」
    asyncio.run(e._fast_cycle())              # 快采每秒重建槽行，标记必须在快采侧也补上
    assert e.state["slots"][0]["speculative"] is True
    assert e.state["speculative"]["accept_rate"] == 0.744
    rx = e.ring_extras()
    assert rx["mtp_acceptance"] == 0.744          # 趋势图有数据可画
    assert "req_running" in rx and "req_waiting" in rx   # 队列并发（十一批）


def test_slot_draft_totals_tells_mirrored_from_independent():
    """多槽时无法自证 drafts_* 是每槽独立还是引擎级镜像：两侧数值各自完全相同按镜像取一份
    （求和会翻倍、接受率假低一半），否则按各槽求和。单槽时两条路等价。"""
    assert slot_draft_totals([{"drafts_offered": 100, "drafts_accepted": 60},
                              {"drafts_offered": 100, "drafts_accepted": 60}]) == (100, 60)
    assert slot_draft_totals([{"drafts_offered": 100, "drafts_accepted": 60},
                              {"drafts_offered": 40, "drafts_accepted": 30}]) == (140, 90)
    assert slot_draft_totals([{"n_ctx": 262144}]) == (None, None)


def test_basalt_running_follows_live_summary_not_stale_slot_rows():
    """Basalt 的 live.slots 是 {total,active,queue_depth} 汇总（1s 一报），/slots 是 30s 慢采。
    短任务在两次慢采之间结束时，按 /slots 的 is_processing 数槽会谎报 running 最长 30 秒。"""
    http = FakeHttp(health=BASALT_HEALTH, metrics=METRICS_BASALT_PREFILL,
                    slots=SLOTS_BASALT_IDLE,          # 慢采快照还停在"空闲"
                    props={"total_slots": 1})
    e = _engine(http, "basalt")
    asyncio.run(e._fast_cycle())
    asyncio.run(e._slow_cycle())
    q = e.state["requests"]
    assert q["running"] == 1                 # live.slots.active，不是按旧槽行数出来的 0
    assert q["max_running"] == 1             # live.slots.total
    assert q["prefilling"] == 1              # live.state=reading（单槽 → 就是那个槽的状态）

    metrics = copy.deepcopy(METRICS_BASALT_PREFILL)
    metrics["live"] = dict(metrics["live"], state="decoding", queued=None,
                           slots={"total": 1, "active": 1, "queue_depth": 2})
    http.metrics = metrics
    asyncio.run(e._fast_cycle())
    assert q["prefilling"] == 0              # 已进入 decoding，不能被旧槽表钉在 prefill
    assert q["waiting"] == 2                 # queued 缺失 → 退 queue_depth


def test_strata_without_slot_state_keeps_prefilling_unknown():
    """Strata 0.1.58 的 /slots 没有 state → prefilling 保持 None，不能猜成 0。"""
    http = FakeHttp(health=HEALTH_OK, metrics=METRICS_0158_IDLE, slots=SLOTS_IDLE_STALE)
    e = _engine(http)
    asyncio.run(e._fast_cycle())
    asyncio.run(e._slow_cycle())
    asyncio.run(e._fast_cycle())
    assert e.state["requests"]["prefilling"] is None


def test_engine_reported_summary_is_never_overridden():
    """老形状（live 自带 slots/running）时兜底必须闭嘴，别把引擎自报值改掉。"""
    http = FakeHttp(health=HEALTH_OK, metrics=METRICS_BUSY,
                    slots=[{"id": 0, "n_ctx": 262144, "is_processing": False,
                            "n_prompt_tokens": 1}])
    e = _engine(http)
    asyncio.run(e._fast_cycle())
    assert e.state["requests"]["running"] == 1          # live.running，不是槽位计数
    assert e.state["ctx"]["used"] == 67453 + 900 + 130602


def test_speculative_accept_rate_window_then_cumulative():
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    e._apply_metrics(METRICS_BUSY, 2.0)
    spec = e.state["speculative"]
    assert spec["kind"] == "mtp"
    assert spec["accept_rate"] == round(641 / 1125, 4)     # 窗口：Δaccepted/Δoffered
    assert spec["draft_tokens"] == 257011
    e2 = _engine()
    e2._apply_metrics(METRICS_IDLE, 0.0)                   # 首轮无基线 → 累计比值
    assert e2.state["speculative"]["accept_rate"] == round(161121 / 255886, 4)


def test_cache_hit_rate_from_totals_window():
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    e._apply_metrics(METRICS_BUSY, 2.0)
    assert e.state["cache_hit_rate"] == round(66410 / 67453, 4)
    assert e.state["cache_hit_source"] == "counters"


def test_cache_hit_zero_reuse_stays_in_counters_tier():
    """这一轮 prompt 涨了但一次没复用：就是 0，不能跳去借累计值把面板刷好看。"""
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    busy = dict(METRICS_BUSY,
                totals=dict(METRICS_BUSY["totals"], reused=METRICS_IDLE["totals"]["reused"]))
    e._apply_metrics(busy, 2.0)
    assert e.state["cache_hit_rate"] == 0.0
    assert e.state["cache_hit_source"] == "counters"


def test_cache_hit_falls_back_to_requests_window_without_baseline():
    """首轮没有差分基线 → 用 requests[] 在时间窗内的 Σreused/Σprompt_tokens。"""
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    assert e.state["cache_hit_rate"] == round(66410 / 67453, 4)
    assert e.state["cache_hit_source"] == "requests"


def test_requests_window_anchors_at_the_newest_row():
    """窗口锚在最新一行的 time（引擎时钟），跨窗的旧请求不进分母。"""
    old = dict(METRICS_IDLE["requests"][0], time=1794200000.0,
               reused=9000, prompt_tokens=90000)      # 651s 前，出窗
    new = dict(METRICS_IDLE["requests"][0], time=1794200651.9,
               reused=50, prompt_tokens=100)
    e = _engine()
    e._apply_metrics(dict(METRICS_IDLE, requests=[old, new]), 0.0)
    assert e.state["cache_hit_rate"] == round(50 / 100, 4)
    assert e.state["cache_hit_source"] == "requests"


def test_idle_engine_keeps_last_requests_instead_of_clearing():
    """引擎空闲时窗口里剩的就是最近那几条旧请求：值仍然成立（所以前端标签是
    「近期请求」而不是「刚刚两分钟」）。锚引擎时钟而非采集端 now，才不会因为
    两边时钟差把命中率清成未知。"""
    old = dict(METRICS_IDLE["requests"][0], time=1794100000.0, reused=100, prompt_tokens=200)
    e = _engine()
    e._apply_metrics(dict(METRICS_IDLE, requests=[old]), 10 ** 9)   # 采集端时间比它晚一天
    assert e.state["cache_hit_rate"] == 0.5
    assert e.state["cache_hit_source"] == "requests"


def test_cache_hit_falls_back_to_cumulative_totals():
    """requests[] 里没有 reused 键（另一版自报口径）→ 退到 totals 累计值。"""
    rows = [{k: v for k, v in r.items() if k != "reused"} for r in METRICS_IDLE["requests"]]
    e = _engine()
    e._apply_metrics(dict(METRICS_IDLE, requests=rows), 0.0)
    assert e.state["cache_hit_rate"] == round(61165863 / 62490571, 4)
    assert e.state["cache_hit_source"] == "totals"


def test_cache_hit_falls_back_to_slots_api_for_basalt():
    """Basalt 0.3.0 的 /metrics 顶层没有 totals/conversation_cache：只剩 /slots 自报的比值。"""
    e = _engine(etype="basalt")
    e._slot_api = [dict(SLOTS_BASALT_PREFILL[0], reused=60000)]
    e._apply_metrics(METRICS_BASALT_IDLE, 0.0)
    assert e.state["cache_hit_rate"] == round(60000 / 80618, 4)
    assert e.state["cache_hit_source"] == "slots"


def test_cache_hit_unknown_when_engine_reports_no_cache_keys():
    """2026-11-11 复采 tvai：/slots 的 reused 至今是 null，四档全空 → 保持未知，不编数。"""
    e = _engine(etype="basalt")
    e._slot_api = [dict(SLOTS_BASALT_PREFILL[0])]      # reused: None
    e._apply_metrics(METRICS_BASALT_IDLE, 0.0)
    assert e.state["cache_hit_rate"] is None
    assert e.state["cache_hit_source"] is None


def test_cache_hit_does_not_keep_a_stale_number():
    """换引擎/换版本后键没了：清成未知，不能继续挂上一轮那个百分比。"""
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    e._apply_metrics(METRICS_BUSY, 2.0)
    assert e.state["cache_hit_rate"] is not None
    e._apply_metrics(METRICS_BASALT_IDLE, 3.0)
    assert e.state["cache_hit_rate"] is None
    assert e.state["cache_hit_source"] is None


def test_cache_hit_source_is_exported_in_the_engine_block():
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    e._apply_metrics(METRICS_BUSY, 2.0)
    block = e.build_block({}, 80.0, 1200.0, "engine")
    assert block["cache_hit_source"] == "counters"
    assert block["cache_hit_rate"] == round(66410 / 67453, 4)


def test_ring_extras_uses_mtp_acceptance_series_unscaled():
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    e._apply_metrics(METRICS_BUSY, 2.0)
    rx = e.ring_extras()
    assert rx["mtp_acceptance"] == round(641 / 1125, 4)
    # 队列并发序列（十一批）：METRICS_BUSY 的 running/waiting 原值入库
    assert rx.get("req_running") is not None and "req_waiting" in rx
    assert set(rx) <= {"mtp_acceptance", "req_running", "req_waiting", "cache_hit"}


# ---------------------------------------------------------------- 慢采 / 模型 / 槽位
def test_slow_cycle_fills_model_props_and_slots():
    http = FakeHttp(health=HEALTH_OK, metrics=METRICS_IDLE, models=MODELS_OK,
                    props=PROPS_OK, slots=SLOTS_OK)
    e = _engine(http)
    asyncio.run(e._fast_cycle())
    asyncio.run(e._slow_cycle())
    m = e.state["model"]
    assert m["max_model_len"] == 262144
    assert m["path"] == "/share/AI/strata/data/packs/iq3_s"
    assert m["modalities"] == ["text", "image"]
    assert ("model", "2080TI-Qwen3.8-Flash-Next GSQ-RCO IQ3_S") in e.events.calls
    assert "/v1/loads" not in http.paths and "/get_server_info" not in http.paths
    by_id = {s["id"]: s for s in e.state["slots"]}
    assert by_id[0]["n_ctx"] == 262144 and by_id[0]["n_prompt_tokens"] == 26324


def test_snapshot_block_shape_is_engine_agnostic():
    e = _engine()
    e._apply_metrics(METRICS_IDLE, 0.0)
    block = e.snapshot_block({}, 80.09, 407.0, "metrics")
    assert block["display"] == "Strata"
    assert block["ctx"]["kind"] == "ctx"
    assert block["queue"]["waiting"] == 0
    assert block["kv"]["used"] == block["ctx"]["used"]      # SglangStateCard 复用同一份
    assert block["speed_source"] == "metrics"
    assert e.portal_extra(block) == {"queued": 0}


def test_basalt_shares_implementation_and_display_name():
    e = _engine(FakeHttp(health=(True, 200, dict(HEALTH_OK[2], service="basalt")),
                         metrics=METRICS_IDLE), etype="basalt")
    assert asyncio.run(e._fast_cycle()) is True
    assert e.display_name == "Basalt"
    assert e.type_name == "basalt"
    assert "svc" not in e._warned                           # service 与类型一致 → 不该告警
    assert e.snapshot_block({}, 0.0, 0.0, "metrics")["display"] == "Basalt"


# ---------------------------------------------------------------- 纯函数
def test_slot_held_tokens_prefers_held_then_prompt_plus_generated():
    assert slot_held_tokens({"held_tokens": 5}) == 5
    assert slot_held_tokens({"prompt_tokens": 10, "generated": 2}) == 12
    assert slot_held_tokens({"state": "idle"}) is None


def test_merge_slot_rows_merges_fast_and_slow_views():
    rows = merge_slot_rows(METRICS_BUSY["live"]["slots"], SLOTS_OK)
    assert [r["id"] for r in rows] == [0, 1]
    assert rows[0]["n_ctx"] == 262144 and rows[0]["is_processing"] is True
    assert rows[1]["n_prompt_tokens"] == 130602 and rows[1]["is_processing"] is False


def test_merge_slot_rows_tolerates_missing_side():
    assert merge_slot_rows([], SLOTS_OK)[0]["n_ctx"] == 262144
    assert merge_slot_rows(METRICS_IDLE["live"]["slots"], [])[0]["ctx_used"] == 26324
