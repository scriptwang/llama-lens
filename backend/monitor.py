"""HostMonitor / MonitorRegistry。

- HostMonitor：每台主机一个独立监控单元（采集 + 缓冲 + 事件 + 快照），一台故障不影响其他主机。
- 1s tick：速度来源优先级（日志 tg_3s > /slots 差分）→ 写引擎环形缓冲 → 生成快照（含 alerts）。
- MonitorRegistry：管理所有 HostMonitor，提供门户摘要。
- 兼容 Python 3.9。
"""
import asyncio
import logging
import json
import re
import time
from typing import Any, Dict, List, Optional

from .alerts import evaluate_alerts
from .config import AppConfig, GlobalConfig, HostConfig
from .events import EventDetector
from .diff import DiffEngine
from .engine import create_engine
from .engine.detect import Detection, detect_engine
from .engine.httpbase import EngineHttp
from .history import ENGINE_SERIES, HOST_SERIES   # HOST_SERIES 单一来源在 history.py（曾在此重复定义，加列时漏改出过 bug）
from .engine.spec import PLACEHOLDER_ENGINE_TYPE, is_auto
from .store import RingBuffer, downsample, insert_breaks, bucket_mean
from .pollers.ssh_conn import SshConnection
from .pollers.ssh_host import SshPoller

log = logging.getLogger("llmlens.monitor")

GPU_PREFIXES = ("gpu_util_", "gpu_mem_", "gpu_temp_", "gpu_power_")

# 分片模型（GGUF `*-NNNNN-of-MMMMM.gguf`）：引擎 file_size 只报加载的那一片（2080ai
# 实测 54.8G=片1，全量 83.6G=片1+片2——用户实报「要看模型目录不是某一个分片」）。
# 全量按模型索引（models_cache 扫盘逐文件）聚合同组全部片；索引缺/未扫则回落引擎单片值。
_SHARD_RE = re.compile(r"^(.+)-(\d+)-of-(\d+)(\.[A-Za-z0-9]+)$")
_size_cache: Dict[str, tuple] = {}   # path -> (monotonic 过期时刻, total_size)，换路径自然失效


def model_total_size(cfg_id: str, path: Optional[str], engine_size: Optional[int]) -> Optional[int]:
    if not path:
        return engine_size
    m = _SHARD_RE.match(path.rsplit("/", 1)[-1])
    if not m:
        return engine_size   # 非分片：引擎单文件值即全量（tvai .basalt pack 实测正确）
    now = time.monotonic()
    hit = _size_cache.get(path)
    if hit and now < hit[0]:
        return hit[1]
    total = engine_size
    ok = False
    try:
        from .ctl.database import query_one
        hrow = query_one("SELECT id FROM hosts WHERE mid = ?", (cfg_id,))
        mrow = query_one("SELECT payload FROM models_cache WHERE host_id = ?", (hrow["id"],)) if hrow else None
        if mrow:
            base, n_of, ext = re.escape(m.group(1)), m.group(3), m.group(4)
            dpath = path.rsplit("/", 1)[0] + "/"
            shard = re.compile(base + r"-\d+-of-" + n_of + re.escape(ext) + r"$")
            s = n = 0
            for row in json.loads(mrow["payload"]):
                p = row.get("path") or ""
                if p.startswith(dpath) and shard.match(p[len(dpath):]):
                    s += int(row.get("size") or 0)
                    n += 1
            if n >= 2:
                total = s
                ok = True
    except Exception:
        log.warning("模型分片聚合失败，回落引擎单片值: %s", path)
    # 成功缓存 600s（换路径自然失效）；失败只缓存 30s，索引/锁瞬时不可用不该毒害 10 分钟
    _size_cache[path] = (now + (600 if ok else 30), total)
    return total


