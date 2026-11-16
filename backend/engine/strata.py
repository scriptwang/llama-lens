"""Strata / Basalt 引擎适配器（P5）。

接口面 2026-11-09 在 2080ai.lan:8080（Strata 0.1.58，unit strata-iq3-2p，--parallel 2）实抓验证：
- GET /health    → 200 **不需要 API key**：
                   {"status":"ok","max_context":262144,"model":"…","images":true,
                    "api_key":true,"loaded":true,"service":"strata"}
                   → 在线判据 + 引擎自证（service 字段）+ 是否要求鉴权（api_key 字段）
- GET /metrics   → 无 key 401；带 Bearer 200，**JSON 而非 Prometheus**，顶层
                   engine / live / requests / totals / conversation_cache / hardware /
                   hardware_static / history / requests_kept / time
                   2026-11-10 复核 0.1.58：live 只有
                   {elapsed_s,generated,max_tokens,phase,prefill_tok_s_mean,prompt_read,
                    prompt_tokens,prompt_total,queued,state,tok_s,tok_s_mean,tok_s_window_s}
                   —— **没有每槽数组**（无 slots/slots_view/running/parallel），engine 里也没有
                   batch_slots。槽位明细只能靠 /slots（慢采），见下方 0.1.58 兜底注释。
- GET /slots     → [{"id":0,"n_ctx":262144,"is_processing":false,"n_prompt_tokens":26324}]
                   注意：空闲槽照样报 n_prompt_tokens（该槽驻留对话的 prompt 数，
                   conversation_cache 会把对话 park 住可续用），不是垃圾残值
- GET /props     → default_generation_settings / total_slots / model_alias / model_path / build_info
- GET /v1/models → {"object":"list","data":[{"id":"…","status":{"value":"loaded"},
                   "meta":{"n_ctx":262144},"architecture":{"input_modalities":["text","image"]}}]}
- 不存在（404，勿照抄 sglang）：/v1/loads、/get_server_info
- 鉴权：Authorization: Bearer <api_key>；401 体 {"error":{"type":"authentication_error",…}}

Basalt（github.com/jesdga95/basalt）README 明说 fork 自 Strata（Niko1221/Strata），serve 层同源，
故两型共用本适配器。但**别把「同源」读成「同形」**：2026-11-10 11:07 在 tvai.lan:8080
（Basalt 0.3.0）实抓，差别足够咬人——
- /metrics 顶层 = best / engine / hardware / hardware_static / history / live / models /
  requests / swap，**没有 totals / conversation_cache / requests_kept / time**
  （累计计数器与缓存块换名或消失：`totals` 窗口差分那一套在 Basalt 上取不到，
  生成速度退回引擎自报的 `live.tok_s`，预填充退回 `live.prefill_tok_s_mean`；
  缓存命中率没有 totals 累计，改按 requests[] / /slots 自报的 reused 取
  （四档口径见 _apply_metrics，取到的档名写进 cache_hit_source 供前端标注；
  实测 Basalt 0.3.0 的 /slots 自报 reused 至今是 null（2026-11-10、2026-11-11 两次），
  四档全空时保持 null，不替它编一个数）；MTP 接受率改从 /slots 的
  逐槽 drafts_offered / drafts_accepted 取（实测同一快照 832/619 → 74.4%），
  且**只用同一次快照的比值**——实测这两个计数会回落（832/619 → 390/335），
  不是单调累计，立基线做差分会算出负数或 >100%）；
- live = {state, load, queued, slots:{total,active,queue_depth}, queue, prompt_tokens,
  generated, elapsed_s, tok_s, prefill_tok_s_mean}：slots 是**汇总对象**不是逐槽数组，
  而且只有 prompt_tokens（没有 prompt_total / prompt_read）；
- /slots 反而比 Strata 详细：{id,n_ctx,is_processing,state,api,model,tok_s,generated,
  max_tokens,prompt_tokens,prefill_done,reused,ttft_s,draft_len,**ctx_used**,
  drafts_offered,drafts_accepted}。ctx_used 就是该槽的上下文占用（实测空闲 80550、
  开跑时 80618，与 live.prompt_tokens 同源），state 里有 prefill → prefilling 也能给。
结论：两家按「哪家给了哪个键就用哪个键」取数，缺的留 None，不做跨家外推。
（2026-11-10 的 bug 就是把这句当常识：merge_slot_rows 只抄 n_ctx/n_prompt_tokens，
Basalt 自报的 ctx_used 被丢掉，面板上「上下文」永远「—」。）

速度口径（关键：别把缓存命中算成速度）：
- totals = 开机以来累计（requests / prompt_tokens / reused / output_tokens /
  prompt_ms / decode_ms / drafts_offered / drafts_accepted）。
  生成速度 = Δoutput_tokens / (Δdecode_ms/1000)：跨 slot 聚合，实测
  251549 / 3092953ms = 81.3 tok/s，与单请求 decode_tok_s 80.1 自洽。
- 预填充**不能**用 Δprompt_tokens/Δprompt_ms：prompt_tokens 含 reused（实测 hit_rate 97.5%，
  67453 个 prompt token 里 66410 是缓存复用），那样算出 26k tok/s 的假速度。
  引擎计时只覆盖**新读**的 token（done 行的 pp=<read>/<total>c 与请求里的 prompt_read 同口径）
  → 预填充用近 _PREFILL_WINDOW_S 秒内请求的 Σprompt_read / (Σprompt_ms/1000)；
    正在读（state=reading）时优先用引擎自报的 live.prefill_tok_s_mean（当前 prefill 的即时值）。
  窗口不能只有一两个请求：实测 hit=96.5% 的请求 234 tok / 1244 ms = 188 tok/s，
  同机冷读 31795 tok / 19574 ms = 1624 tok/s——分子分母口径都对，但 prompt_ms 含 KV 恢复/排队，
  命中率高的时段单请求会把数字压成假低值，必须跨请求聚合
  （同机累计 (prompt_tokens−reused)=1489230 / prompt_ms=1520.08s → 979.7 tok/s）。
- 引擎空闲（live.state=idle 且窗口内无完成请求）→ 写 0：tok_s_mean 是累计平均，永不衰减，
  空闲时退回它等于把历史平均冒充当前速度（同 ninfer 的教训）。
兼容 Python 3.9。
"""
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from .base import EngineAdapter
from .httpbase import EngineHttp, PollRunner
from .meta import probe_model_meta
from .prom import counter_delta
from .spec import get_spec

