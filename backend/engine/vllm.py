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
from collections import deque
from typing import Any, Dict, Optional, Tuple

from .base import EngineAdapter
from .httpbase import EngineHttp, PollRunner
from .meta import probe_model_meta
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
    # prefix/Radix 上下文缓存计数（十三批 cache_hit 序列；2026-11-16 2080ai 实抓 39.1M/43.5M）
    "pc_hits": ("vllm:prefix_cache_hits_total",),
    "pc_queries": ("vllm:prefix_cache_queries_total",),
    # prefill 有效口径的减项：缓存命中的 prompt token 不算计算（2026-11-18 实锤：
    # 2080ai prompt 9.34M 里 8.44M 是缓存命中，不减则虚报 13k tok/s）。
    # 首选 prompt_tokens_cached_total（本版本直给）；旧版退回 prefix_cache_hits_total（同义近似）。
    "prompt_cached": ("vllm:prompt_tokens_cached_total", "vllm:prefix_cache_hits_total"),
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
            "cache_hit_rate": None,        # 窗口差分命中率 0–1（见 _apply_metrics）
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
        # prompt_speed 滑窗样本 (ts, prompt_tokens 累计)——见 _apply_metrics 注释
        self._prompt_hist: deque = deque(maxlen=64)   # ≥30s 窗：1s 快拍需 31+ 样本
        # gen_speed 滑窗样本 (ts, gen_tokens 累计)——4s 下限窗，见 _apply_metrics 注释
        self._gen_hist: deque = deque(maxlen=10)
        # cache_hit 滑窗样本 (ts, pc_hits 累计, pc_queries 累计)——同一 10s 窗法
        self._pc_hist: deque = deque(maxlen=16)
        # 模型元数据探针按 path 缓存；失败最多重试 5 次（防 ssh 断时慢周期刷屏）
        self._meta_path: str = ""
        self._meta_fails = 0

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
            self._prompt_hist.clear()
            self._gen_hist.clear()
            self._pc_hist.clear()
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
        for field in ("prompt_tokens", "prompt_cached", "gen_tokens", "spec_draft", "spec_accept",
                      "pc_hits", "pc_queries"):
            v = self._pick(metrics, field)
            if v is not None:
                cur[field] = v

        draft = cur.get("spec_draft")
        accept = cur.get("spec_accept")
        if draft is not None:
            spec["draft_tokens"] = int(draft)
        if accept is not None:
            spec["accepted_tokens"] = int(accept)

        # gen_speed 也走滑窗（4s 下限，12s 滚窗）：vLLM generation_tokens_total 按
        # ~1Hz 批量更新，1s 采样逐拍差分产生 0↔200 方波混叠——2026-11-18 2080ai
        # ts_engine 序列实锤（204.7→0→101.8→0，真值恒定 ~100）。停流归零交给
        # num_requests_running gauge（瞬时真值）：running=0 直接 0，不让窗把 bursts
        # 稀释成一路爬下去的尾巴；慢周期 30s 拍也立即归零。
        if self._resolved.get("gen_tokens") and "gen_tokens" in cur:
            self._gen_hist.append((now, cur["gen_tokens"]))
            while self._gen_hist and now - self._gen_hist[0][0] > 12.0:
                self._gen_hist.popleft()
            running = self._pick(metrics, "running")
            if running == 0.0:
                st["gen_speed_tps"] = 0.0
            else:
                for ts0, v0 in self._gen_hist:
                    span = now - ts0
                    if span < 4.0:
                        continue
                    d = cur["gen_tokens"] - v0
                    if d >= 0:                   # 计数器回退（引擎重启）→ 留旧值重建基线
                        st["gen_speed_tps"] = round(d / span, 2)
                    break

        # prompt_speed 用 ~30s 滑窗差分（二十一批续2：用户判 8s 窗下 84k 冷 prefill
        # 的 1W+ 爆发读数"不像话"——数字与引擎自报对质属实，改长窗摊平：
        # 84k/(≥30s)=~2.8k 长线，仍诚实，只是把爆发摊回体感）。历史原因保留：
        # vLLM V1 chunked prefill 常在一个 1s 拍内完成整段 prompt，逐秒差分漏采恒 0。
        # 口径=真计算 token，首选 by_source{source="local_compute"} 直读（实锤 total 在
        # prefill 时入账、cached 在请求完成时才入账——total−cached 在请求在飞时把缓存
        # 命中当计算，7.5k 在飞假峰即此）。by_source 缺失的旧版退 total−cached；
        # 两者都没有才用原值。
        if self._resolved.get("prompt_tokens") and "prompt_tokens" in cur:
            compute = gauge(metrics, "vllm:prompt_tokens_by_source_total",
                            source="local_compute")
            if compute is None:
                compute = cur["prompt_tokens"] - cur.get("prompt_cached", 0.0)
            self._prompt_hist.append((now, compute))
            for ts0, v0 in self._prompt_hist:
                span = now - ts0
                if span < 30.0:
                    continue
                d = compute - v0
                if d >= 0:                       # 计数器回退（引擎重启）→ 留旧值重建基线
                    st["prompt_speed_tps"] = round(d / span, 2)
                break

        # 上下文缓存命中率（十三批）：prefix_cache 计数窗口差分，与 prompt_speed 同窗法。
        # 比率 = deque 最老锚点（~16s 滚窗）到当下的累计差分；流量停后旧样本被空拍
        # 推出 deque 才转 None——停流后尾巴 ~16s 仍出值是滚窗本性，不是残留 bug。
        if (self._resolved.get("pc_queries") and "pc_queries" in cur and "pc_hits" in cur):
            self._pc_hist.append((now, cur["pc_hits"], cur["pc_queries"]))
            for ts0, h0, q0 in self._pc_hist:
                span = now - ts0
                if span < 8.0:
                    continue
                dq = cur["pc_queries"] - q0
                if dq > 0:                     # 计数回退（引擎重启）→ 重建基线
                    dh = max(0.0, cur["pc_hits"] - h0)
                    st["cache_hit_rate"] = round(min(1.0, dh / dq), 4)
                else:
                    # 整个窗口无新查询 → 置 None 留洞。不清会把上一窗口的旧命中率
                    # 每秒复读进 ring（2026-11-16 live 实锤：流量停后满屏 0.0 假数据）。
                    st["cache_hit_rate"] = None
                break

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
        # 模型结构元数据（层数/词表/量化/MTP 头/体积）：path 成功探针一次即缓存
        path = m.get("path")
        if path and path != self._meta_path and self._meta_fails < 5:
            meta = await probe_model_meta(self.ssh, path)
            if meta:
                m.update(meta)
                self._meta_path = path
            else:
                self._meta_fails += 1
        if mid != self._model_name:
            self._model_name = mid
            self.events.set_model(time.time(), mid)

    # ------------------------------------------------------------------
    def speeds(self) -> Tuple[float, float, str]:
        return self.state["gen_speed_tps"], self.state["prompt_speed_tps"], "metrics"

    def ring_extras(self) -> Optional[Dict[str, float]]:
        spec = self.state["speculative"]
        out: Dict[str, float] = {}
        if spec.get("accept_rate") is not None:
            # 时序列名必须是 history.ENGINE_SERIES 里的 mtp_acceptance；
            # 自造 accept_rate 会被 HistoryWriter 静默丢弃（ts_engine 无该列）。
            # 序列口径是 0–1 比值（前端 spark/趋势图统一 ×100），不得再 ×100。
            out["mtp_acceptance"] = spec["accept_rate"]
        # vLLM 的 KV 只有百分比（kv/gpu_cache_usage_perc），tokens 口径不存在：
        # kv_pct 独立成序列，趋势图按 ctx.kind=kv 走 % 轴（十一批，修「KV 看不到」）
        pct = self.state["kv"].get("pct")
        if pct is not None:
            out["kv_pct"] = pct
        req = self.state["requests"]
        if req.get("running") is not None:
            out["req_running"] = req["running"]
        if req.get("waiting") is not None:
            out["req_waiting"] = req["waiting"]
        hit = self.state.get("cache_hit_rate")
        if hit is not None:
            out["cache_hit"] = hit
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
