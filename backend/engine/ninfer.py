"""NInfer 引擎适配器（P4）。

接口面依据 2026-10-09 实查官方文档，已登记在 engine/spec.py 的 ninfer 条目：
- GET /health   → 200 {"status":"ok"} / 503 {"status":"unavailable"}：在线判据
- GET /metrics  → Prometheus（ninfer_* 指标族）：队列、KV 页、token 计数器、投机解码
- GET /v1/models→ 模型清单

速度一律由计数器差分得到（ninfer_*_total 在引擎重启后归零）：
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

log = logging.getLogger("llamalens.engine.ninfer")

# /metrics 指标名（官方指标族，非推测）
M_RUNNING = "ninfer_requests_running"
M_WAITING = "ninfer_requests_waiting"
M_PAUSED = "ninfer_requests_paused"
M_PREFILLING = "ninfer_requests_prefilling"
M_PROMPT_TOK = "ninfer_prompt_tokens_total"
M_GEN_TOK = "ninfer_generation_tokens_total"
M_SPEC_ROUNDS = "ninfer_spec_decode_rounds_total"
M_SPEC_DRAFT = "ninfer_spec_decode_draft_tokens_total"
M_SPEC_ACCEPT = "ninfer_spec_decode_accepted_tokens_total"
M_KV_USED = "ninfer_device_kv_used_pages"
M_KV_CAP = "ninfer_device_kv_capacity_pages"
M_MAX_CTX = "ninfer_max_context_tokens"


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
                   "unit": "pages"},
            "speculative": {"rounds": None, "draft_tokens": None, "accepted_tokens": None,
                            "accept_rate": None, "accept_length": None},
            "server": {},
        }
        # 计数器基线（重启归零 → counter_delta 返回 None → 这里清空基线）
        self._counters: Dict[str, float] = {}
        self._counter_ts: Optional[float] = None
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
            self._apply_metrics(metrics, now)

        if online != self.state["online"]:
            self.events.set_engine_online(now, online, self._model_name,
                                         engine_name=self.display_name)
            self.state["online"] = online
        if not online:
            self._counters = {}
            self._counter_ts = None

    def _apply_metrics(self, metrics: Dict[str, Any], now: float) -> None:
        st = self.state

        req = st["requests"]
        for key, name in (("running", M_RUNNING), ("waiting", M_WAITING),
                          ("prefilling", M_PREFILLING), ("paused", M_PAUSED)):
            v = gauge(metrics, name)
            req[key] = int(v) if v is not None else None

        used = gauge(metrics, M_KV_USED)
        cap = gauge(metrics, M_KV_CAP)
        kv = st["kv"]
        if used is not None:
            kv["used"] = int(used)
        if cap is not None:
            kv["total"] = int(cap)
        if kv["used"] is not None and kv["total"]:
            kv["pct"] = round(kv["used"] / kv["total"] * 100.0, 1)
            kv["remaining"] = max(0, kv["total"] - kv["used"])
        max_ctx = gauge(metrics, M_MAX_CTX)
        if max_ctx is not None:
            st["model"]["max_context_tokens"] = int(max_ctx)

        # 投机解码：本轮窗口内的接受率与每轮接受长度（计数器差分）
        spec = st["speculative"]
        rounds = gauge(metrics, M_SPEC_ROUNDS)
        draft = gauge(metrics, M_SPEC_DRAFT)
        accept = gauge(metrics, M_SPEC_ACCEPT)
        if rounds is not None:
            spec["rounds"] = int(rounds)
        if draft is not None:
            spec["draft_tokens"] = int(draft)
        if accept is not None:
            spec["accepted_tokens"] = int(accept)

        # 速度：计数器差分；基线失效（重启归零）时本轮不产出速度，下一轮重建基线
        dt = 0.0 if self._counter_ts is None else now - self._counter_ts
        gen_rate = rate_of(self._counters, M_GEN_TOK, metrics, dt)
        prompt_rate = rate_of(self._counters, M_PROMPT_TOK, metrics, dt)
        if gen_rate is not None:
            st["gen_speed_tps"] = round(gen_rate, 2)
        if prompt_rate is not None:
            st["prompt_speed_tps"] = round(prompt_rate, 2)

        if draft is not None and accept is not None and rounds is not None:
            d_draft = counter_delta(self._counters.get(M_SPEC_DRAFT), draft)
            d_accept = counter_delta(self._counters.get(M_SPEC_ACCEPT), accept)
            d_rounds = counter_delta(self._counters.get(M_SPEC_ROUNDS), rounds)
            if d_draft and d_accept is not None:
                spec["accept_rate"] = round(d_accept / d_draft, 4)
            if d_rounds and d_accept is not None:
                spec["accept_length"] = round(1.0 + d_accept / d_rounds, 2)

        # 更新基线（仅在全部计数器可读时整体替换，避免半套基线）
        new_base = {}
        for name in (M_GEN_TOK, M_PROMPT_TOK, M_SPEC_ROUNDS, M_SPEC_DRAFT, M_SPEC_ACCEPT):
            v = gauge(metrics, name)
            if v is not None:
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
            out["accept_rate"] = spec["accept_rate"] * 100.0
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


def rate_of(baseline: Dict[str, float], name: str, metrics: Dict[str, Any],
            dt: float) -> Optional[float]:
    """计数器速率；基线缺失或计数器回退 → None（调用方保留上一次值，不写 0）。"""
    if dt <= 0 or not baseline:
        return None
    cur = gauge(metrics, name)
    if cur is None:
        return None
    d = counter_delta(baseline.get(name), cur)
    return None if d is None else d / dt