def engine_of(snap: Dict[str, Any]) -> Dict[str, Any]:
    """取快照里的引擎块。

    多引擎改造前这个块叫 "llama"，改造后统一成 "engine"（见 _build_snapshot）。
    旧调用点写 `snap.get("llama")` 不会报错，只会静默拿到 {} —— 表现是
    「引擎永远离线、模型名永远空」，所以所有读取必须走这里。
    保留 "llama" 回退只为兼容可能存在的旧快照消费方。
    """
    if not isinstance(snap, dict):
        return {}
    blk = snap.get("engine")
    if not isinstance(blk, dict):
        blk = snap.get("llama")
    return blk if isinstance(blk, dict) else {}


class HostMonitor:
    def __init__(self, cfg: HostConfig, global_cfg: GlobalConfig, writer=None):
        self.cfg = cfg
        self.global_cfg = global_cfg
        self.writer = writer
        self.events = EventDetector(sink=self._event_sink)
        self.events.set_notify_sink(self._notify_sink)
        self.diff = DiffEngine()
        self.ring_engine = RingBuffer(global_cfg.engine_points, sink=self._engine_sink)
        self.ring_host = RingBuffer(global_cfg.host_points, sink=self._host_sink)
        self.ssh = SshConnection(cfg.ssh, self.events, cfg.id)
        # engine_type=auto：构造适配器时还没有探测结果，先挂占位规格（PLACEHOLDER，
        # 只决定探活路径与默认端口；界面不拿它当身份，认不出就显示「未识别」），
        # start() 里探测到真类型后由 _swap_engine 换掉。
        self._auto = is_auto(cfg.engine.type)
        self.detect: Optional[Detection] = None
        self._last_detect = 0.0
        # 未识别事件只在状态跳变时发一次，否则每 60s 重探就会往事件表里灌水
        self._unidentified_emitted = False
        # 进程身份（端口反查）变化时才记一条日志，避免每 2s 刷屏
        self._identity_key: Optional[tuple] = None
        # 自动重探用的进程身份快照：变了就立刻重探（换服务的即时信号）
        self._identity_sig: Optional[tuple] = None
        if self._auto:
            log.info("[%s] engine_type=auto：按端口 %d 探测推理引擎", self.cfg.id, cfg.engine.port)
            cfg.engine.type = PLACEHOLDER_ENGINE_TYPE
        self.engine = create_engine(cfg, self.events, self.ssh, self.ring_engine)
        self.ssh_poller = SshPoller(cfg, self.ssh, self.diff, self.ring_host, self.events)
        self._tasks: List[asyncio.Task] = []
        self._snapshot: Optional[Dict[str, Any]] = None
        self._stopped = False
        self._ws_hub = None  # 主机 WS fanout（ws.py 创建，stop 时关闭）

    # ------------------------------------------------------------------
    def _engine_sink(self, name: str, ts: float, value) -> None:
        if self.writer is not None:
            self.writer.enqueue_engine(self.cfg.id, ts, name, value)

    def _host_sink(self, name: str, ts: float, value) -> None:
        if self.writer is not None:
            self.writer.enqueue_host(self.cfg.id, ts, name, value)

    def _notify_sink(self, ev: Dict[str, Any]) -> None:
        """状态变化事件 → webhook 推送（未启用/未配置时直接跳过）。"""
        cfg = self.cfg
        if not (cfg.notify_enabled and cfg.notify_url):
            return
        from .notify import send_async
        # engine_up/down 为当前事件类型；llama_up/down 是历史行（改名前入库），保留映射
        title = {"alert": "阈值告警",
                 "engine_up": "引擎上线", "engine_down": "引擎离线",
                 "llama_up": "引擎上线", "llama_down": "引擎离线",
                 "ssh_up": "SSH 重连", "ssh_down": "SSH 断开"}.get(ev.get("type"), ev.get("type", "事件"))
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(send_async(
                cfg.notify_type, cfg.notify_url, cfg.name,
                ev.get("level", "info"), title, ev.get("msg", "")))
        except RuntimeError:
            pass  # 无事件循环（测试环境）时跳过

    def _event_sink(self, ev: Dict[str, Any]) -> None:
        if self.writer is not None:
            self.writer.enqueue_event(self.cfg.id, ev)

    # ------------------------------------------------------------------
    async def start(self) -> None:
        log.info("[%s] HostMonitor 启动", self.cfg.id)
        if self._auto:
            # auto：先按端口探测再干活（判定维度是 地址+端口，不是人填的类型）
            await self._resolve_engine()
        self._tasks = [
            asyncio.create_task(self.engine.start()),
            asyncio.create_task(self.ssh_poller.start()),
            asyncio.create_task(self._tick_loop()),
        ]
        if self._auto:
            self._tasks.append(asyncio.create_task(self._auto_recheck_loop()))

    async def stop(self) -> None:
        self._stopped = True
        if self._ws_hub is not None:
            self._ws_hub.close()
            self._ws_hub = None
        self.ssh_poller.stop()
        for t in self._tasks:
            t.cancel()
        await self.engine.stop()
        await self.ssh.close()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # ------------------------------------------------------------------
    # 引擎类型自动识别（engine_type=auto）
    # 一个端口只可能跑一个引擎；类型由 (地址, 端口) 探测得出，不由人在表单里选。
    # ------------------------------------------------------------------
    def _detect_http(self) -> EngineHttp:
        ecfg = self.cfg.engine
        host = (ecfg.host or "").strip() or self.cfg.ssh.host
        return EngineHttp(host, int(ecfg.port or 0), timeout=ecfg.timeout, api_key=ecfg.api_key)

    async def _resolve_engine(self) -> Optional[Detection]:
        """探测端口上的引擎；认不出来就保持占位适配器并持续重试。"""
        ecfg = self.cfg.engine
        det = None
        http = self._detect_http()
        self._last_detect = time.time()
        try:
            # 端口反查到的进程身份是最强判据（comm/exe/--engine-bin/-m 模块名），
            # SSH 还没连上时 identity 为空，自动退化为纯 HTTP 探测。
            det = await detect_engine(http, self.ssh_poller.identity or None)
        except Exception:
            log.exception("[%s] 引擎探测异常", self.cfg.id)
        finally:
            await http.close()

        if det is None:
            self.detect = None
            if not self._unidentified_emitted:
                self._unidentified_emitted = True
                log.warning("[%s] %s:%d 认不出推理引擎（占位探活中，未认定类型，每 60s 重探）",
                            self.cfg.id, self.cfg.ssh.host, ecfg.port)
                self.events.emit(time.time(), "warn", "engine_unidentified",
                                 "端口 %d 无引擎自证；仅占位探活，未认定类型；"
                                 "可在主机表单里手动指定类型" % ecfg.port)
            return None

        self.detect = det
        self._unidentified_emitted = False
        log.info("[%s] 端口 %d 识别为 %s：%s", self.cfg.id, ecfg.port, det.type, det.evidence)
        if det.type != self.engine_type():
            await self._swap_engine(det)
        return det

    def engine_type(self) -> str:
        """当前适配器实际使用的引擎类型。"""
        return getattr(self.engine.spec, "type", "") if self.engine is not None else ""

    async def _swap_engine(self, det: Detection) -> None:
        """探测结论与当前适配器不一致 → 换适配器（端口上换了引擎时的自愈路径）。"""
        old = self.engine
        self.cfg.engine.type = det.type
        new = create_engine(self.cfg, self.events, self.ssh, self.ring_engine)
        self.engine = new
        if old is not None:
            try:
                await old.stop()
            except Exception:
                log.exception("[%s] 旧引擎适配器停止失败", self.cfg.id)
        asyncio.create_task(new.start())
        self.events.emit(time.time(), "info", "engine_detected",
                         "端口 %d 识别为 %s（%s）" % (self.cfg.engine.port, det.type, det.evidence))

    async def _auto_recheck_loop(self) -> None:
        """定期重探：识别过 != 永远作数。

        旧逻辑有一条「已识别且在线 → 不再探测」的捷径，被 2026-11-12 现实打脸：
        用户把 8080 上的 basalt 换成 ninfer 又换回来，端口没断过线，顶栏就抱着
        旧结论不放（用户原话：「我切换了服务上面还是旧的，这不扯淡」）。
        现在无条件每 60s 至少重探一次；端口进程身份（pid/comm/argv0/exe/
        engine_bin/module）一变，不等节流窗口，下一拍立刻重探——换服务后徽章
        该在秒级跟上，而不是等一次偶然的离线。
        """
        while not self._stopped:
            await asyncio.sleep(10)
            if self._stopped:
                return
            try:
                ident = self.ssh_poller.identity or {}
                sig = (ident.get("pid"), ident.get("comm"), ident.get("argv0"),
                       ident.get("exe"), ident.get("engine_bin"), ident.get("module"))
                ident_changed = (self._identity_sig is not None
                                 and sig != self._identity_sig and any(sig))
                # 开机竞态（2026-11-13 tvai 实锤）：首探跑在 SSH 端口反查之前，没有
                # 进程自证可喂，只能按 HTTP 形状判——ninfer 照抄 llama 的 /props+/slots
                # 就被判成 llama_cpp，徽章错挂到下个节流周期才换（17:20:48 身份到位，
                # 17:21:47 才纠正，顶满 60s）。身份首次到位不等节流，立刻重判。
                prev_had_ident = bool(any(self._identity_sig)) if self._identity_sig else False
                self._identity_sig = sig
                if (not ident_changed and not (any(sig) and not prev_had_ident)
                        and time.time() - self._last_detect < 60):
                    continue
                await self._resolve_engine()
            except Exception:
                log.exception("[%s] 引擎重探失败", self.cfg.id)

    # ------------------------------------------------------------------
    # 进程身份（进程名 / systemd 单元 / journal 单元）同样以端口为准
    # 主机表里这些字段留空 = 不写死。SshPoller 已在 OS 侧按引擎端口反查出 pid、
    # comm 和 cgroup 里的 unit（见 pollers/ssh_host.py 的 ==PIDMETA== 段），
    # 这里只把它接到"必须由本进程拼命令行"的地方：journalctl -u 的单元名。
    # ------------------------------------------------------------------
    def _apply_process_identity(self) -> None:
        ident = self.ssh_poller.identity or {}
        pid = ident.get("pid")
        comm = (ident.get("comm") or "").strip()
        unit = (ident.get("unit") or "").strip()
        key = (pid, comm, unit, ident.get("psrc"))
        if pid and key != self._identity_key:
            self._identity_key = key
            log.info("[%s] 引擎进程身份：pid=%s（按%s） comm=%s unit=%s",
                     self.cfg.id, pid, ident.get("psrc") or "?", comm or "?", unit or "(非 systemd)")
        if not unit or ident.get("unit_source") == "config":
            return                      # 表单显式填了 unit，反查结果只作对照，不覆盖人填的值
        if self.cfg.log.source != "journal" or (self.cfg.log.unit or "").strip():
            return                      # file 源不用 unit；人填了也以人填的为准
        journal_unit = unit[:-len(".service")] if unit.endswith(".service") else unit
        lp = getattr(self.engine, "log_poller", None)
        if lp is None:
            # 非 llama.cpp 适配器不做日志跟随；journal 读取方（体检错误日志）按快照里的身份现取
            self.cfg.log.unit = journal_unit
            return
        lp.set_unit(journal_unit)       # 内部会改 cfg.log.unit 并强制重连 -f 流

    # ------------------------------------------------------------------
    async def _tick_loop(self) -> None:
        interval = self.global_cfg.push_interval
        while not self._stopped:
            await asyncio.sleep(interval)
            try:
                now = time.time()
                gen, prompt, source = self.engine.speeds()
                # 离线时写 None（未知）而非 0，历史曲线出现断点而不是假零线
                online = self.engine.online
                self.ring_engine.push("gen_speed", now, gen if online else None)
                self.ring_engine.push("prompt_speed", now, prompt if online else None)
                self._apply_process_identity()
                self._snapshot = self._build_snapshot(gen, prompt, source)
                # 上下文占用 1s 采样（取自合并后快照的 engine 块）；
                # 任务结束点由 LogPoller 另行写入（权威值），离线写 None 形成断点
                ctx_used = (self._snapshot["engine"].get("ctx") or {}).get("used")
                self.ring_engine.push("ctx_used", now, ctx_used if online else None)
                # 引擎专属时序项（如 SGLang 投机接受长度）
                for name, value in (self.engine.ring_extras() or {}).items():
                    self.ring_engine.push(name, now, value if online else None)
            except Exception:
                log.exception("[%s] tick 失败", self.cfg.id)

    # ------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        if self._snapshot is None:
            gen, prompt, source = self.engine.speeds()
            self._snapshot = self._build_snapshot(gen, prompt, source)
        return self._snapshot

    def _build_snapshot(self, gen: float, prompt: float, source: str) -> Dict[str, Any]:
        now = time.time()
        hm = self.ssh_poller.metrics
        block = self.engine.snapshot_block(hm, gen, prompt, source)
        # 分片模型体量归一在此一处：卡片、详情 WS、告警全消费这个块，
        # 各端再各自聚合会口径打架（详情页曾显示单片 51.1GiB ≠ 卡片 83.6G）。
        _mdl = block.get("model")
        if isinstance(_mdl, dict) and _mdl.get("path"):
            _mdl["file_size"] = model_total_size(self.cfg.id, _mdl["path"], _mdl.get("file_size"))
        if self._auto:
            # auto 主机把「怎么认出来的」带出去：顶栏类型徽章、主机表单的【检测】都读这几个键
            block = dict(block)
            block["type_auto"] = True
            block["detected_type"] = self.detect.type if self.detect else None
            block["detect_evidence"] = (self.detect.evidence if self.detect
                                        else "端口无引擎自证（未识别，每 60s 重探）")
            if self.detect is None:
                # 认不出就不装懂：占位适配器是 llama.cpp，但界面不该因此声称它是 llama.cpp
                block["display"] = "未识别"

        # all_services 仅供 /api/services/state 复用（不进快照，避免 WS 每秒多推全量服务状态）
        host_metrics = {k: v for k, v in hm.items() if k not in ("_model_sizes", "all_services")}
        if isinstance(host_metrics.get("process"), dict) and self.engine.process_flags:
            host_metrics["process"] = dict(host_metrics["process"])
            host_metrics["process"]["flags"] = self.engine.process_flags
        # 上次内存/显存测速结果挂进快照（WS 与 REST 同一来源；函数内 import 防环）
        from . import stress as _stress
        _stress.attach_results(self.cfg.id, host_metrics)

        # 进程卡标题：表单没写死进程名时，用端口反查到的真实进程名，不猜 llama-server
        ident = hm.get("process_identity") or {}
        if not block.get("process_match"):
            comm = (ident.get("argv0") or ident.get("comm") or "").strip()
            if comm:
                block = dict(block)
                block["process_match"] = comm.rsplit("/", 1)[-1]
                block["process_match_kind"] = ident.get("psrc") or "port"

        snap = {
            "ts": now,
            "host": {"id": self.cfg.id, "name": self.cfg.name},
            "engine": block,
            "host_metrics": host_metrics,
            "events": self.events.list(50),
        }
        snap["alerts"] = evaluate_alerts(self.cfg.thresholds, block, host_metrics)
        # 阈值穿越事件（级别变化：升级/恢复）
        self.events.check_alerts(snap["alerts"])
        return snap

    # ------------------------------------------------------------------
    def history(self, window_s: int) -> Dict[str, Any]:
        now = time.time()
        series: Dict[str, Any] = {}

        def add(ring: RingBuffer, name: str) -> None:
            # 缺口补 None 断点：ring 在失联期不推点，稀疏点直接相连会画假连线（步距自估）
            pts = insert_breaks(downsample(ring.window(name, window_s, now), 600))
            if pts:
                series[name] = {"ts": [t for t, _ in pts], "values": [v for _, v in pts]}

        for name in ENGINE_SERIES:      # 环形序列白名单唯一来源（history.py）
            add(self.ring_engine, name)
        for name in HOST_SERIES:
            add(self.ring_host, name)
        for name in self.ring_host.names():
            if name.startswith(GPU_PREFIXES):
                add(self.ring_host, name)
        return {"window": window_s, "series": series}

    def backfill_from_store(self, store) -> None:
        """启动时从历史 DB 回填环形缓冲，消除容器重启后短窗口（≤1h）的数据缺口。

        只回填最近 max(ring.maxlen, 3600) 秒的原始数据；deque 的 maxlen 会自动
        截断为最新的一段，保证环形缓冲装满最近 1h。不触发 sink（避免重复写库）。
        """
        if store is None:
            return
        now = int(time.time())
        try:
            t0_engine = now - max(self.ring_engine.maxlen, 3600)
            erows = store.query_engine(self.cfg.id, t0_engine, now)
            if erows:
                self.ring_engine.load("gen_speed", [(r[0], r[1]) for r in erows])
                self.ring_engine.load("prompt_speed", [(r[0], r[2]) for r in erows])
                self.ring_engine.load("ctx_used", [(r[0], r[3]) for r in erows])
                self.ring_engine.load("mtp_acceptance", [(r[0], r[4]) for r in erows])

            t0_host = now - max(self.ring_host.maxlen, 3600)
            hrows = store.query_host(self.cfg.id, t0_host, now)
            if hrows:
                for i, name in enumerate(HOST_SERIES):
                    self.ring_host.load(name, [(r[0], r[i + 1]) for r in hrows])
                gpu_acc: Dict[str, List] = {}
                for r in hrows:
                    raw = r[14]
                    if not raw:
                        continue
                    try:
                        data = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    for idx, g in data.items():
                        for key, prefix in (("util", "gpu_util_"), ("mem", "gpu_mem_"),
                                            ("temp", "gpu_temp_"), ("power", "gpu_power_")):
                            v = g.get(key)
                            if v is not None:
                                gpu_acc.setdefault(prefix + idx, []).append((r[0], v))
                for name, pts in gpu_acc.items():
                    self.ring_host.load(name, pts)
        except Exception:
            log.exception("[%s] 历史回填失败", self.cfg.id)

    def events_list(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.events.list(limit)

    # ------------------------------------------------------------------
    def portal_summary(self) -> Dict[str, Any]:
        snap = self.snapshot()
        ll = snap["engine"]
        hm = snap["host_metrics"]
        model = ll.get("model") or {}
        mem = hm.get("mem") or {}
        gpus = []
        for g in hm.get("gpus") or []:
            gpus.append({
                "index": g.get("index", 0),
                "util_pct": g.get("util_pct"),
                "mem_pct": round(g["mem_used_mb"] / g["mem_total_mb"] * 100.0, 1)
                if g.get("mem_total_mb") else None,
                # 主页卡直读功耗/温度（二十一批）：limit 供 tooltip 与 85% 功耗着色
                "temp_c": g.get("temp_c"),
                "power_w": g.get("power_w"),
                "power_limit_w": g.get("power_limit_w"),
                # 显存绝对量（二十六批，用户点单「把关键信息展示一下」）：卡上显示 用/总
                "mem_used_mb": g.get("mem_used_mb"),
                "mem_total_mb": g.get("mem_total_mb"),
            })
        spark = bucket_mean(self.ring_engine.window("gen_speed", 60, time.time()), 30, time.time())
        alerts = snap.get("alerts", [])
        return {
            "id": self.cfg.id,
            "name": self.cfg.name,
            "online": ll.get("online", False),
            "engine_name": ll.get("display", ""),
            "engine_caps": ll.get("capabilities", []),
            "ssh_ok": hm.get("reachable", False),
            "model_name": model.get("name", ""),
            "n_params": model.get("n_params"),
            # 已加载模型的体量：分片合计已在 snapshot 块处归一（model_total_size），卡片直取；
            # n_params 仅 ninfer 类引擎有（llama props 不报），缺则不显
            "model_file_size": model.get("file_size"),
            "gen_speed_tps": ll.get("gen_speed_tps", 0.0),
            # prefill 速率（prompt tokens/s，ninfer/basalt/vllm metrics 有则带）：集群卡与 tok/s 同排展示
            "prompt_speed_tps": ll.get("prompt_speed_tps", 0.0),
            "speed_source": ll.get("speed_source", "api"),
            "gpus": gpus,
            "cpu_pct": (hm.get("cpu") or {}).get("usage_pct"),
            # 核数与内存绝对量（二十六批）：主页卡展示「16核 · 53/63G」这类关键信息
            "cpu_cores": (hm.get("cpu") or {}).get("cores"),
            "mem_total_mb": mem.get("total_mb"),
            "mem_used_mb": mem.get("used_mb"),
            "mem_pct": round(mem["used_mb"] / mem["total_mb"] * 100.0, 1) if mem.get("total_mb") else None,
            # 实时内存带宽（IMC 计数器 MiB/s）：首页卡 MEM 与 ⚡ 之间展示读/写 GB/s
            "mem_bw_supported": bool(mem.get("bw_supported")),
            "mem_bw_read_mib_s": mem.get("bw_read_mib_s"),
            "mem_bw_write_mib_s": mem.get("bw_write_mib_s"),
            "speed_spark": [[t, v] for t, v in spark],
            "alerts": alerts,
            "alerts_count": len([a for a in alerts if a["level"] == "danger"]),
        }


class MonitorRegistry:
    def __init__(self, app_cfg: AppConfig, writer=None):
        self.app_cfg = app_cfg
        self.writer = writer
        self.monitors: Dict[str, HostMonitor] = {}
        self._lock = asyncio.Lock()
        for h in app_cfg.hosts:
            self.monitors[h.id] = HostMonitor(h, app_cfg.global_cfg, writer)

    async def start(self) -> None:
        for m in self.monitors.values():
            await m.start()

    async def stop(self) -> None:
        for m in self.monitors.values():
            await m.stop()

    def get(self, host_id: str) -> Optional[HostMonitor]:
        return self.monitors.get(host_id)

    def list(self) -> List[Dict[str, Any]]:
        return [m.portal_summary() for m in self.monitors.values()]

    # ------------------------------------------------------------------
    # 运行时增删（主机管理 CRUD 触发）
    # ------------------------------------------------------------------
    async def add_host(self, cfg: "HostConfig") -> HostMonitor:
        """新增主机监控（幂等：已存在则先停旧再启新）。"""
        async with self._lock:
            old = self.monitors.pop(cfg.id, None)
            if old is not None:
                await old.stop()
            m = HostMonitor(cfg, self.app_cfg.global_cfg, self.writer)
            self.monitors[cfg.id] = m
            await m.start()
            log.info("HostMonitor 动态添加: %s", cfg.id)
            return m

    async def remove_host(self, host_id: str) -> bool:
        """移除主机监控；返回是否移除成功。"""
        async with self._lock:
            m = self.monitors.pop(host_id, None)
            if m is None:
                return False
            await m.stop()
            log.info("HostMonitor 动态移除: %s", host_id)
            return True

    async def restart_host(self, cfg: "HostConfig") -> HostMonitor:
        """监控配置变更后重建（等价 remove + add，持锁保证原子）。"""
        async with self._lock:
            old = self.monitors.pop(cfg.id, None)
            if old is not None:
                await old.stop()
            m = HostMonitor(cfg, self.app_cfg.global_cfg, self.writer)
            self.monitors[cfg.id] = m
            await m.start()
            log.info("HostMonitor 动态重建: %s", cfg.id)
            return m
