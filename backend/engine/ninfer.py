"""NInfer 引擎适配器（P4）。

接口面 2026-10-09 在 tvai.lan:8080 实抓验证（此前为文档推导，指标名全错）：
- GET /health   → 200 {"status":"ok"}：在线判据（无 version 字段）
- GET /metrics  → Prometheus，**冒号命名空间**：同时暴露 llama.cpp 兼容族 llamacpp:
                  与 NInfer 自有族 ninfer:（实测 20 个指标，无 label）
- GET /v1/models→ 模型清单（id / max_model_len / context_window / meta.n_params / status.value）
- 鉴权：Authorization: Bearer <api-key>；无 key 时 /v1/models 与 /metrics 均 401

速度口径（关键，NInfer 的计数器分两种递增方式）：
- **按请求完成才递增**：llamacpp:tokens_predicted_total、llamacpp:prompt_tokens_total、
  ninfer:draft_tokens_total、ninfer:draft_accepted_tokens_total（HELP 明说 "for completed requests"）
- **每轮连续递增**：llamacpp:n_decode_total
所以按 1s 窗口对「完成型」计数器差分，会在请求结束瞬间突刺、其余时刻恒 0（实测如此）。
正确做法是用引擎自己的吞吐定义 —— **tokens / 计算秒**：
  生成 = Δllamacpp:tokens_predicted_total / Δllamacpp:tokens_predicted_seconds_total
  预填充 = Δllamacpp:prompt_tokens_total / Δllamacpp:prompt_seconds_total
两者同属「已完成请求」口径，只有同一批完成才可比；窗口内没有新完成请求时，
退回引擎自报的平均吞吐 gauge（llamacpp:predicted_tokens_seconds / prompt_tokens_seconds），
而不是写 0。tvai 实测自洽：403397/3259.28 = 123.77 = predicted_tokens_seconds，
1395450/984.76 = 1417.04 = prompt_tokens_seconds。
差分走 prom.counter_delta()，检测到回退就重置基线，绝不出现负速度或假峰值。

采集骨架复用 engine/httpbase.PollRunner（fast/slow 双循环 + 退避 + 单周期异常隔离），
不再像 sglang 那样自带一套循环。兼容 Python 3.9。
"""
import logging
import time
from typing import Any, Dict, Optional, Tuple

from .base import EngineAdapter
from .httpbase import EngineHttp, PollRunner
from .prom import counter_delta, gauge, parse
from .spec import get_spec

log = logging.getLogger("llmlens.engine.ninfer")

# /metrics 指标名：2026-10-09 tvai.lan:8080 实抓（llamacpp: 兼容族 + ninfer: 自有族）
M_RUNNING = "llamacpp:requests_processing"        # 持有执行道的请求
M_WAITING = "llamacpp:requests_deferred"          # 等待准入的请求
M_DECODE_ROUNDS = "llamacpp:n_decode_total"       # decode 轮数（持续递增）
M_PROMPT_TOK = "llamacpp:prompt_tokens_total"     # prefill 实际评估的 prompt token
M_PRED_TOTAL = "llamacpp:tokens_predicted_total"  # 仅已完成请求，只作兜底
M_PRED_TIME = "llamacpp:tokens_predicted_seconds_total"   # 已完成请求的 decode 耗时
M_PROMPT_TIME = "llamacpp:prompt_seconds_total"           # 已完成请求的 prefill 耗时
G_GEN = "llamacpp:predicted_tokens_seconds"     # 引擎自报平均生成吞吐（tokens/计算秒）
G_PROMPT = "llamacpp:prompt_tokens_seconds"     # 引擎自报平均预填充吞吐
M_DRAFT = "ninfer:draft_tokens_total"             # 投机 draft 提议数
M_ACCEPT = "ninfer:draft_accepted_tokens_total"   # 投机被接受数
M_KV_TOKENS = "llamacpp:kv_cache_tokens"          # KV 池已占用 token 数
M_KV_RATIO = "llamacpp:kv_cache_usage_ratio"      # 占用比例，1 = 满
# 无对应指标：prefilling / paused（保持 None，前端按能力渲染）；
# 上下文上限取 /v1/models 的 max_model_len，不在 /metrics 里。


