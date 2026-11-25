"""REST 路由（架构文档 §6.1）。"""
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from pydantic import BaseModel

from . import stress as stress_mod
from .ctl.routers.auth import get_current_user
from .monitor import MonitorRegistry
from .store import downsample, insert_breaks

router = APIRouter(prefix="/api")

# ≤3600 走内存环形缓冲；≤604800 走 SQLite 原始层；更长走 1m 聚合层
VALID_WINDOWS = (300, 900, 3600, 14400, 86400, 604800, 2592000, 7776000)
MEMORY_MAX_WINDOW = 3600
RAW_MAX_WINDOW = 604800

_ENGINE_COLS = {"gen_speed": 1, "prompt_speed": 2, "ctx_used": 3, "mtp_acceptance": 4,
               "accept_length": 5, "kv_pct": 6, "req_running": 7, "req_waiting": 8, "cache_hit": 9}
_HOST_COLS = {"cpu": 1, "mem_used": 2, "mem_buff_cache": 3, "swap_used": 4,
              "net_rx": 5, "net_tx": 6, "proc_cpu": 7,
              "load_1": 8, "load_5": 9, "load_15": 10,
              # 内存带宽（IMC 硬件计数器，MiB/s）；AMD/无 perf 机器无值
              "bw_read": 11, "bw_write": 12, "cpu_temp": 13}
_ENGINE_1M_COLS = {"gen_speed": 1, "prompt_speed": 3, "ctx_used": 4, "mtp_acceptance": 5,
                  "accept_length": 6, "kv_pct": 7, "req_running": 8, "req_waiting": 9, "cache_hit": 10}
_HOST_1M_COLS = {"cpu": 1, "mem_used": 2, "swap_used": 3,
                 "net_rx": 4, "net_tx": 5, "proc_cpu": 6,
                 "bw_read": 8, "bw_write": 9, "cpu_temp": 10}
_GPU_KEYS = (("util", "gpu_util_"), ("mem", "gpu_mem_"), ("temp", "gpu_temp_"),
             ("power", "gpu_power_"))
_GPU_1M_KEYS = (("util_avg", "gpu_util_"), ("mem_max", "gpu_mem_"),
                ("temp_max", "gpu_temp_"), ("power_avg", "gpu_power_"))


def _pts_out(pts: List[Tuple[float, Any]]) -> Dict[str, Any]:
    """ts 保留 0.1s、值保留 3 位小数：曲线图的像素分辨不出更多位数，
    但 JSON 字节数能少将近一半（2026-11-13 性能：history 一次 295KB 每 5s 一轮，
    全精度 double 是主要体积来源）。"""
    return {"ts": [round(t, 1) for t, _ in pts],
            "values": [(round(v, 3) if isinstance(v, float) else v) for _, v in pts]}


