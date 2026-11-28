"""llama灵境 FastAPI 入口。

- 单进程 :8000（env PORT 可配置）；lifespan 启动/停止 MonitorRegistry。
- 托管 frontend/dist（SPA fallback → index.html）。
- 日志：stdout + logs/llamalens.log（INFO）。
- 兼容 Python 3.9。
"""
import asyncio
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import sys
import threading
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse

from .api import router as api_router
from .efficiency import router as efficiency_router
from .playground import router as playground_router
from .config import AppConfig, GlobalConfig, load_config
from .ctl import perm
from .ctl.errors import ApiError, api_error_handler
from .ctl.hostsync import import_from_yaml_if_empty, load_hosts_from_db
from .ctl.main import ctl_routers, init_ctl, shutdown_ctl
from .history import HistoryStore, HistoryWriter
from .monitor import MonitorRegistry
from .ws import router as ws_router
from .ctl.routers.terminal import ws_router as ctl_terminal_ws_router
from .gateway import data_router as gateway_data_router, admin_router as gateway_admin_router
from .power import PowerScheduler
from .power.api import router as power_router
from .power.store import PowerStore

log = logging.getLogger("llmlens.main")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))



class _AsyncStreamHandler(logging.Handler):
    """控制台日志处理器：后台线程写 stderr，有界队列，满时丢弃最旧记录。

    事件循环线程绝不能阻塞在控制台输出上：当终端停止读取（如用户长时间
    离开、pty 缓冲区写满）时，同步 write() 会阻塞整个事件循环，导致所有
    HTTP/WS 请求挂起（页面刷新卡死）。
    """

    def __init__(self, stream, maxsize: int = 200):
        super().__init__()
        self._stream = stream
        self._queue: "queue.Queue" = queue.Queue(maxsize=maxsize)
        self._thread = threading.Thread(target=self._run, name="log-console", daemon=True)
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            try:
                self._queue.get_nowait()  # 丢弃最旧，保留最新
                self._queue.put_nowait(record)
            except queue.Full:
                pass

    def _run(self) -> None:
        while True:
            record = self._queue.get()
            try:
                self._stream.write(self.format(record) + "\n")
                self._stream.flush()
            except Exception:
                pass


def setup_logging(base_dir: str) -> None:
    log_dir = os.path.join(base_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    if not root.handlers:
        root.setLevel(logging.INFO)
        sh = _AsyncStreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)
        # 轮转：单文件 10MB × 4 份（含当前），防止长期运行日志无限增长
        fh = RotatingFileHandler(os.path.join(log_dir, "llamalens.log"), encoding="utf-8",
                                 maxBytes=10 * 1024 * 1024, backupCount=3)
        fh.setFormatter(fmt)
        root.addHandler(fh)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    # httpx 每次请求打一行 INFO（每秒轮询），是日志量与终端缓冲压力的主要来源，降为 WARNING
    logging.getLogger("httpx").setLevel(logging.WARNING)