class NinferEngine(EngineAdapter):
    type_name = "ninfer"
    display_name = "NInfer"

    def __init__(self, cfg, events, ssh, ring):
        super().__init__(cfg, events, ssh, ring)
        ecfg = cfg.engine
        self._http = EngineHttp(ecfg.host, ecfg.port, timeout=ecfg.timeout,
                                api_key=ecfg.api_key)
        self._runner = PollRunner(self._fast_cycle, self._slow_cycle,
                                  fast_interval=ecfg.interval,
                                  slow_interval=ecfg.slow_interval,
                                  label=cfg.id)
        self.state: Dict[str, Any] = {
            "online": False,
            "model": {},
            "gen_speed_tps": 0.0,
            "prompt_speed_tps": 0.0,
            "requests": {"running": None, "waiting": None,
                         "prefilling": None, "paused": None},
            "kv": {"used": None, "total": None, "pct": None, "remaining": None,
                   "unit": "tokens"},
            "speculative": {"rounds": None, "draft_tokens": None, "accepted_tokens": None,
                            "accept_rate": None, "accept_length": None},
            "server": {},
        }
        # 计数器基线（重启归零 → counter_delta 返回 None → 这里清空基线）
        self._counters: Dict[str, float] = {}
        self._model_name: str = ""

    # ------------------------------------------------------------------
    @property
    def online(self) -> bool:
        return bool(self.state["online"])

    async def start(self) -> None:
        ecfg = self.cfg.engine
        log.info("[%s] NinferEngine 启动 %s:%s（%.1fs / 慢 %.1fs）",
                 self.cfg.id, ecfg.host, ecfg.port, ecfg.interval, ecfg.slow_interval)
        await self._runner.start()

    async def stop(self) -> None:
        await self._runner.stop()
        await self._http.close()

    # ------------------------------------------------------------------
    async def _fast_cycle(self) -> None:
        now = time.time()
        probe = get_spec(self.type_name).probe
        ok, status, data = await self._http.get(probe.path)
        online = bool(ok) and status == probe.ok_status
        if online and probe.json_field:
            online = str((data or {}).get(probe.json_field)) == str(probe.json_equals)

        _, text = await self._http.get_text("/metrics")
        metrics = parse(text) if text else {}
        if metrics:
            online = True
            self._apply_metrics(metrics)

        if online != self.state["online"]:
            self.events.set_engine_online(now, online, self._model_name,
                                         engine_name=self.display_name)
            self.state["online"] = online
        if not online:
            self._counters = {}

    def _apply_metrics(self, metrics: Dict[str, Any]) -> None:
        st = self.state

        req = st["requests"]
        for key, name in (("running", M_RUNNING), ("waiting", M_WAITING)):
            v = gauge(metrics, name)
            req[key] = int(v) if v is not None else None
        # NInfer 不暴露 prefilling / paused：保持 None，前端按能力渲染

        # KV：kv_cache_tokens 是已占用 token 数，usage_ratio 是占用比例（1 = 满）。
        # 没有独立容量指标，故 容量 = used / ratio；ratio=0 时容量未知，不猜。
        kv = st["kv"]
        used = gauge(metrics, M_KV_TOKENS)
        ratio = gauge(metrics, M_KV_RATIO)
        if used is not None:
            kv["used"] = int(used)
        if ratio is not None:
            kv["pct"] = round(ratio * 100.0, 1)
            if used is not None and ratio > 0:
                kv["total"] = int(round(used / ratio))
        if kv["used"] is not None and kv["total"]:
            kv["remaining"] = max(0, kv["total"] - kv["used"])

        # 投机解码：draft 提议数 / 被接受数 / decode 轮数
        spec = st["speculative"]
        rounds = gauge(metrics, M_DECODE_ROUNDS)
        draft = gauge(metrics, M_DRAFT)
        accept = gauge(metrics, M_ACCEPT)
        if rounds is not None:
            spec["rounds"] = int(rounds)
        if draft is not None:
            spec["draft_tokens"] = int(draft)
        if accept is not None:
            spec["accepted_tokens"] = int(accept)

        # 速度：tokens / 计算秒（同口径才可比）；窗口内无新完成请求 → 退回引擎自报均值
        gen_rate = throughput_of(self._counters, metrics, M_PRED_TOTAL, M_PRED_TIME, G_GEN)
        prompt_rate = throughput_of(self._counters, metrics, M_PROMPT_TOK, M_PROMPT_TIME, G_PROMPT)
        if gen_rate is not None:
            st["gen_speed_tps"] = round(gen_rate, 2)
        if prompt_rate is not None:
            st["prompt_speed_tps"] = round(prompt_rate, 2)

        # 投机解码：draft/accepted 是「完成型」计数器，只在请求结束那一刻递增。
        # 窗口内没有请求完成时 Δdraft=0 必然带出 Δaccepted=0，窗口比值会把正在生效的 MTP
        # 说成「零接受」，因此没有完成证据（Δdraft=0）时一律退回累计比值。
        if draft is not None and accept is not None:
            d_draft = counter_delta(self._counters.get(M_DRAFT), draft)
            d_accept = counter_delta(self._counters.get(M_ACCEPT), accept)
            if d_draft and d_accept is not None:
                spec["accept_rate"] = round(d_accept / d_draft, 4)
            elif draft > 0:
                spec["accept_rate"] = round(accept / draft, 4)
            if rounds is not None:
                d_rounds = counter_delta(self._counters.get(M_DECODE_ROUNDS), rounds)
                if d_draft and d_rounds and d_accept is not None:
                    spec["accept_length"] = round(1.0 + d_accept / d_rounds, 2)
                elif rounds > 0:
                    spec["accept_length"] = round(1.0 + accept / rounds, 2)

        # 更新基线（仅在相关计数器可读时整体替换，避免半套基线）
        new_base = {}
        for name in (M_DECODE_ROUNDS, M_PROMPT_TOK, M_PROMPT_TIME, M_DRAFT, M_ACCEPT,
                     M_PRED_TOTAL, M_PRED_TIME):
            v = gauge(metrics, name)
            if v is not None:
                new_base[name] = v
        if new_base:
            self._counters = new_base

    async def _slow_cycle(self) -> None:
        ok, _, data = await self._http.get("/v1/models")
        if not ok or not isinstance(data, dict):
            return
        items = data.get("data") or []
        if not items or not isinstance(items[0], dict):
            return
        mid = str(items[0].get("id") or "")
        if not mid:
            return
        m = self.state["model"]
        m["name"] = mid
        path = items[0].get("path") or items[0].get("root") or ""
        if path:
            m["path"] = str(path)
        if items[0].get("max_model_len") is not None:
            m["max_model_len"] = int(items[0]["max_model_len"])
        if mid != self._model_name:
            self._model_name = mid
            self.events.set_model(time.time(), mid)

    # ------------------------------------------------------------------
    def speeds(self) -> Tuple[float, float, str]:
        return self.state["gen_speed_tps"], self.state["prompt_speed_tps"], "metrics"

    def ring_extras(self) -> Optional[Dict[str, float]]:
        spec = self.state["speculative"]
        out = {}
        if spec.get("accept_rate") is not None:
            # 时序列名必须是 history.ENGINE_SERIES 里的 mtp_acceptance；
            # 自造 accept_rate 会被 HistoryWriter 静默丢弃（列不存在）
            out["mtp_acceptance"] = spec["accept_rate"] * 100.0
        if spec.get("accept_length") is not None:
            out["accept_length"] = spec["accept_length"]
        return out or None

    def build_block(self, host_metrics: Dict[str, Any], gen: float,
                    prompt: float, source: str) -> Dict[str, Any]:
        st = self.state
        kv = dict(st["kv"])
        return {
            "type": self.type_name,
            "online": bool(st["online"]),
            "model": dict(st["model"]),
            "gen_speed_tps": round(gen, 2),
            "prompt_speed_tps": round(prompt, 2),
            "speed_source": source,
            "log": None,
            "slots": [],
            "ctx": kv,
            "kv": kv,
            "queue": dict(st["requests"]),
            "speculative": dict(st["speculative"]),
            "server": dict(st["server"]),
        }

    def portal_extra(self, block: Dict[str, Any]) -> Dict[str, Any]:
        q = block.get("queue") or {}
        if q.get("waiting") is None:
            return {}
        return {"queued": q["waiting"]}


def throughput_of(baseline: Dict[str, float], metrics: Dict[str, Any],
                  tok_name: str, time_name: str, gauge_name: str) -> Optional[float]:
    """吞吐 = Δtokens / Δ计算秒。

    分子分母必须同口径：NInfer 的 tokens_predicted_total / prompt_tokens_total 与
    对应的 *_seconds_total 都只统计**已完成请求**，只有同一批完成才可比。
    窗口内没有新完成的请求（Δ 为 0）时退回引擎自报的平均吞吐 gauge，而不是写 0 ——
    对完成型计数器做 1s 窗口差分，必然出现「大部分时刻为 0、完成瞬间突刺」的假象。
    """
    if baseline:
        d_tok = counter_delta(baseline.get(tok_name), gauge(metrics, tok_name))
        d_time = counter_delta(baseline.get(time_name), gauge(metrics, time_name))
        if d_tok and d_time:
            return d_tok / d_time
    return gauge(metrics, gauge_name)
