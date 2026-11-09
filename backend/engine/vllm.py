"""vLLM 引擎适配器（P4b）。

接口面（2026-10-09 实查官方文档，已登记在 engine/spec.py 的 vllm 条目）：
- GET /v1/models → 在线判据 + 模型清单
- GET /metrics   → Prometheus，指标族 vllm:*

注意：vLLM 各版本指标名有差异（v0 用 vllm:prompt_tokens，v1 加 _total；
KV 占用从 vllm:gpu_cache_usage_perc 改名 vllm:kv_cache_usage_perc）。
本适配器按**候选名列表**解析并记住命中的名字，不猜死某一个版本；
全部取不到时字段留空（能力仍在，数据缺失由前端置灰，不硬造）。

速度走 prom.counter_delta()：计数器回退（引擎重启）→ 保留上次值并重建基线。
兼容 Python 3.9。
"""
import logging
import time
from typing import Any, Dict, Optional, Tuple

from .base import EngineAdapter
from .httpbase import EngineHttp, PollRunner
from .prom import counter_delta, gauge, parse
from .spec import get_spec

log = logging.getLogger("llmlens.engine.vllm")

# 字段 → 候选指标名（按版本新旧排序，命中即记住名字，避免每轮重新试探）
CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "running": ("vllm:num_requests_running",),
    "waiting": ("vllm:num_requests_waiting",),
    "swapped": ("vllm:num_requests_swapped",),
    "kv_pct": ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"),
    "prompt_tokens": ("vllm:prompt_tokens_total", "vllm:prompt_tokens"),
    "gen_tokens": ("vllm:generation_tokens_total", "vllm:generation_tokens"),
    "spec_draft": ("vllm:spec_decode_num_draft_tokens_total", "vllm:spec_decode_draft_tokens"),
    "spec_accept": ("vllm:spec_decode_num_accepted_tokens_total", "vllm:spec_decode_accepted_tokens"),
}


class VllmEngine(EngineAdapter):
    type_name = "vllm"
    display_name = "vLLM"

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
            "requests": {"running": None, "waiting": None, "swapped": None},
            "kv": {"used": None, "total": None, "pct": None, "remaining": None,
                   "unit": "percent"},
            "speculative": {"draft_tokens": None, "accepted_tokens": None,
                            "accept_rate": None},
            "server": {},
        }
        self._resolved: Dict[str, str] = {}      # 字段 → 实际命中的指标名
        self._counters: Dict[str, float] = {}
        self._counter_ts: Optional[float] = None
        self._model_name: str = ""

    # ------------------------------------------------------------------
    @property
    def online(self) -> bool:
        return bool(self.state["online"])

    async def start(self) -> None:
        ecfg = self.cfg.engine
        log.info("[%s] VllmEngine 启动 %s:%s（%.1fs / 慢 %.1fs）",
                 self.cfg.id, ecfg.host, ecfg.port, ecfg.interval, ecfg.slow_interval)
        await self._runner.start()

    async def stop(self) -> None:
        await self._runner.stop()
        await self._http.close()

    # ------------------------------------------------------------------
    def _pick(self, metrics: Dict[str, Any], field: str) -> Optional[float]:
        """按候选名取值；命中后记住名字，后续轮次优先用已确认的名字。"""
        name = self._resolved.get(field)
        if name:
            return gauge(metrics, name)
        for cand in CANDIDATES[field]:
            v = gauge(metrics, cand)
            if v is not None:
                self._resolved[field] = cand
                return v
        return None

    async def _fast_cycle(self) -> bool:
        """返回本轮是否连通。False = 本周期失败，PollRunner 据此指数退避
        （引擎不在时 1s 一轮猛重试只会白撞，见 httpbase.backoff_delay）。"""
        now = time.time()
        probe = get_spec(self.type_name).probe
        ok, status, _ = await self._http.get(probe.path)
        online = bool(ok) and status == probe.ok_status

        _, text = await self._http.get_text("/metrics")
        metrics = parse(text) if text else {}
        if metrics:
            online = True
            self._apply_metrics(metrics, now)

        if online != self.state["online"]:
            self.events.set_engine_online(now, online, self._model_name,
                                         engine_name=self.display_name)
            self.state["online"] = online
        if not online:
            self._counters = {}
            self._counter_ts = None
        return online

    def _apply_metrics(self, metrics: Dict[str, Any], now: float) -> None:
        st = self.state

        req = st["requests"]
        for field, key in (("running", "running"), ("waiting", "waiting"),
                           ("swapped", "swapped")):
            v = self._pick(metrics, field)
            req[key] = int(v) if v is not None else None

        # KV 占用：vLLM 只给百分比（gpu_cache_usage_perc 0..1），不给页数
        pct = self._pick(metrics, "kv_pct")
        kv = st["kv"]
        if pct is not None:
            p = pct * 100.0 if pct <= 1.0 else pct
            kv["pct"] = round(p, 1)
            kv["used"] = None
            kv["total"] = None
            kv["remaining"] = None

        spec = st["speculative"]
        # 计数器字段先解析名字（首轮就确定，否则速度永远算不出来）
        cur: Dict[str, float] = {}
        for field in ("prompt_tokens", "gen_tokens", "spec_draft", "spec_accept"):
            v = self._pick(metrics, field)
            if v is not None:
                cur[field] = v

        draft = cur.get("spec_draft")
        accept = cur.get("spec_accept")
        if draft is not None:
            spec["draft_tokens"] = int(draft)
        if accept is not None:
            spec["accepted_tokens"] = int(accept)

        dt = 0.0 if self._counter_ts is None else now - self._counter_ts
        if dt > 0:
            for field, key in (("gen_tokens", "gen_speed_tps"),
                               ("prompt_tokens", "prompt_speed_tps")):
                name = self._resolved.get(field)
                if not name or field not in cur:
                    continue
                d = counter_delta(self._counters.get(name), cur[field])
                if d is not None:
                    st[key] = round(d / dt, 2)

        if draft is not None and accept is not None:
            d_draft = counter_delta(self._counters.get(self._resolved.get("spec_draft", "")), draft)
            d_accept = counter_delta(self._counters.get(self._resolved.get("spec_accept", "")), accept)
            if d_draft:
                spec["accept_rate"] = round(d_accept / d_draft, 4)

        new_base: Dict[str, float] = {}
        for field, v in cur.items():
            name = self._resolved.get(field)
            if name:
                new_base[name] = v
        if new_base:
            self._counters = new_base
            self._counter_ts = now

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
        if items[0].get("max_model_len") is not None:
            m["max_model_len"] = int(items[0]["max_model_len"])
        if items[0].get("root"):
            m["path"] = str(items[0]["root"])
        if mid != self._model_name:
            self._model_name = mid
            self.events.set_model(time.time(), mid)

    # ------------------------------------------------------------------
    def speeds(self) -> Tuple[float, float, str]:
        return self.state["gen_speed_tps"], self.state["prompt_speed_tps"], "metrics"

    def ring_extras(self) -> Optional[Dict[str, float]]:
        spec = self.state["speculative"]
        if spec.get("accept_rate") is None:
            return None
        # 时序列名必须是 history.ENGINE_SERIES 里的 mtp_acceptance；
        # 自造 accept_rate 会被 HistoryWriter 静默丢弃（ts_engine 无该列）。
        # 序列口径是 0–1 比值（前端 spark/趋势图统一 ×100），不得再 ×100。
        return {"mtp_acceptance": spec["accept_rate"]}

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