log = logging.getLogger("llmlens.engine.strata")

# /health 自报的 service 名 → 规格类型（无凭据即可校验「主机配的引擎类型 = 实际跑的引擎」）
SERVICE_OF_TYPE = {"strata": "strata", "basalt": "basalt"}

# 预填充聚合窗口（秒）：/metrics 的 requests[] 保留最近若干条，按时间取这段做跨请求聚合
_PREFILL_WINDOW_S = 60.0
# 缓存命中率窗口聚合（秒）：比预填充窗放宽，命中率是比值不是速率，样本多更稳
_CACHE_WINDOW_S = 120.0


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None      # NaN 过滤


def _window_ratio(rows: List[Dict[str, Any]], num_key: str, den_key: str,
                  window_s: float) -> Optional[float]:
    """requests[] 在时间窗内的 Σnum / Σden。

    锚点取最新一行的 `time`（引擎自己的时钟），不用采集端 now：两边时钟差几分钟
    也不会把窗口清空（与预填充速度同一手法）。
    行里缺 num/den 任一键就整行跳过；一条都不完整 → None。缺就说缺，不拿半套分母凑数。
    """
    newest: Optional[float] = None
    for r in rows:
        if isinstance(r, dict):
            ts = _as_float(r.get("time"))
            if ts is not None and (newest is None or ts > newest):
                newest = ts
    if newest is None:
        return None
    cutoff = newest - max(1.0, float(window_s))
    num = den = 0.0
    seen = False
    for r in rows:
        if not isinstance(r, dict):
            continue
        ts = _as_float(r.get("time"))
        if ts is None or ts < cutoff:
            continue
        n = _as_float(r.get(num_key))
        d = _as_float(r.get(den_key))
        if n is None or d is None:
            continue
        seen = True
        num += n
        den += d
    if not seen or den <= 0:
        return None
    return num / den


def _slot_api_ratio(rows: List[Dict[str, Any]]) -> Optional[float]:
    """/slots 逐槽 reused / prompt_tokens 的比值（2026-11-11 实抓 Basalt 0.3.0：
    /metrics 顶层没有 totals、也没有 conversation_cache，但 /slots 每槽自报
    {reused, prompt_tokens} → 这是它唯一自报的缓存口径，代表当前/上一次任务，不是窗口平均）。

    槽行缺任一键就跳过；没有任何完整槽 → None。"""
    num = den = 0.0
    seen = False
    for r in rows:
        if not isinstance(r, dict):
            continue
        n = _as_float(r.get("reused"))
        d = _as_float(r.get("prompt_tokens"))
        if n is None or d is None:
            continue
        seen = True
        num += n
        den += d
    if not seen or den <= 0:
        return None
    return num / den


def slot_held_tokens(s: Dict[str, Any]) -> Optional[int]:
    """槽位当前占用的上下文 token 数。

    /metrics 的 slots_view 对 idle 槽给 held_tokens，对 reading/decoding 槽只给
    prompt_tokens + generated（2026-11-09 实抓）。只取 held_tokens 会让「占用」在
    请求开跑的瞬间掉到只剩其它空闲槽 —— 所以忙槽按 prompt+generated 计算。
    """
    held = _as_int(s.get("held_tokens"))
    if held is not None:
        return held
    pt = _as_int(s.get("prompt_tokens")) or 0
    gn = _as_int(s.get("generated")) or 0
    return (pt + gn) if (pt or gn) else None