def create_app(base_dir: Optional[str] = None) -> FastAPI:
    """创建 FastAPI 应用（轻量：不加载配置 / 不初始化 DB / 不启动监控）。

    重初始化（配置加载、主机导入、历史存储、监控注册）全部延迟到 lifespan，
    import 本模块无副作用，便于单元测试与多实例创建。
    """
    base_dir = base_dir or BASE_DIR
    setup_logging(base_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.loop = asyncio.get_running_loop()

        # 配置加载（config.yaml 缺失时用默认全局配置；主机列表以数据库为准）
        try:
            app_cfg = load_config(base_dir)
        except FileNotFoundError:
            log.warning("config/config.yaml 不存在，使用默认全局配置（主机列表以数据库为准）")
            app_cfg = AppConfig(global_cfg=GlobalConfig(), hosts=[])

        # 主机统一存数据库：初始化 → 首次从配置文件导入（可选）→ 从 DB 加载。
        # 测试闸内禁装活主机（conftest 置位）：真实 config.yaml 的 5 台会被 import
        # 进临时库并逐台起 poller——不可达主机每台白等 SSH 超时，15 个 TestClient
        # 文件 × 一轮 = 全量套件 400s+ 纯等待（2026-11-18 --durations 实锤）。
        _no_pollers = os.environ.get("LLAMA_TEST_DISABLE_POLLERS") == "1"
        init_ctl()
        imported = 0 if _no_pollers else import_from_yaml_if_empty(app_cfg)
        if imported:
            log.info("已从配置文件一次性导入 %d 台主机（主机管理在界面维护）", imported)
        # 仍走 load_hosts_from_db：临时库里表本来就是空（禁的是 yaml 灌入），
        # 而网关等测试要自行 INSERT 主机行再由 lifespan 装载进 registry。
        app_cfg.hosts = load_hosts_from_db(app_cfg.global_cfg)
        if _no_pollers:
            # 测试闸：关 history（真 4.2M 行库的 open+回填+retention 是白等大项）
            # 与 PowerScheduler（见下方 start 处）。gateway/power 库仍按 base_dir 走
            # （gateway 测试自带 per-用例临时 base_dir，隔离本就对，勿改成共享文件）。
            app_cfg.global_cfg.history_enabled = False

        # 历史持久化（SQLite 两级存储；enabled=false 时退回纯内存）
        history_store = None
        history_writer = None
        if app_cfg.global_cfg.history_enabled:
            db_path = app_cfg.global_cfg.history_db_path
            if not os.path.isabs(db_path):
                db_path = os.path.join(base_dir, db_path)
            try:
                history_store = HistoryStore(db_path)
                history_writer = HistoryWriter(
                    history_store,
                    flush_interval=app_cfg.global_cfg.history_flush_interval,
                    raw_days=app_cfg.global_cfg.history_raw_days,
                    agg_days=app_cfg.global_cfg.history_agg_days,
                    events_days=app_cfg.global_cfg.history_events_days,
                )
                log.info("历史存储已启用: %s（原始 %dd / 聚合 %dd / 事件 %dd）",
                         db_path, app_cfg.global_cfg.history_raw_days,
                         app_cfg.global_cfg.history_agg_days,
                         app_cfg.global_cfg.history_events_days)
            except Exception:
                log.exception("历史存储初始化失败，退回纯内存模式")
                history_store, history_writer = None, None

        registry = MonitorRegistry(app_cfg, history_writer)
        app.state.registry = registry
        app.state.history = history_store

        # 统一网关（透明入口 + 模型亲和路由 + 治理观测，详见 docs/07）
        gateway_state = None
        if app_cfg.gateway.enabled:
            from .gateway.store import GatewayStore, GatewayWriter
            from .gateway.images import ImageStore, images_db_path
            gw_db = app_cfg.gateway.db_path
            if not os.path.isabs(gw_db):
                gw_db = os.path.join(base_dir, gw_db)
            gw_archive_dir = app_cfg.gateway.archive_dir
            if not os.path.isabs(gw_archive_dir):
                gw_archive_dir = os.path.join(base_dir, gw_archive_dir)
            try:
                gw_store = GatewayStore(gw_db, archive_dir=gw_archive_dir)
                gw_images = ImageStore(images_db_path(gw_db))
                gw_writer = GatewayWriter(gw_store, flush_interval=2.0,
                                          budget_bytes=app_cfg.gateway.queue_budget_bytes,
                                          audit_days=app_cfg.gateway.audit_retention_days,
                                          trace_days=app_cfg.gateway.trace_retention_days,
                                          threshold_mb=app_cfg.gateway.archive_threshold_mb,
                                          images=gw_images)
                from .ctl import database as ctl_db
                excluded = {r["mid"] for r in
                            ctl_db.query("SELECT mid FROM hosts WHERE gateway_excluded = 1 AND mid != ''")}
                # 路由策略：config.yaml 为底，gateway.db 里的动态开关优先（重启保留）
                strategy = {
                    "affinity": app_cfg.gateway.affinity,
                    "same_model_lb": app_cfg.gateway.same_model_lb,
                    "cross_model_fallback": app_cfg.gateway.cross_model_fallback,
                    "fallback_rules": app_cfg.gateway.fallback_rules,
                }
                db_strategy = gw_store.get_kv("strategy")
                if isinstance(db_strategy, dict):
                    strategy.update(db_strategy)
                # 模型单价：config.yaml 为底，gateway.db 里的 UI 配置优先（重启保留）
                model_prices = dict(app_cfg.gateway.model_prices or {})
                db_prices = gw_store.get_kv("model_prices")
                if isinstance(db_prices, dict):
                    model_prices = db_prices
                gateway_state = {
                    "enabled": True,
                    "store": gw_store,
                    "writer": gw_writer,
                    "images": gw_images,
                    "registry": registry,
                    "default_host": app_cfg.gateway.default_host,
                    "excluded": excluded,
                    "strategy": strategy,
                    "model_prices": model_prices,
                    "model_prices_user": gw_store.get_kv("model_prices_user") or {},
                    "monthly_limits": gw_store.get_kv("monthly_limits") or {},
                    "rate_limit": gw_store.get_kv("rate_limit") or {},
                    "monthly": None, "monthly_ts": 0.0,
                    "analytics_path": os.path.join(gw_archive_dir, "analytics.db"),
                }
                log.info("统一网关已启用: %s (default_host=%s)",
                         gw_db, app_cfg.gateway.default_host or "(无)")
            except Exception:
                log.exception("网关初始化失败，网关功能不可用")
        app.state.gateway = gateway_state

        # 功耗模块（idlehub 能力迁移）：策略/夜间报告数据独立库 data/power.db；
        # 调度器不重复 SSH 采集，直接读 SshPoller 共享输出；
        # power_* 事件复用历史库 events 表（history 未启用时仅审计表留痕）。
        power_store = None
        power_scheduler = None
        try:
            power_store = PowerStore(os.path.join(base_dir, "data", "power.db"))

            def _power_event_sink(mid: str, ev: dict) -> None:
                if history_writer is not None:
                    history_writer.enqueue_event(mid, ev)

            power_scheduler = PowerScheduler(registry, power_store, history_store,
                                             event_sink=_power_event_sink,
                                             timezone=app_cfg.power.timezone)
        except Exception:
            log.exception("功耗模块初始化失败，功耗功能不可用")
        app.state.power = power_scheduler
        app.state.power_store = power_store

        # 空闲终端会话回收：终端会话名存在浏览器 localStorage，换浏览器 / 清缓存之后，
        # 远端那批 llama-* tmux 会话就再没人引用，只会一直堆在主机上（判定与护栏见
        # ctl/terminal_reaper.py 的 docstring）。
        terminal_reaper = None
        try:
            from .ctl.terminal_reaper import TerminalReaper
            terminal_reaper = TerminalReaper()
        except Exception:
            log.exception("终端会话回收初始化失败，空闲终端会话不会自动清理")
        app.state.terminal_reaper = terminal_reaper

        # 启动时从历史 DB 回填环形缓冲：容器重启后内存缓冲为空，短窗口（≤1h）
        # 否则只能看到重启后的数据。回填最近 1h，消除缺口（一次性、启动前完成）。
        if history_store is not None:
            for m in registry.monitors.values():
                m.backfill_from_store(history_store)

        log.info("LLMLens 启动：端口 %d，主机 %s", app_cfg.port,
                 [h.id for h in app_cfg.hosts] or "(无)")
        await registry.start()
        if power_scheduler is not None and not _no_pollers:
            # 测试闸不起调度循环：shutdown 等当前 tick（≤20s）× 每个 TestClient 实例
            # = 旧全量闸的最大一笔白等；路由功能不受影响（调度对象仍在，只是不转）。
            await power_scheduler.start()
        if terminal_reaper is not None:
            await terminal_reaper.start()
        try:
            yield
        finally:
            if terminal_reaper is not None:
                await terminal_reaper.stop()
            if power_scheduler is not None:
                await power_scheduler.stop()
            if power_store is not None:
                power_store.close()
            await registry.stop()
            if gateway_state is not None:
                gateway_state["writer"].close()
                gateway_state["store"].close()
                log.info("统一网关已停止")
            if history_writer is not None:
                history_writer.close()
            if history_store is not None:
                history_store.close()
            shutdown_ctl()
            log.info("LLMLens 已停止")

    app = FastAPI(title="LLMLens", lifespan=lifespan)
    # P2 权限守卫：UI 面全部过 perm.guard（auth 关闭时零开销直通）。
    # 不挂：ws_router（WS 信封不同，ws.py 内联 can_page/host_visible）、
    # gateway_data（数据面走 API key，不经会话权限）。
    # ctl_terminal_ws_router：terminal.py 里的两个 WS 端点（终端 shell / du 流）。
    # guard 是 HTTP 依赖（签名要 Request），挂到 WS 路由会 TypeError→握手 500（r4-G4）；
    # 权限在 handler 内联（terminal=admin，du=host 可见，r4-G5），别把它挪回 guard 组。
    # gateway_admin 必须挂：guard 对 /api/gateway/* 按二级页面点收口
    #（网关 keys/观测/归档/分析各组接口），handler 层 key 归属与 _require_admin 是第二层墙。
    _guard = [Depends(perm.guard)]
    app.include_router(api_router, dependencies=_guard)
    app.include_router(efficiency_router, dependencies=_guard)
    app.include_router(playground_router, dependencies=_guard)
    app.include_router(ws_router)
    app.include_router(ctl_terminal_ws_router)
    app.include_router(gateway_data_router)
    app.include_router(gateway_admin_router, dependencies=_guard)
    app.include_router(power_router, dependencies=_guard)
    for r in ctl_routers:
        app.include_router(r, dependencies=_guard)
    app.add_exception_handler(ApiError, api_error_handler)

    dist = os.path.join(base_dir, "frontend", "dist")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str):
        if full_path.startswith(("api/", "ws/")) or full_path in ("api", "ws"):
            raise HTTPException(status_code=404)
        if full_path:
            dist_real = os.path.realpath(dist)
            candidate = os.path.realpath(os.path.join(dist, full_path))
            # 防路径穿越：只允许服务 dist 目录内的文件
            if candidate.startswith(dist_real + os.sep) and os.path.isfile(candidate):
                headers = None
                if full_path.startswith("assets/"):
                    # 带 hash 的构建产物可长期缓存
                    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
                return FileResponse(candidate, headers=headers)
        index = os.path.join(dist, "index.html")
        if os.path.isfile(index):
            # index.html 禁止缓存：否则新部署后浏览器仍引用旧 JS（改完不生效）
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(
            "前端尚未构建：cd frontend && npm install && npm run build（或运行 ./run.sh）")

    return app


app = create_app()
