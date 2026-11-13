"""NInfer 引擎适配器（P4）。

接口面 2026-10-09 在 tvai.lan:8080 实抓验证（此前为文档推导，指标名全错）：
- GET /health   → 200 {"status":"ok"}：在线判据（无 version 字段）
- GET /metrics  → Prometheus，**冒号命名空间**：同时暴露 llama.cpp 兼容族 llamacpp:
                  与 NInfer 自有族 ninfer:（实测 20 个指标，无 label）
- GET /v1/models→ 模型清单（id / max_model_len / context_window / meta.n_params / status.value）
- GET /slots    → llama.cpp 兼容族逐槽数组（n_ctx / n_prompt_tokens，**无 n_decoded**；
                  2026-11-13 实抓。上下文会话口径由此而来，不是 kv gauge）
- 鉴权：Authorization: Bearer <api-key>；无 key 时 /v1/models、/metrics、/slots 均 401
        （仅 /health 免 key；2026-11-13 复测 /metrics 已不再免 key，旧笔记过期）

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
但 gauge 是**开机以来的累计平均值**（累计 tokens ÷ 累计计算秒），永不衰减：引擎空闲
（requests_processing / requests_deferred 均为 0 且窗口内无完成）时必须写 0，
否则历史平均会被当成当前速度长期显示（2026-10-09 空闲态实抓：processing=0 时
gauge 恒 120.92 = 479014/3961.52，GPU 0% / 14W / P8，面板却显示「正在 120.9 tok/s」）。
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

# 进程命令行里的容量/并发参数（llama_flags 的表是 llama 专属，ninfer 自有参数在此解析）。
# 用途：--max-concurrency 补队列分母（任务卡「0 / 2」）、--kv-capacity 给 KV 池精确容量
# （不再用 used/ratio 反推）。
_PROC_INT_FLAGS = ("max-concurrency", "kv-capacity", "max-context")


def parse_proc_flags(cmdline: str) -> Dict[str, int]:
    flags: Dict[str, int] = {}
    if not cmdline:
        return flags
    toks = cmdline.split()
    for i, tok in enumerate(toks):
        key = tok[2:] if tok.startswith("--") else ""
        if key in _PROC_INT_FLAGS and i + 1 < len(toks):
            try:
                flags[key] = int(toks[i + 1])
            except ValueError:
                pass
    return flags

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
M_REUSED = "ninfer:reused_prompt_tokens_total"    # 从上下文缓存恢复的 prompt token（未 prefill）
M_EXHAUSTED = "ninfer:context_cache_exhausted_requests_total"  # 缓存池放不下而失败的请求（准入伤害权威信号）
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
                   "unit": "tokens", "exhausted_delta": None},
            # 会话上下文口径（2026-11-13 实测定夺）：llamacpp:kv_cache_tokens 是
            # **池分配量**——准入即整池划拨，忙时恒 = 池容量（174080 / ratio 恒 1），
            # 拿它当「当前上下文占用」必然失真：用户 70k 会话被显示成「剩 0」。
            # 真占用在 /slots 逐槽 n_prompt_tokens（llama.cpp 兼容族，带 key 实抓）。
            "ctx": {"used": None, "total": None, "pct": None},
            "slots": [],
            "ctx_last_used": None,
            "cache_hit_rate": None,
            "cache_hit_source": None,      # counters（窗口差分）| totals（开机累计）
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
    async def _fast_cycle(self) -> bool:
        """返回本轮是否连通。False = 本周期失败，PollRunner 据此指数退避
        （引擎不在时 1s 一轮猛重试只会白撞，见 httpbase.backoff_delay）。"""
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

        # /slots：会话级上下文真占用 + 槽位视图（2026-11-13 带 key 实抓确认存在，
        # 此前 spec 未声明 CAP_SLOTS 一直没拉）。401/404 不炸，退回 None 不猜。
        ok_s, _, slots = await self._http.get("/slots")
        if ok_s and isinstance(slots, list):
            self._apply_slots(slots)
        else:
            self.state["slots"] = []
            self.state["ctx"] = {"used": None, "total": None, "pct": None}
            self.state["ctx_last_used"] = None  # /slots 失联：旧观测不可信，禁止 carry

        if online != self.state["online"]:
            self.events.set_engine_online(now, online, self._model_name,
                                         engine_name=self.display_name)
            self.state["online"] = online
        if not online:
            self._counters = {}
        return online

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

        # 缓存命中率：reused = 从上下文缓存恢复的 prompt token；prompt_tokens_total 的
        # HELP 明说 "reused prefix tokens are excluded" → reused + evaluated = prompt 总量。
        # 窗口差分优先，无新完成退回累计比值（与 accept_rate 同一模式）。
        # 有了命中率，「池子 97% 满」才可读：满 = 缓存热，不是资源告急。
        reused = gauge(metrics, M_REUSED)
        evaluated = gauge(metrics, M_PROMPT_TOK)
        if reused is not None and evaluated is not None:
            d_reused = counter_delta(self._counters.get(M_REUSED), reused)
            d_eval = counter_delta(self._counters.get(M_PROMPT_TOK), evaluated)
            if d_reused is not None and d_eval is not None and (d_reused + d_eval) > 0:
                st["cache_hit_rate"] = round(d_reused / (d_reused + d_eval), 4)
                st["cache_hit_source"] = "counters"
            elif reused + evaluated > 0:
                st["cache_hit_rate"] = round(reused / (reused + evaluated), 4)
                st["cache_hit_source"] = "totals"

        # KV 池准入压力的权威信号：缓存池放不下而失败的请求数。
        # 高水位本身不是伤害（缓存满属正常），该计数器递增才是真问题 → 交给 alerts。
        # delta = 本采集窗口增量（告警用）；total = 开机以来累计（面板「准入失败」展示用）。
        exh = gauge(metrics, M_EXHAUSTED)
        if exh is not None:
            d_exh = counter_delta(self._counters.get(M_EXHAUSTED), exh)
            kv["exhausted_delta"] = int(d_exh) if d_exh is not None else None
            kv["exhausted_total"] = int(exh)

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

        # 速度：tokens / 计算秒（同口径才可比）；窗口内无新完成请求 → 退回引擎自报均值；
        # 引擎空闲（队列两个 gauge 均为 0 且窗口无完成）→ 写 0，均值 gauge 永不衰减。
        # running/waiting 缺失（None）时不判空闲，维持 gauge 兜底（不猜）。
        idle = (req["running"] == 0 and req["waiting"] == 0)
        gen_rate = throughput_of(self._counters, metrics, M_PRED_TOTAL, M_PRED_TIME, G_GEN, idle=idle)
        prompt_rate = throughput_of(self._counters, metrics, M_PROMPT_TOK, M_PROMPT_TIME, G_PROMPT, idle=idle)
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
                     M_PRED_TOTAL, M_PRED_TIME, M_REUSED, M_EXHAUSTED):
            v = gauge(metrics, name)
            if v is not None:
                new_base[name] = v
        if new_base:
            self._counters = new_base

    def _apply_slots(self, slots: list) -> None:
        """llama.cpp 兼容族 /slots → 会话上下文 + 槽位视图（2026-11-13 tvai 实抓形制：
        {id, is_processing, n_ctx, n_prompt_tokens, n_prompt_tokens_cache, retained,
        session_digest, speculative, checkpoints}；**无 n_decoded**，故 used 只含
        prompt 侧，生成驻留部分该 gauge 不暴露——按缺数据处理，不用 decode 计数器猜）。
        聚合与 llama.cpp 适配器同口径：used = 各槽最大值，total = 各槽 n_ctx 最大值。"""
        out = []
        agg_used = None
        agg_total = 0
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            n_ctx = slot.get("n_ctx") or 0
            ctx_used = slot.get("n_prompt_tokens") or 0
            item = dict(slot)
            item["ctx_used"] = ctx_used
            item["ctx_pct"] = round(ctx_used / n_ctx * 100.0, 2) if n_ctx else None
            item["speculative"] = bool(slot.get("speculative"))
            out.append(item)
            if agg_used is None or ctx_used > agg_used:
                agg_used = ctx_used
            if n_ctx > agg_total:
                agg_total = n_ctx
        # 请求边界的会话瞬零（2026-11-13 三连实抓 17:02:18/17:02:32/17:03:55：
        # /slots 在两请求提交点瞬间报 is_processing=False、n_prompt_tokens=0，≤1s 内
        # 换上新 prompt；KV 池 gauge 全程满额划拨从未释放）。照录 0 会在趋势图画出
        # 假悬崖、顶栏数字闪零。池仍划拨（kv.used>0，与 /slots 同拍采集）时以最近
        # 一次观测值为准；池真正释放（空闲窗口 kv.used=0）照实归 0——那才是真零。
        if agg_used == 0 and self.state["kv"].get("used") and self.state.get("ctx_last_used"):
            agg_used = self.state["ctx_last_used"]
        elif agg_used:
            self.state["ctx_last_used"] = agg_used
        else:
            self.state["ctx_last_used"] = None
        self.state["slots"] = out
        self.state["ctx"] = {
            "used": agg_used,
            "total": agg_total or None,
            "pct": round(agg_used / agg_total * 100.0, 1)
                   if (agg_used is not None and agg_total) else None,
        }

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
            # 自造 accept_rate 会被 HistoryWriter 静默丢弃（列不存在）。
            # 序列口径是 0–1 比值（llama 经 log_poller 写入的也是比值；前端 spark/
            # 趋势图统一 ×100），这里不得再 ×100，否则 58% 会显示成 5828%。
            out["mtp_acceptance"] = spec["accept_rate"]
        if spec.get("accept_length") is not None:
            out["accept_length"] = spec["accept_length"]
        return out or None

    def build_block(self, host_metrics: Dict[str, Any], gen: float,
                    prompt: float, source: str) -> Dict[str, Any]:
        st = self.state
        kv = dict(st["kv"])
        queue = dict(st["requests"])
        # 进程命令行参数补充（SSH 采集的 process.cmdline；参数表按 cmdline 串缓存）：
        # --max-concurrency → 队列分母（任务卡「0 / 2」）；--kv-capacity → 池精确容量
        # （优先于 used/ratio 反推，ratio 精度有限且空闲驻留时反推误差大）。
        cmdline = ((host_metrics or {}).get("process") or {}).get("cmdline") or ""
        if cmdline and cmdline != getattr(self, "_cmdline_raw", ""):
            self._cmdline_raw = cmdline
            self._proc_flags = parse_proc_flags(cmdline)
        pf = getattr(self, "_proc_flags", {})
        if pf.get("max-concurrency") is not None and queue.get("max_running") is None:
            queue["max_running"] = pf["max-concurrency"]
        if pf.get("kv-capacity") and kv.get("total") != pf["kv-capacity"]:
            kv["total"] = pf["kv-capacity"]
            if kv.get("used") is not None:
                kv["pct"] = round(kv["used"] / pf["kv-capacity"] * 100.0, 1)
                kv["remaining"] = max(0, pf["kv-capacity"] - kv["used"])
        return {
            "type": self.type_name,
            "online": bool(st["online"]),
            "model": dict(st["model"]),
            "gen_speed_tps": round(gen, 2),
            "prompt_speed_tps": round(prompt, 2),
            "speed_source": source,
            "log": None,
            "slots": list(st["slots"]),
            "ctx": dict(st["ctx"]),
            "kv": kv,
            "cache_hit_rate": st.get("cache_hit_rate"),
            "cache_hit_source": st.get("cache_hit_source"),
            "queue": queue,
            "speculative": dict(st["speculative"]),
            "server": dict(st["server"]),
        }

    def portal_extra(self, block: Dict[str, Any]) -> Dict[str, Any]:
        q = block.get("queue") or {}
        if q.get("waiting") is None:
            return {}
        return {"queued": q["waiting"]}


def throughput_of(baseline: Dict[str, float], metrics: Dict[str, Any],
                  tok_name: str, time_name: str, gauge_name: str,
                  idle: bool = False) -> Optional[float]:
    """吞吐 = Δtokens / Δ计算秒。

    分子分母必须同口径：NInfer 的 tokens_predicted_total / prompt_tokens_total 与
    对应的 *_seconds_total 都只统计**已完成请求**，只有同一批完成才可比。
    窗口内没有新完成的请求（Δ 为 0）时退回引擎自报的平均吞吐 gauge，而不是写 0 ——
    对完成型计数器做 1s 窗口差分，必然出现「大部分时刻为 0、完成瞬间突刺」的假象。
    例外：idle=True（队列空且窗口内无完成）时写 0 —— gauge 是开机以来的累计平均值，
    永不衰减，空闲时继续退回 gauge 等于把历史平均冒充当前速度。Δ>0 的完成瞬间
    优先于空闲门控（先算窗口吞吐），刚完成的请求速度不会被吞掉。
    """
    if baseline:
        d_tok = counter_delta(baseline.get(tok_name), gauge(metrics, tok_name))
        d_time = counter_delta(baseline.get(time_name), gauge(metrics, time_name))
        if d_tok and d_time:
            return d_tok / d_time
    if idle:
        return 0.0
    return gauge(metrics, gauge_name)