def merge_slot_rows(metrics_slots: List[Dict[str, Any]],
                    api_slots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 /metrics 的 live.slots（{slot,state,held_tokens,prompt_tokens,generated,tok_s}）
    与 /slots（llama.cpp 形状 {id,n_ctx,is_processing,n_prompt_tokens}）按槽位号合并，
    输出前端 SlotTable 需要的形状（llama.cpp 口径字段名）。

    两侧都可能缺：/metrics 是 1s 快采、/slots 是慢采（30s），任一先到就先行渲染，
    不猜缺失值（缺失字段留空，前端按 '—' 渲染）。
    """
    rows: Dict[int, Dict[str, Any]] = {}
    order: List[int] = []

    def touch(idx: int) -> Dict[str, Any]:
        row = rows.get(idx)
        if row is None:
            row = {"id": idx}
            rows[idx] = row
            order.append(idx)
        return row

    for s in api_slots or []:
        if not isinstance(s, dict):
            continue
        idx = _as_int(s.get("id"))
        if idx is None:
            continue
        row = touch(idx)
        v = _as_int(s.get("n_ctx"))
        if v is not None:
            row["n_ctx"] = v
        # /slots 的键名两家不一样：Strata 0.1.58 只给 n_prompt_tokens；
        # Basalt 0.3.0 给 prompt_tokens + ctx_used + state（2026-11-10 11:07 实抓 tvai：
        # 空闲槽 ctx_used=80550、开跑时 prompt_tokens=ctx_used=80618、state=prefill）。
        # 以前这里只抄 n_ctx / n_prompt_tokens，等于把 Basalt 自报的占用直接丢掉，
        # 结果是它一边跑 prefill 一边在顶栏显示「上下文 —」。
        pt = _as_int(s.get("n_prompt_tokens"))
        if pt is None:
            pt = _as_int(s.get("prompt_tokens"))
        if pt is not None:
            row["n_prompt_tokens"] = pt
        gn = _as_int(s.get("n_decoded"))
        if gn is None:
            gn = _as_int(s.get("generated"))
        if gn:
            row["n_decoded"] = gn
        held = _as_int(s.get("ctx_used"))
        if held is None and (pt or gn):
            held = (pt or 0) + (gn or 0)
        if held is not None:
            row["ctx_used"] = held
        if s.get("state") is not None:
            row["state"] = s.get("state")
        if s.get("is_processing") is not None:
            row["is_processing"] = bool(s.get("is_processing"))

    for s in metrics_slots or []:
        if not isinstance(s, dict):
            continue
        idx = _as_int(s.get("slot", s.get("id")))
        if idx is None:
            continue
        row = touch(idx)
        state = s.get("state")
        if state is not None:
            row["state"] = state
            row["is_processing"] = state != "idle"
        held = slot_held_tokens(s)
        if held is not None:
            row["ctx_used"] = held
        for key, dst in (("prompt_tokens", "n_prompt_tokens"), ("generated", "n_decoded"),
                         ("prompt_read", "n_prompt_tokens_processed")):
            v = _as_int(s.get(key))
            if v is not None:
                row[dst] = v
        for key, dst in (("tok_s", "gen_speed_tps"),):
            v = _as_float(s.get(key))
            if v is not None:
                row[dst] = v
    # 每槽占用百分比：SlotTable 的「上下文占用」一行等的是 ctx_pct，
    # 而 ctx_pct 只有 llama.cpp 侧在算（pollers/llama_api.py:232），
    # 这里不补就会常年显示「—」——分子分母都是引擎自己给的，不算造数。
    for row in rows.values():
        n_ctx = row.get("n_ctx")
        held = row.get("ctx_used")
        if held is not None and n_ctx:
            row["ctx_pct"] = round(held / n_ctx * 100.0, 2)
    return [rows[i] for i in sorted(order)]


def slot_draft_totals(rows: List[Dict[str, Any]]) -> Tuple[Optional[int], Optional[int]]:
    """把 /slots 的 drafts_offered / drafts_accepted 汇总成引擎级累计值。

    Basalt 0.3.0 只有一个服务槽，看不出这两个计数是"每槽独立"还是"引擎级镜像"，
    所以按可自证的方式处理：多行且两侧数值各自完全相同 → 判为镜像只取一份
    （求和会把它翻倍、接受率假低一半），否则按各槽求和。只有一行时两条路等价。
    """
    offs = [_as_int(r.get("drafts_offered")) for r in rows if isinstance(r, dict)]
    accs = [_as_int(r.get("drafts_accepted")) for r in rows if isinstance(r, dict)]
    offs = [v for v in offs if v is not None]
    accs = [v for v in accs if v is not None]
    if not offs or not accs:
        return None, None
    if len(offs) > 1 and len(set(offs)) == 1 and len(accs) > 1 and len(set(accs)) == 1:
        return offs[0], accs[0]
    return sum(offs), sum(accs)


def mark_speculative(rows: List[Dict[str, Any]], num_draft: Optional[int],
                     mtp_max: Optional[int]) -> None:
    """把「投机解码开着」抄进每个槽行——SlotTable 的「投机解码」一行读的是槽行里的布尔位，
    而 Strata/Basalt 的槽里没有这个位，开关在 engine.spec / mtp_max 上
    （llama.cpp 侧同样是把引擎级 params.speculative 抄进槽行，口径一致）。

    每次重建槽行后都要调用：快采每秒 merge 会重新生成槽行，只在慢采侧写会被冲掉
    （2026-11-10 实测踩过——API 里 speculative 又变回 null）。
    """
    if not (num_draft or mtp_max):
        return
    for row in rows:
        if isinstance(row, dict):
            row["speculative"] = True


def fill_from_slot_rows(st: Dict[str, Any], live: Dict[str, Any],
                        has_running: bool = False, has_ctx: bool = False) -> None:
    """Strata 0.1.58 兜底：用槽位表补上 /metrics 没给的汇总值。

    2026-11-10 全键名核对：0.1.58 的 /metrics 里 live 已经没有 slots / running / parallel，
    engine 里也没有 batch_slots，只剩当前请求的聚合（state/queued/tok_s/prompt_total…）。
    老写法遇到缺失键一律留 None，结果是面板上「上下文占用」「运行中」常年显示「—」。

    has_running / has_ctx 表示「本轮 /metrics 自己给了这个值」，给了就不越权（见调用处）。
    没给就必须每轮按当前槽位重算，不能只补一次：实测第一版用 `is None` 当守卫，结果
    空闲时写入的 running=0 会永久冻结，槽位开跑后「运行中」还是 0。所以这里既写也清。

    占用值（ctx.used）两级来源，都来自引擎自报：
    1) 只有一个槽时优先用 live 的当前请求聚合 prompt_total + generated（1s 快采，含已生成部分）。
       实测两者同源：busy 时 live.prompt_total=107984 与 /slots n_prompt_tokens=107984 一致。
    2) 否则把各槽的 n_prompt_tokens（+ /metrics 给的 n_decoded）相加。
       这里**不再排除空闲槽**：空闲槽照样报 n_prompt_tokens（实测 state=idle 时 43659），
       那是该槽驻留对话的 prompt 数（conversation_cache parked=2，可续用），不是垃圾残值；
       面板下方的槽位明细本来就在显示同一个数，顶栏留「—」只会让人以为采集坏了。
    分母用 engine.context（= n_ctx），与槽位的 n_ctx 同一口径。
    prefilling：Strata 0.1.58 的 /slots 没有状态字段，不猜（保持 None）；
    Basalt 0.3.0 的 /slots 有 state（实测 idle/prefill），由调用处按槽位状态计数。
    """
    rows = [s for s in (st.get("slots") or []) if isinstance(s, dict)]
    active = [s for s in rows if s.get("is_processing")]
    req = st["requests"]
    if not has_running:
        req["running"] = len(active)
    ctx = st["ctx"]
    if has_ctx:
        return
    live = live or {}
    used = None
    if len(rows) == 1:
        # 单槽：live 的聚合就是那一个请求，含正在生成的 output，比 30s 慢采的槽表新。
        # 只在这个聚合真有值时用它：实测空闲时它是 None，万一引擎改成报 0，
        # 也不该把槽位表里驻留着的对话抹成 0%（那正是「有数却显示没有」那类假象）。
        pt = _as_int(live.get("prompt_total")) or _as_int(live.get("prompt_tokens"))
        if pt:
            used = pt + (_as_int(live.get("generated")) or 0)
    if used is None and rows:
        total = 0
        counted = False
        for s in rows:
            held = _as_int(s.get("ctx_used"))
            if held is None:
                pt = _as_int(s.get("n_prompt_tokens")) or 0
                gn = _as_int(s.get("n_decoded")) or 0
                held = (pt + gn) if (pt or gn) else None
            if held is not None:
                total += held
                counted = True
        if counted:
            used = total
    if used is None:
        ctx["used"] = None
        ctx["pct"] = None
        ctx["remaining"] = None
        return
    ctx["used"] = used
    if ctx.get("total"):
        ctx["pct"] = round(ctx["used"] / ctx["total"] * 100.0, 1)
        ctx["remaining"] = max(0, ctx["total"] - ctx["used"])
    else:
        ctx["pct"] = None
        ctx["remaining"] = None


class StrataEngine(EngineAdapter):
    """Strata 适配器（Basalt 复用同一实现，见模块 docstring）。"""

    type_name = "strata"
    display_name = "Strata"

    def __init__(self, cfg, events, ssh, ring):
        super().__init__(cfg, events, ssh, ring)
        ecfg = cfg.engine
        self._http = EngineHttp(ecfg.host, ecfg.port, timeout=ecfg.timeout,
                                api_key=ecfg.api_key)
        self._runner = PollRunner(self._fast_cycle, self._slow_cycle,
                                  fast_interval=ecfg.interval,
                                  slow_interval=ecfg.slow_interval,
                                  label=cfg.id)
        self._meta_path: str = ""
        self._meta_fails = 0
        self.state: Dict[str, Any] = {
            "online": False,
            "model": {},
            "gen_speed_tps": 0.0,
            "prompt_speed_tps": 0.0,
            "requests": {"running": None, "waiting": None,
                         "prefilling": None, "paused": None, "max_running": None},
            "ctx": {"used": None, "total": None, "pct": None, "remaining": None, "unit": "tokens"},
            "cache_hit_rate": None,
            # 命中率的口径来源：counters | requests | totals | slots（前端据此标注，
            # 因为「窗口平均」和「最近一次任务」是两个不同的数，不标就是在骗人）
            "cache_hit_source": None,
            "speculative": {"draft_tokens": None, "accepted_tokens": None,
                            "accept_rate": None, "kind": None},
            "server": {},
            "slots": [],
        }
        # totals 基线（开机累计，进程重启 → 归零 → counter_delta 返回 None → 换基线）
        self._totals_base: Dict[str, float] = {}
        self._slot_api: List[Dict[str, Any]] = []      # /slots 慢采结果
        # 最近一轮 /metrics 是否自带汇总值（0.1.58 起都是 False，兜底才接管）
        self._metrics_has_running: bool = False
        self._metrics_has_slots: bool = False
        self._model_name: str = ""
        self._warned: set = set()

    # ------------------------------------------------------------------
    @property
    def online(self) -> bool:
        return bool(self.state["online"])

    async def start(self) -> None:
        ecfg = self.cfg.engine
        log.info("[%s] %sEngine 启动 %s:%s（%.1fs / 慢 %.1fs）",
                 self.cfg.id, self.display_name, ecfg.host, ecfg.port,
                 ecfg.interval, ecfg.slow_interval)
        await self._runner.start()

    async def stop(self) -> None:
        await self._runner.stop()
        await self._http.close()

    # ------------------------------------------------------------------
    def _warn_once(self, key: str, msg: str, *args: Any) -> None:
        """配置与实机不一致这类事只说一次，别在 1s 快采里刷日志。"""
        if key in self._warned:
            return
        self._warned.add(key)
        log.warning("[%s] %s", self.cfg.id, msg % args if args else msg)

    async def _fast_cycle(self) -> bool:
        """返回本轮是否连通；False 时 PollRunner 指数退避（引擎不在时猛撞没意义）。"""
        now = time.time()
        probe = get_spec(self.type_name).probe
        ok, status, data = await self._http.get(probe.path)
        online = bool(ok) and status == probe.ok_status
        if online and probe.json_field:
            online = str((data or {}).get(probe.json_field)) == str(probe.json_equals)
        if online and isinstance(data, dict):
            self._apply_health(data)

        _, _, mdata = await self._http.get("/metrics")
        if isinstance(mdata, dict) and (mdata.get("live") or mdata.get("engine")):
            online = True
            self._apply_metrics(mdata, now)

        if online != self.state["online"]:
            self.events.set_engine_online(now, online, self._model_name,
                                          engine_name=self.display_name)
            self.state["online"] = online
        if not online:
            self._totals_base = {}
            self.state["slots"] = []
        return online

    def _apply_health(self, h: Dict[str, Any]) -> None:
        """GET /health（免鉴权）：模型名 / 上下文上限 / 是否要求 key / 引擎自证名。"""
        st = self.state
        name = h.get("model")
        if isinstance(name, str) and name and not st["model"].get("name"):
            st["model"]["name"] = name
        max_ctx = _as_int(h.get("max_context"))
        if max_ctx:
            st["model"].setdefault("max_model_len", max_ctx)
            ctx = st["ctx"]
            if ctx["total"] is None:
                ctx["total"] = max_ctx
        svc = h.get("service")
        if isinstance(svc, str) and svc:
            st["server"]["service"] = svc
            expect = SERVICE_OF_TYPE.get(svc.lower())
            if expect and expect != self.type_name:
                # 这是「2080ai 显示 llama-server」那类问题的机制级防线：
                # 引擎 URL/端口/key 全都对，唯独引擎类型配错。
                self._warn_once("svc", "实机 /health 报 service=%s，但主机引擎类型配的是 %s："
                                           "请改引擎类型（观测端点按 %s 规格采集）",
                                svc, self.type_name, svc)
        if h.get("api_key") and not self.cfg.engine.api_key:
            self._warn_once("key", "引擎要求 API key（/health.api_key=true），但主机未配置"
                                   " engine_api_key：/metrics /slots /props 全部 401，"
                                   "只能显示在线与 /health 字段")

    def _apply_metrics(self, m: Dict[str, Any], now: float) -> None:
        st = self.state
        engine = m.get("engine") if isinstance(m.get("engine"), dict) else {}
        live = m.get("live") if isinstance(m.get("live"), dict) else {}
        totals = m.get("totals") if isinstance(m.get("totals"), dict) else {}
        requests = m.get("requests") if isinstance(m.get("requests"), list) else []

        # --- 引擎侧静态事实（版本 / KV 量化 / 投机形态 / 并发槽数）---
        srv = st["server"]
        for src, dst in (("version", "version"), ("kv", "kv"), ("drafting", "drafting"),
                         ("engine", "engine"), ("lookup", "lookup")):
            v = engine.get(src)
            if v is not None:
                srv[dst] = v
        if engine.get("model"):
            st["model"]["name"] = str(engine["model"])
        spec_blk = st["speculative"]
        if srv.get("drafting"):
            spec_blk["kind"] = "mtp" if srv["drafting"] == "mtp" else str(srv["drafting"])
        for src, dst in (("spec", "num_draft_tokens"), ("mtp_max", "mtp_max")):
            v = _as_int(engine.get(src))
            if v is not None:
                spec_blk[dst] = v

        # --- 上下文占用：各槽占用之和 vs 共享上限（实测 engine.context == max_context；
        #     /slots 里每个槽的 n_ctx 都是 262144，是单槽上限而非配额，不能拿来算分母）---
        ctx = st["ctx"]
        slots_view = live.get("slots") if isinstance(live.get("slots"), list) else []
        used = 0
        counted = False
        for s in slots_view:
            if isinstance(s, dict):
                held = slot_held_tokens(s)
                if held is not None:
                    used += held
                    counted = True
        if counted:
            ctx["used"] = used
        for key in ("max_context", "context"):
            v = _as_int(engine.get(key))
            if v:
                ctx["total"] = v
                break
        if ctx["used"] is not None and ctx["total"]:
            ctx["pct"] = round(ctx["used"] / ctx["total"] * 100.0, 1)
            ctx["remaining"] = max(0, ctx["total"] - ctx["used"])

        # --- 队列：running / queued（+ waiting/admitting 细分），分母 = 并行槽数 ---
        req = st["requests"]
        running = _as_int(live.get("running"))
        queued = _as_int(live.get("queued"))
        if running is not None:
            req["running"] = running
        if queued is not None:
            req["waiting"] = queued
        # Basalt 0.3.0：live.slots 不是逐槽数组，而是引擎级汇总 {total,active,queue_depth}。
        # 它跟着 /metrics 每 1s 报一次，比按 30s 慢采的 /slots 数 is_processing 新鲜得多
        # （短任务在两次慢采之间结束，槽计数会谎报 running=1 最长 30 秒），所以优先采用。
        # 明确**不做** per-slot 展开：/slots 本来就只给真实服务槽（实测 total=1、数组长度 1、
        # /props total_slots=1），而 engine 里的 conversation_cache_slots（驻留对话缓存）、
        # expert_slots（MoE 专家缓存）、pool_workers（线程池）都不是并行槽，拿它们展开
        # 等于凭空造槽位。槽位卡显示的就是那个真槽。
        summ = live.get("slots") if isinstance(live.get("slots"), dict) else None
        if summ:
            active = _as_int(summ.get("active"))
            if active is not None:
                running = active
                req["running"] = active
            total = _as_int(summ.get("total"))
            if total:
                req["max_running"] = total
            if queued is None:
                depth = _as_int(summ.get("queue_depth"))
                if depth is not None:
                    req["waiting"] = depth
        reading = 0
        for s in slots_view:
            if isinstance(s, dict) and s.get("state") == "reading":
                reading += 1
        prefill_set = False          # 本轮有没有从 1s 快采拿到 prefilling
        if slots_view:
            req["prefilling"] = reading
            prefill_set = True
        elif summ and _as_int(summ.get("total")) == 1 and live.get("state") is not None:
            # 单槽主机的 live.state 就是那个槽的状态（实测 idle / reading / decoding），
            # 1s 新鲜，pre-fill 阶段不用等 30s 慢采。多槽主机这个字段代表谁不确定 → 不猜，
            # 留给下面的 /slots 逐槽 state 计数。
            req["prefilling"] = 1 if live.get("state") in ("reading", "prefill") else 0
            prefill_set = True
        par = _as_int(live.get("parallel")) or _as_int(engine.get("batch_slots"))
        if par:
            req["max_running"] = par

        # --- 槽位明细：/metrics 快采 + /slots 慢采合并 ---
        st["slots"] = merge_slot_rows(slots_view, self._slot_api)
        # 槽位卡「投机解码」那一行读的是槽行里的布尔位，而 Strata/Basalt 的槽里没有这个位；
        # 开关在 engine.spec / mtp_max 上（llama.cpp 侧同样是把引擎级 params.speculative 抄进
        # 槽行，口径一致）。必须放在这里而不是慢采里：快采每秒重建槽行，慢采写的标记会被冲掉
        # （2026-11-10 就踩过，实测 API 里 speculative 又变回 null）。
        mark_speculative(st["slots"],
                         _as_int(engine.get("spec")) or _as_int(spec_blk.get("num_draft_tokens")),
                         _as_int(engine.get("mtp_max")) or _as_int(spec_blk.get("mtp_max")))
        # prefilling 的退路：Basalt 0.3.0 的 live.slots 是 {total,active,queue_depth}
        # 这种汇总（不是逐槽数组，所以上面 slots_view 是空），但它的 /slots 每行都带
        # state=idle/prefill/…。慢采最长 30s 一次，值可能滞后，仍然好过永远「—」。
        # Strata 0.1.58 的 /slots 没有 state，那里保持 None，不猜。
        if not slots_view and not prefill_set:
            states = [s.get("state") for s in st["slots"]
                      if isinstance(s, dict) and s.get("state")]
            if states:
                req["prefilling"] = sum(1 for x in states if x in ("reading", "prefill"))
        # 本轮引擎自己给了哪些汇总值，决定了 /slots 兜底能不能越权（见 fill_from_slot_rows）。
        # running 只要本轮拿到过就算给了：Strata 来自 live.running，Basalt 来自 live.slots.active。
        self._metrics_has_running = running is not None
        self._metrics_has_slots = bool(slots_view)
        fill_from_slot_rows(st, live, self._metrics_has_running, self._metrics_has_slots)

        # --- 累计计数器窗口差分（totals 缺失时整体跳过，不做半套推断）---
        d_out = counter_delta(self._totals_base.get("output_tokens"), _as_float(totals.get("output_tokens")))
        d_dec_ms = counter_delta(self._totals_base.get("decode_ms"), _as_float(totals.get("decode_ms")))
        d_pro_ms = counter_delta(self._totals_base.get("prompt_ms"), _as_float(totals.get("prompt_ms")))
        d_reused = counter_delta(self._totals_base.get("reused"), _as_float(totals.get("reused")))
        d_prompt = counter_delta(self._totals_base.get("prompt_tokens"), _as_float(totals.get("prompt_tokens")))
        d_off = counter_delta(self._totals_base.get("drafts_offered"), _as_float(totals.get("drafts_offered")))
        d_acc = counter_delta(self._totals_base.get("drafts_accepted"), _as_float(totals.get("drafts_accepted")))

        state = str(live.get("state") or "")
        busy = state in ("generating", "reading")

        # --- 生成速度：跨槽聚合的 Δoutput / Δdecode ---
        gen = None
        if d_out and d_dec_ms:
            gen = d_out / (d_dec_ms / 1000.0)
        if gen is None and busy:
            # 窗口内没有完成（长请求正在跑）→ 退回引擎自报的当前/均值，不写 0
            gen = _as_float(live.get("tok_s")) or _as_float(live.get("tok_s_mean"))
        if gen is None and not busy:
            gen = 0.0
        if gen is not None:
            st["gen_speed_tps"] = round(gen, 2)

        # --- 预填充速度：只算新读的 token（同口径），见模块 docstring ---
        # 正在 prefill → 用引擎自报即时值；否则按"最近请求时间 − 窗口"跨请求聚合。
        # 锚点取 newest（引擎自己的时钟），不用采集端 now：两边时钟差几分钟也不会把窗口清空。
        prompt_rate = None
        if busy:
            if state == "reading":
                prompt_rate = _as_float(live.get("prefill_tok_s_mean"))
            if prompt_rate is None:
                newest = None
                for r in requests:
                    if not isinstance(r, dict):
                        continue
                    ts = _as_float(r.get("time"))
                    if ts is not None and (newest is None or ts > newest):
                        newest = ts
                if newest is not None:
                    cutoff = newest - _PREFILL_WINDOW_S
                    read_sum, ms_sum = 0, 0.0
                    for r in requests:
                        if not isinstance(r, dict):
                            continue
                        ts = _as_float(r.get("time"))
                        if ts is None or ts < cutoff:
                            continue
                        read_sum += _as_int(r.get("prompt_read")) or 0
                        ms_sum += _as_float(r.get("prompt_ms")) or 0.0
                    if read_sum > 0 and ms_sum > 0:
                        prompt_rate = read_sum / (ms_sum / 1000.0)
        if prompt_rate is None and not busy:
            prompt_rate = 0.0
        if prompt_rate is not None:
            st["prompt_speed_tps"] = round(prompt_rate, 2)

        # --- 上下文缓存命中率：四档口径，取到哪档就把档名写进 cache_hit_source，全缺留 None ---
        # 1) totals 窗口差分：本采集周期的 Δreused / Δprompt_tokens（Strata 有，最贴「刚刚」）
        # 2) requests[] 窗口聚合：Σreused / Σprompt_tokens（跨请求，样本比一档多）
        # 3) totals 累计：开机以来（长驻进程会被历史抹平，只作兜底）
        # 4) /slots 逐槽 reused / prompt_tokens：Basalt 0.3.0 的顶层没有累计块，只有这个
        #    （语义 = 当前/上一次任务的比值，不是窗口平均，所以必须靠 source 区分，
        #     不能让它冒充一/二档的口径）
        hit: Optional[float] = None
        hit_src: Optional[str] = None
        if d_reused is not None and d_prompt is not None and d_prompt > 0:
            # 分母>0 就按窗口算，哪怕分子是 0：这一轮没复用就是 0，不该跳过档 1 去借累计值
            hit, hit_src = d_reused / d_prompt, "counters"
        else:
            wr = _window_ratio(requests, "reused", "prompt_tokens", _CACHE_WINDOW_S)
            if wr is not None:
                hit, hit_src = wr, "requests"
            else:
                tr = _as_float(totals.get("reused"))
                tp = _as_float(totals.get("prompt_tokens"))
                if tr is not None and tp and tp > 0:
                    hit, hit_src = tr / tp, "totals"
                else:
                    sr = _slot_api_ratio(self._slot_api)
                    if sr is not None:
                        hit, hit_src = sr, "slots"
        if hit is None:
            # 这一轮四档都拿不到就清空，不保留上一轮的数字：面板上的「—」比一个
            # 来历不明的旧百分比诚实（引擎换版本 / 键名变了都会走到这里）
            st["cache_hit_rate"] = None
            st["cache_hit_source"] = None
        else:
            st["cache_hit_rate"] = round(hit, 4)
            st["cache_hit_source"] = hit_src

        # --- 投机解码（MTP）：接受率 = accepted / offered ---
        off = _as_float(totals.get("drafts_offered"))
        acc = _as_float(totals.get("drafts_accepted"))
        if off is not None:
            spec_blk["draft_tokens"] = int(off)
        if acc is not None:
            spec_blk["accepted_tokens"] = int(acc)
        if d_off and d_acc is not None:
            spec_blk["accept_rate"] = round(d_acc / d_off, 4)
        elif off and acc is not None:
            spec_blk["accept_rate"] = round(acc / off, 4)

        # 基线整体替换（缺项就不留半套，避免跨重启错差）
        new_base = {}
        for key in ("output_tokens", "decode_ms", "prompt_ms", "reused",
                    "prompt_tokens", "drafts_offered", "drafts_accepted"):
            v = _as_float(totals.get(key))
            if v is not None:
                new_base[key] = v
        if new_base:
            self._totals_base = new_base

    async def _slow_cycle(self) -> None:
        now = time.time()
        ok, _, data = await self._http.get("/v1/models")
        if ok and isinstance(data, dict):
            items = data.get("data") or []
            if items and isinstance(items[0], dict):
                mid = str(items[0].get("id") or "")
                m = self.state["model"]
                if mid:
                    m["name"] = mid
                    meta = items[0].get("meta") if isinstance(items[0].get("meta"), dict) else {}
                    n_ctx = _as_int(meta.get("n_ctx")) or _as_int(items[0].get("max_model_len"))
                    if n_ctx:
                        m["max_model_len"] = n_ctx
                    arch = items[0].get("architecture") if isinstance(items[0].get("architecture"), dict) else {}
                    mods = arch.get("input_modalities")
                    if isinstance(mods, list) and mods:
                        m["modalities"] = [str(x) for x in mods]
                    status = items[0].get("status") if isinstance(items[0].get("status"), dict) else {}
                    if status.get("value"):
                        m["status"] = str(status["value"])
                    if mid != self._model_name:
                        self._model_name = mid
                        self.events.set_model(now, mid)

        ok, _, props = await self._http.get("/props")
        if ok and isinstance(props, dict):
            if props.get("model_path"):
                self.state["model"]["path"] = str(props["model_path"])
            # 体积/结构探针（十一批）：GGUF 单文件走 stat 分支；按 path 缓存一次
            path = self.state["model"].get("path")
            if path and path != self._meta_path and self._meta_fails < 5:
                meta = await probe_model_meta(self.ssh, path)
                if meta:
                    self.state["model"].update(meta)
                    self._meta_path = path
                else:
                    self._meta_fails += 1
            if props.get("total_slots") is not None and self.state["requests"]["max_running"] is None:
                self.state["requests"]["max_running"] = _as_int(props.get("total_slots"))
            if props.get("build_info") and not self.state["server"].get("version"):
                self.state["server"]["version"] = str(props["build_info"])

        ok, _, slots = await self._http.get("/slots")
        if ok and isinstance(slots, list):
            self._slot_api = [s for s in slots if isinstance(s, dict)]
            # 快采可能先跑过一轮：立刻并入，不必等下一个 1s 周期
            live_slots = [s for s in self.state["slots"] if isinstance(s, dict)]
            self.state["slots"] = merge_slot_rows(live_slots, self._slot_api)
            # 慢采侧没有本轮 live 聚合，传空 dict：走槽位求和那一档，
            # 1 秒后的快采会自动升级到 live 聚合（含已生成的 output）
            fill_from_slot_rows(self.state, {}, self._metrics_has_running,
                                self._metrics_has_slots)
            # 投机解码接受率：Basalt 0.3.0 的 /metrics 没有 totals（所以那套窗口差分全取不到），
            # 但 /slots 每行都带 drafts_offered / drafts_accepted（2026-11-10 实测 tvai 832/619
            # 且随流量上涨，engine.spec=4 / mtp_max=4）。以前只用 totals，于是 MTP 明明开着，
            # 卡片却显示「—」——功能被显示层判了死刑。
            # 只用同一次快照里的比值，不做跨采样窗口差分：实测这两个计数会回落
            # （2026-11-10 同一槽 832/619 → 390/335），说明它们不是开机以来单调累计，
            # 跨两次独立响应相减既可能负、也可能出现 accepted 增量 > offered 增量（>100%）。
            # 口径提醒：Basalt 还有 lookup=3（n-gram 起草），这两个计数混算了 MTP 与 lookup 草稿，
            # 严格说是「投机接受率」；kind 仍按 mtp 走前端卡片与趋势图（那里按 mtp 门控显示）。
            off, acc = slot_draft_totals(self._slot_api)
            spec_blk = self.state["speculative"]
            if off is not None and acc is not None and off > 0:
                spec_blk["draft_tokens"] = off
                spec_blk["accepted_tokens"] = acc
                spec_blk["accept_rate"] = round(acc / off, 4)
                if not spec_blk.get("kind"):
                    spec_blk["kind"] = "mtp"
            # 槽行是这次慢采刚重建的，标记要重新补一遍（快采侧也会补，两边都补才不被冲掉）
            mark_speculative(self.state["slots"],
                             _as_int(spec_blk.get("num_draft_tokens")),
                             _as_int(spec_blk.get("mtp_max")))

    # ------------------------------------------------------------------
    def speeds(self) -> Tuple[float, float, str]:
        return self.state["gen_speed_tps"], self.state["prompt_speed_tps"], "metrics"

    def ring_extras(self) -> Optional[Dict[str, float]]:
        spec = self.state["speculative"]
        out = {}
        if spec.get("accept_rate") is not None:
            # 序列名必须是 history.ENGINE_SERIES 里的 mtp_acceptance，口径 0–1 比值
            # （与 ninfer 同一约定，前端 spark/趋势图统一 ×100，这里不得再乘）
            out["mtp_acceptance"] = spec["accept_rate"]
        # 队列并发（十一批，趋势「请求队列」图）：live 槽位 gauge 原值
        req = self.state["requests"]
        if req.get("running") is not None:
            out["req_running"] = req["running"]
        if req.get("waiting") is not None:
            out["req_waiting"] = req["waiting"]
        hit = self.state.get("cache_hit_rate")   # 四档口径取到的命中率（_apply_metrics）
        if hit is not None:
            out["cache_hit"] = hit
        return out or None

    def build_block(self, host_metrics: Dict[str, Any], gen: float,
                    prompt: float, source: str) -> Dict[str, Any]:
        st = self.state
        ctx = dict(st["ctx"])
        return {
            "type": self.type_name,
            "online": bool(st["online"]),
            "model": dict(st["model"]),
            "gen_speed_tps": round(gen, 2),
            "prompt_speed_tps": round(prompt, 2),
            "speed_source": source,
            "log": None,
            "slots": list(st["slots"]),
            "ctx": ctx,
            # 无 task_log 能力时前端落到 SglangStateCard，该卡读 engine.kv 画占用条；
            # 与 ninfer 同一做法（同一份数据，ctx 口径仍由 spec.ctx_kind 决定标题）。
            "kv": dict(ctx),
            "cache_hit_rate": st.get("cache_hit_rate"),
            "cache_hit_source": st.get("cache_hit_source"),
            "queue": dict(st["requests"]),
            "speculative": dict(st["speculative"]),
            "server": dict(st["server"]),
        }

    def portal_extra(self, block: Dict[str, Any]) -> Dict[str, Any]:
        q = block.get("queue") or {}
        if q.get("waiting") is None:
            return {}
        return {"queued": q["waiting"]}


class BasaltEngine(StrataEngine):
    """Basalt（jesdga95/basalt，fork 自 Strata）：HTTP 面同源，仅显示名/类型不同。"""

    type_name = "basalt"
    display_name = "Basalt"