def _series_from_rows(rows: List[tuple], colmap: Dict[str, int]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for name, idx in colmap.items():
        pts = downsample([(r[0], r[idx]) for r in rows], 600)
        # 关机/失联缺口补 None 断点：稀疏行列直接相连会画出跨 7 小时的假斜线
        pts = insert_breaks(pts)
        if pts:
            out[name] = _pts_out(pts)
    return out


def _gpu_series(rows: List[tuple], json_idx: int, keys) -> Dict[str, Any]:
    acc: Dict[str, List] = {}
    for r in rows:
        raw = r[json_idx]
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for idx, g in data.items():
            for key, prefix in keys:
                v = g.get(key)
                if v is not None:
                    acc.setdefault(prefix + idx, []).append((r[0], v))
    # 与标量序列一致：降采样到 600 点（24h 原始层 8.6 万行 / 90d 聚合层 13 万行，
    # 不降采样会产生数 MB 的 JSON 并拖慢前端渲染）；缺口补 None 断点
    out: Dict[str, Any] = {}
    for name, pts in acc.items():
        pts = insert_breaks(downsample(pts, 600))
        out[name] = _pts_out(pts)
    return out


def _history_from_store(store, host_id: str, window: int,
                        t0: Optional[int] = None, t1: Optional[int] = None) -> Dict[str, Any]:
    now = int(time.time())
    if t1 is None:
        t1 = now
    if t0 is None:
        t0 = t1 - window
    series: Dict[str, Any] = {}
    if window <= RAW_MAX_WINDOW:
        tier = "raw"
        # 步长下推到 SQL：任意窗口都只取 ~600 行（24h 窗口从 8.6 万行降到 600 行）
        stride = max(1, window // 600)
        series.update(_series_from_rows(store.query_engine(host_id, t0, t1, stride), _ENGINE_COLS))
        hrows = store.query_host(host_id, t0, t1, stride)
        series.update(_series_from_rows(hrows, _HOST_COLS))
        series.update(_gpu_series(hrows, 14, _GPU_KEYS))
    else:
        tier = "1m"
        stride = max(1, window // 600)
        series.update(_series_from_rows(store.query_engine_1m(host_id, t0, t1, stride), _ENGINE_1M_COLS))
        hrows = store.query_host_1m(host_id, t0, t1, stride)
        series.update(_series_from_rows(hrows, _HOST_1M_COLS))
        series.update(_gpu_series(hrows, 7, _GPU_1M_KEYS))
    return {"window": window, "tier": tier, "series": series}


def _registry(request: Request) -> MonitorRegistry:
    return request.app.state.registry


def _monitor(request: Request, host_id: str):
    m = _registry(request).get(host_id)
    if m is None:
        raise HTTPException(status_code=404, detail="unknown host: %s" % host_id)
    return m


@router.get("/health")
async def panel_health(request: Request):
    # 公开端点：Docker 健康检查与面板存活探测用，不含敏感信息
    reg = _registry(request)
    hosts = {}
    for mid, m in reg.monitors.items():
        snap = m.snapshot()
        hosts[mid] = {
            "engine": snap["engine"]["type"],
            "engine_display": snap["engine"].get("display", ""),
            "engine_online": snap["engine"]["online"],
            "ssh_ok": snap["host_metrics"].get("reachable", False),
        }
    return {"status": "ok", "hosts": hosts}


@router.get("/hosts/{host_id}/overview")
async def host_overview(request: Request, host_id: str,
                        user: str = Depends(get_current_user)):
    mon = _monitor(request, host_id)
    snap = mon.snapshot()
    # 测速结果注入（真实形状在 host_metrics 下；与 monitor 快照同一函数，幂等）
    hm = snap.get("host_metrics") if isinstance(snap.get("host_metrics"), dict) else snap
    stress_mod.attach_results(mon.cfg.id, hm)
    return snap


@router.get("/hosts/{host_id}/tasks")
async def host_tasks(request: Request, host_id: str,
                     limit: int = Query(default=100, ge=1, le=200),
                     user: str = Depends(get_current_user)):
    """请求历史：引擎任务日志解析出的已完成任务明细（时间/槽位/prompt/生成/总耗时），新→旧。

    明细来自日志解析，只有 llama.cpp 适配器有；其余引擎按能力返回空列表
    （上层不看引擎名）。曾经这里直接写 mon.log_poller.state——那是引擎适配器
    引入前的形状，HostMonitor 上根本没有 log_poller，导致本端点对所有主机 500。
    """
    mon = _monitor(request, host_id)
    hist, log_available = mon.engine.task_history()
    hist = hist[-limit:]
    hist.reverse()
    return {"host_id": host_id,
            "log_available": log_available,
            "tasks": hist}


@router.get("/hosts/{host_id}/history")
async def host_history(request: Request, host_id: str,
                       window: int = Query(default=300),
                       start: Optional[int] = None,
                       end: Optional[int] = None,
                       user: str = Depends(get_current_user)):
    if start is not None and end is not None:
        # 自定义时间范围（查看指定历史时段）：必须走历史存储
        store = request.app.state.history
        if store is None:
            raise HTTPException(status_code=400,
                                 detail="自定义时间范围需要启用历史存储")
        now = int(time.time())
        t0 = int(start)
        t1 = min(int(end), now)
        if t1 - t0 < 60:
            raise HTTPException(status_code=400, detail="时间范围太短（至少 1 分钟）")
        if t1 - t0 > 90 * 86400:
            raise HTTPException(status_code=400, detail="时间范围太长（最多 90 天，受历史保留期限制）")
        if t0 < now - 90 * 86400:
            t0 = now - 90 * 86400
        return _history_from_store(store, host_id, t1 - t0, t0=t0, t1=t1)
    if window not in VALID_WINDOWS:
        window = 300
    mon = _monitor(request, host_id)
    if window <= MEMORY_MAX_WINDOW:
        return mon.history(window)
    store = request.app.state.history
    if store is None:
        raise HTTPException(status_code=400,
                             detail="长窗口历史不可用（历史存储未启用），最大窗口 3600")
    return _history_from_store(store, host_id, window)


@router.get("/hosts/{host_id}/events")
async def host_events(request: Request, host_id: str,
                      limit: int = Query(default=50, ge=1, le=200),
                      user: str = Depends(get_current_user)):
    mon = _monitor(request, host_id)
    mem = mon.events_list(limit)
    store = request.app.state.history
    if store is None:
        return mem
    try:
        db_ev = store.query_events(host_id, limit)
    except Exception:
        return mem
    # DB 是超集（含已刷盘的内存事件），内存里可能有未刷盘的新事件 → 合并去重
    seen = set()
    merged = []
    for ev in db_ev + mem:
        key = (ev["ts"], ev["type"], ev["msg"])
        if key in seen:
            continue
        seen.add(key)
        merged.append(ev)
    merged.sort(key=lambda e: e["ts"])
    return merged[-limit:]


# ---------------------------------------------------------------------------
# CPU 压测 / 内存测速（纯 python3 免安装）。详见 backend/stress.py 的设计要点。
# ---------------------------------------------------------------------------

class StressStartReq(BaseModel):
    kind: str                       # "cpu" | "memspeed" | "vram" | "gpucalc"
    duration_s: int = 60            # 5-600 秒
    gpu: int = 0                    # vram 测速 / gpucalc 压测的卡序号


def _raise_stress(e: stress_mod.StressError) -> None:
    raise HTTPException(status_code=e.status, detail=e.detail)


@router.get("/hosts/{host_id}/sys-stress")
async def stress_status(request: Request, host_id: str, gpu: Optional[int] = None,
                        user: str = Depends(get_current_user)):
    mon = _monitor(request, host_id)
    if not mon.ssh_poller.metrics.get("reachable"):
        # SSH 断着时别为探测 python3 主动重连（探测会触发 ensure_connected）
        return {"available": None, "running": stress_mod.status(mon, gpu)}
    try:
        avail = await stress_mod.available(mon)
    except Exception:
        avail = None
    return {"available": avail, "running": await stress_mod.status_async(mon, gpu)}


@router.post("/hosts/{host_id}/sys-stress/start")
async def stress_start(request: Request, host_id: str, body: StressStartReq,
                       user: str = Depends(get_current_user)):
    mon = _monitor(request, host_id)
    try:
        return await stress_mod.start(mon, body.kind, body.duration_s, body.gpu)
    except stress_mod.StressError as e:
        _raise_stress(e)


@router.post("/hosts/{host_id}/sys-stress/stop")
async def stress_stop(request: Request, host_id: str, gpu: Optional[int] = None,
                      user: str = Depends(get_current_user)):
    mon = _monitor(request, host_id)
    try:
        return await stress_mod.stop(mon, gpu)
    except stress_mod.StressError as e:
        _raise_stress(e)
