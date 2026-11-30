"""功耗模块 REST 路由（/api/power/*）。

与主 api.py 同模式：Bearer 鉴权（get_current_user）、plain JSON、
窗口分层取数（≤3600 内存环形缓冲 / ≤7d 原始层 / 更长 1m 聚合层）。
兼容 Python 3.9。
"""
import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..ctl.routers.auth import get_current_user
from ..store import downsample, insert_breaks
from .estimator import (cpu_count_of, estimate_w, idle_line_w, idle_threshold_w,
                        normalize_cfg)
from .report import build_report, range_stats, today_report_date
from .store import in_window, parse_hhmm, PowerStore
from .wol import normalize_mac, PROBE_BROADCAST_CMD, PROBE_MAC_CMD, send_wol, valid_mac

log = logging.getLogger("llmlens.power.api")

router = APIRouter(prefix="/api/power", tags=["power"])

# 功耗趋势窗口分层（与主 history 一致：≤3600 内存 / ≤7d 原始 / 更长 1m）
# 5/15/30 分钟档供功耗页近端排查（引擎刚起负载时看分钟级形状），走内存环形缓冲，无额外成本
VALID_WINDOWS = (300, 900, 1800, 3600, 14400, 86400, 604800, 2592000, 7776000)
MEMORY_MAX_WINDOW = 3600
RAW_MAX_WINDOW = 604800

_HOST_CFG_EDITABLE = ("mac", "broadcast", "gpu_idle_w", "cpu_idle_w",
                      "mobo_idle_w", "cpu_count", "actions_allowed", "note")

# 三值瓦数字段（允许清空=未填；清空后判定线不成立=永不判空闲）
_WATT_FIELDS = ("gpu_idle_w", "cpu_idle_w", "mobo_idle_w")


def _power(request: Request):
    p = getattr(request.app.state, "power", None)
    if p is None:
        raise HTTPException(status_code=503, detail="power scheduler not running")
    return p


def _pstore(request: Request) -> PowerStore:
    s = getattr(request.app.state, "power_store", None)
    if s is None:
        raise HTTPException(status_code=503, detail="power store not available")
    return s


def _monitor(request: Request, mid: str):
    reg = request.app.state.registry
    m = reg.get(mid)
    if m is None:
        raise HTTPException(status_code=404, detail="unknown host: %s" % mid)
    return m


def _host_cfg_dict(pstore: PowerStore, mid: str) -> Dict[str, Any]:
    return normalize_cfg(pstore.get_host_config(mid))


# ----------------------------------------------------------------------
# 概览
# ----------------------------------------------------------------------
@router.get("/overview")
async def power_overview(request: Request, user: str = Depends(get_current_user)):
    ps = _power(request)
    pstore = _pstore(request)
    policy = pstore.get_policy()
    now = time.time()
    now_local = datetime.fromtimestamp(now)

    hosts = []
    total_est = 0.0
    for mid, mon in list(request.app.state.registry.monitors.items()):
        d = ps.detectors.get(mid)
        snap = d.snapshot(now) if d else {"mid": mid, "state": "unknown", "est_w": None}
        hcfg = _host_cfg_dict(pstore, mid)
        if snap.get("est_w"):
            total_est += snap["est_w"]
        hosts.append({**snap,
                      "name": mon.cfg.name or mid,
                      "mac": hcfg["mac"],
                      "mac_valid": valid_mac(hcfg["mac"]),
                      "broadcast": hcfg["broadcast"],
                      "actions_allowed": hcfg["actions_allowed"]})
    return {
        "now": now,
        "now_local": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "policy": policy,
        "in_window": in_window(policy["window_start"], policy["window_end"], now),
        "total_est_w": round(total_est, 1),
        "hosts": hosts,
        "scheduler": ps.health(),
    }


# ----------------------------------------------------------------------
# 全局策略
# ----------------------------------------------------------------------
@router.get("/policy")
async def get_policy(request: Request, user: str = Depends(get_current_user)):
    return _pstore(request).get_policy()


@router.put("/policy")
async def put_policy(request: Request, user: str = Depends(get_current_user)):
    body = await request.json()
    pstore = _pstore(request)
    cur = pstore.get_policy()
    merged = {
        "enabled": body.get("enabled", cur["enabled"]),
        "window_start": body.get("window_start", cur["window_start"]),
        "window_end": body.get("window_end", cur["window_end"]),
        "idle_minutes": body.get("idle_minutes", cur["idle_minutes"]),
        "action": body.get("action", cur["action"]),
        "check_sessions": body.get("check_sessions", cur["check_sessions"]),
        "report_at": body.get("report_at", cur["report_at"]),
    }
    try:
        return pstore.set_policy(merged)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ----------------------------------------------------------------------
# 每主机策略（改一台只管一台；未保存过的主机回退全局行作默认）
# ----------------------------------------------------------------------
_HOST_POLICY_FIELDS = ("enabled", "window_start", "window_end", "idle_minutes",
                       "action", "check_sessions")


@router.get("/hosts/{mid}/policy")
async def get_host_policy(request: Request, mid: str,
                          user: str = Depends(get_current_user)):
    _monitor(request, mid)
    return _pstore(request).get_host_policy(mid)


@router.put("/hosts/{mid}/policy")
async def put_host_policy(request: Request, mid: str,
                          user: str = Depends(get_current_user)):
    _monitor(request, mid)
    body = await request.json()
    pstore = _pstore(request)
    cur = pstore.get_host_policy(mid)
    merged = {k: body.get(k, cur[k]) for k in _HOST_POLICY_FIELDS}
    # report_at 是面板级设置（夜间报告全面板一天只生成一张，调度器按全局行触发）：
    # 请求里带了且与全局值不同就写全局行；从不落进主机策略行，免得每台一个
    # 「报告时刻」造成假象。
    rap = body.get("report_at")
    if rap is not None:
        g = pstore.get_policy()
        if str(rap) != g["report_at"]:
            gg = dict(g)
            gg["report_at"] = rap
            try:
                pstore.set_policy(gg)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
    try:
        out = pstore.set_host_policy(mid, merged)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    pstore.record_action(mid, "config", "更新空闲策略: 窗口 %s-%s / 连续空闲 %s 分钟 / "
                          "动作 %s / 启用 %s" % (
                              out["window_start"], out["window_end"],
                              out["idle_minutes"], out["action"],
                              "开" if out["enabled"] else "关"))
    return out


# ----------------------------------------------------------------------
# 每主机配置
# ----------------------------------------------------------------------
@router.get("/hosts/{mid}/config")
async def get_host_config(request: Request, mid: str,
                          user: str = Depends(get_current_user)):
    _monitor(request, mid)
    return _host_cfg_dict(_pstore(request), mid)


@router.put("/hosts/{mid}/config")
async def put_host_config(request: Request, mid: str,
                          user: str = Depends(get_current_user)):
    mon = _monitor(request, mid)
    body = await request.json()
    pstore = _pstore(request)
    cur = _host_cfg_dict(pstore, mid)
    updates: Dict[str, Any] = {}
    for k in _HOST_CFG_EDITABLE:
        if k not in body:
            continue
        v = body[k]
        if k == "mac":
            v = str(v or "").strip()
            if v and not valid_mac(v):
                raise HTTPException(status_code=400,
                                    detail="MAC 格式非法（应为 6 字节，如 52:54:00:aa:bb:cc）")
            updates["mac"] = v
        elif k == "broadcast" or k == "note":
            updates[k] = str(v or "")
        elif k == "actions_allowed":
            updates["actions_allowed"] = 1 if v else 0
        elif k == "cpu_count":
            if v in (None, ""):
                updates[k] = None
            else:
                try:
                    ci = int(v)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="cpu_count 必须为整数")
                if ci < 1 or ci > 8:
                    raise HTTPException(status_code=400, detail="cpu_count 范围 1–8")
                updates[k] = ci
        elif k in _WATT_FIELDS:
            # 空 = 未填（NULL）：判定线不成立，该机不判空闲——没有线就没有判定
            if v in (None, ""):
                updates[k] = None
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="%s 必须为数值" % k)
            if fv < 0:
                raise HTTPException(status_code=400, detail="%s 不能为负" % k)
            # 单项空闲功耗 >2000W = 明显打错（整机额定都没这么高）：静默入库会让
            # 判定线永远满足，开策略就是随时被挂起。这种配置不该静默生效。
            if fv > 2000:
                raise HTTPException(status_code=400,
                                    detail="%s 超过 2000 W：单项空闲功耗不可能这么大，拒绝入库" % k)
            updates[k] = fv
    if not updates:
        raise HTTPException(status_code=400, detail="无可更新字段")
    pstore.upsert_host_config(mid, **updates)
    detail = "更新功耗配置: %s" % ", ".join(sorted(updates))
    pstore.record_action(mid, "config", detail)
    return _host_cfg_dict(pstore, mid)


# ----------------------------------------------------------------------
# 凌晨实测观测（对照三值配置的护栏）
# ----------------------------------------------------------------------
def observe_idle_power(cfg: Dict[str, Any], gpu_totals: list,
                       gpu_count: int) -> Dict[str, Any]:
    """纯函数：近 7 日凌晨（02:00–06:00）GPU 实测合计（Σ power.draw）中位数，
    与三值推导的判定线对照——三值填低了（判定线低于凌晨真实估算）永远不会触发，
    填高了忙时也会满足条件。观测与判定同一把尺（同 estimator 公式）。

    返回 {gpu_med, samples, line_w, threshold_w, est_idle_w, warn}。
    est_idle_w = 主板 + CPU×路数 + 凌晨GPU中位 = 按当前三值常数项回推的凌晨真实估算。"""
    line = idle_line_w(cfg, gpu_count)
    th = idle_threshold_w(cfg, gpu_count)
    out = {"gpu_med": None, "samples": len(gpu_totals), "line_w": line,
           "threshold_w": th, "est_idle_w": None, "warn": None}
    if len(gpu_totals) >= 20:
        s = sorted(gpu_totals)
        med = s[len(s) // 2]
        out["gpu_med"] = round(med, 1)
        const = (cfg.get("mobo_idle_w") or 0.0) + \
            (cfg.get("cpu_idle_w") or 0.0) * cpu_count_of(cfg)
        out["est_idle_w"] = round(const + med, 1)
    if th is not None and out["est_idle_w"] is not None:
        if out["est_idle_w"] >= th:
            out["warn"] = ("按当前三值，凌晨真实估算 %.1f W ≥ 判定线 %.1f W——"
                           "此配置永远不会触发休眠，请核对 GPU 空闲/主板空闲是否填低了" %
                           (out["est_idle_w"], th))
        elif out["est_idle_w"] * 1.5 < th:
            out["warn"] = ("判定线 %.1f W 远高于凌晨真实估算 %.1f W——"
                           "轻度负载也会被误判空闲" % (th, out["est_idle_w"]))
    return out


@router.get("/hosts/{mid}/recommend")
async def host_recommend(request: Request, mid: str,
                         user: str = Depends(get_current_user)):
    """GET：凌晨实测观测 vs 三值判定线（护栏：线填错不会静默失效）。"""
    mon = _monitor(request, mid)
    pstore = _pstore(request)
    cfg = _host_cfg_dict(pstore, mid)
    hist = getattr(request.app.state, "history", None)
    gpu_totals = []
    if hist is not None:
        now = int(time.time())
        t0 = now - 7 * 86400
        try:
            # query_host 列序: ts, cpu, ...13 series..., gpu(JSON) → gpu idx 14
            for row in hist.query_host(mid, t0, now):
                hour = datetime.fromtimestamp(row[0]).hour
                if not (2 <= hour < 6):
                    continue
                gpu_json = row[14]
                if not gpu_json:
                    continue
                try:
                    gj = json.loads(gpu_json)
                except (TypeError, ValueError):
                    continue
                powers = [g.get("power") for g in (gj or {}).values()
                          if isinstance(g, dict) and g.get("power") is not None]
                if powers:
                    gpu_totals.append(sum(powers))
        except Exception as exc:  # history 库损坏/不可用不致命：只报观测缺失
            logging.getLogger(__name__).warning("recommend history read failed for %s: %s", mid, exc)
    metrics = (getattr(getattr(mon, "ssh_poller", None), "metrics", None) or {})
    return observe_idle_power(cfg, gpu_totals, len(metrics.get("gpus") or []))


# ----------------------------------------------------------------------
# 功耗趋势
# ----------------------------------------------------------------------
def _history_power_store(request: Request, mid: str, window: int,
                         t0: Optional[int] = None, t1: Optional[int] = None) -> Dict[str, Any]:
    store = request.app.state.history
    if store is None:
        raise HTTPException(status_code=400,
                            detail="长窗口历史不可用（历史存储未启用），最大窗口 3600")
    now = int(time.time())
    if t1 is None:
        t1 = now
    if t0 is None:
        t0 = t1 - window
    hcfg = _host_cfg_dict(_pstore(request), mid)
    series: Dict[str, Any] = {}
    if window <= RAW_MAX_WINDOW:
        tier = "raw"
        stride = max(1, window // 600)
        rows = store.query_host(mid, t0, t1, stride)
        cpu_idx, gpu_idx = 1, 14  # raw 表 bw/temp 列插入后 gpu 压尾=14（1m 表仍是 7）
    else:
        tier = "1m"
        stride = max(1, window // 600)
        rows = store.query_host_1m(mid, t0, t1, stride)
        cpu_idx, gpu_idx = 1, 7
    est_ts, est_v, gpu_ts, gpu_v, cpu_ts, cpu_v = [], [], [], [], [], []
    for r in rows:
        ts = float(r[0])
        cpu = r[cpu_idx]
        gpu_total = 0.0
        has_gpu = False
        raw = r[gpu_idx]
        if raw:
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                data = {}
            for g in data.values():
                p = g.get("power") if tier == "raw" else g.get("power_avg")
                if p is not None:
                    gpu_total += p
                    has_gpu = True
        if cpu is None and not has_gpu:
            continue
        est_ts.append(ts)
        est_v.append(estimate_w([gpu_total] if has_gpu else [], hcfg))
        cpu_ts.append(ts)
        cpu_v.append(cpu)
        if has_gpu:
            gpu_ts.append(ts)
            gpu_v.append(gpu_total)
    for name, ts, vs in (("power_est", est_ts, est_v), ("gpu_power", gpu_ts, gpu_v),
                         ("cpu", cpu_ts, cpu_v)):
        pts = downsample(list(zip(ts, vs)), 600)
        # 关机/失联缺口补 None 断点（步距取序列自估，不猜配置间隔）
        pts = insert_breaks(pts)
        if pts:
            series[name] = {"ts": [t for t, _ in pts], "values": [v for _, v in pts]}
    return {"window": window, "tier": tier, "series": series}


@router.get("/hosts/{mid}/history")
async def host_power_history(request: Request, mid: str,
                             window: int = Query(default=3600),
                             start: Optional[int] = None,
                             end: Optional[int] = None,
                             user: str = Depends(get_current_user)):
    mon = _monitor(request, mid)
    now = int(time.time())
    if start is not None and end is not None:
        t0 = int(start)
        t1 = min(int(end), now)
        if t1 - t0 < 60:
            raise HTTPException(status_code=400, detail="时间范围太短（至少 1 分钟）")
        if t1 - t0 > 90 * 86400:
            raise HTTPException(status_code=400, detail="时间范围太长（最多 90 天）")
        if t0 < now - 90 * 86400:
            t0 = now - 90 * 86400
        return _history_power_store(request, mid, t1 - t0, t0=t0, t1=t1)
    if window not in VALID_WINDOWS:
        window = 3600
    if window <= MEMORY_MAX_WINDOW:
        return _power_series_ring(mon, _pstore(request), mid, window)
    return _history_power_store(request, mid, window)


def _power_series_ring(mon, pstore: PowerStore, mid: str, window: int) -> Dict[str, Any]:
    now = time.time()
    ring = mon.ring_host
    hcfg = _host_cfg_dict(pstore, mid)
    cpu_pts = ring.window("cpu", window, now)
    gpu_names = [n for n in ring.names() if n.startswith("gpu_power_")]
    cpu_map = {t: v for t, v in cpu_pts if v is not None}
    ts_set = set(cpu_map.keys())
    gpu_map: Dict[float, float] = {}
    for n in gpu_names:
        for t, v in ring.window(n, window, now):
            if v is not None:
                gpu_map[t] = gpu_map.get(t, 0.0) + v
    for t in gpu_map:
        ts_set.add(t)
    est_ts, est_v, gpu_ts, gpu_v, cpu_ts, cpu_v = [], [], [], [], [], []
    for ts in sorted(ts_set):
        cpu = cpu_map.get(ts)
        g = gpu_map.get(ts)
        if cpu is None and g is None:
            continue
        est_ts.append(ts)
        est_v.append(estimate_w([g] if g is not None else [], hcfg))
        if cpu is not None:
            cpu_ts.append(ts)
            cpu_v.append(cpu)
        if g is not None:
            gpu_ts.append(ts)
            gpu_v.append(g)
    series: Dict[str, Any] = {}
    for name, ts, vs in (("power_est", est_ts, est_v), ("gpu_power", gpu_ts, gpu_v),
                         ("cpu", cpu_ts, cpu_v)):
        pts = downsample(list(zip(ts, vs)), 600)
        pts = insert_breaks(pts)  # 关机缺口补 None 断点（步距取序列自估）
        if pts:
            series[name] = {"ts": [t for t, _ in pts], "values": [v for _, v in pts]}
    return {"window": window, "tier": "memory", "series": series}


# ----------------------------------------------------------------------
# 功耗分析：任意时间区间的统计 + 自适应桶（前端【功耗分析】选定即出图）
# 数据源与夜间报告同一条：ts_host_1m + estimate_w（_est_idle），口径不打架。
# ----------------------------------------------------------------------
@router.get("/hosts/{mid}/range")
async def host_power_range(request: Request, mid: str,
                           start: int = Query(...), end: int = Query(...),
                           user: str = Depends(get_current_user)):
    _monitor(request, mid)
    store = request.app.state.history
    if store is None:
        raise HTTPException(status_code=400, detail="历史存储未启用，无法统计区间功耗")
    now = int(time.time())
    if int(end) - int(start) > 90 * 86400:
        raise HTTPException(status_code=400, detail="时间范围太长（最多 90 天）")
    t0 = max(int(start), now - 90 * 86400)
    t1 = min(int(end), now)
    if t1 - t0 < 60:
        raise HTTPException(status_code=400, detail="时间范围太短（至少 1 分钟），或该区间尚未开始")
    pstore = _pstore(request)
    hcfg = _host_cfg_dict(pstore, mid)
    rows = store.query_host_1m(mid, t0, t1)
    st = range_stats(rows, hcfg, t0, t1)
    raw_events = store.query_events_range(mid, t0, t1, limit=200) \
        if hasattr(store, "query_events_range") else []
    st["events"] = [{"ts": e["ts"], "type": e["type"], "msg": e.get("msg", "")}
                    for e in raw_events if str(e.get("type", "")).startswith("power_")]
    st["window"] = [t0, t1]
    return st


# ----------------------------------------------------------------------
# WOL 唤醒
# ----------------------------------------------------------------------
# 读默认路由网卡的 Wake-on 开关（ethtool 第二列：g=开 d=关）
# 锚定行首：只取实际设置行 "\tWake-on: d"，不匹配能力行 "\tSupports Wake-on: pumbg"
# （后者 $2 也是 "Wake-on:"，会把两行拼成脏字符串）
PROBE_WOL_CMD = (
    "IF=$(ip -o route show default | awk '{print $5; exit}'); "
    "[ -n \"$IF\" ] || IF=eth0; ethtool $IF 2>/dev/null | awk '/^[[:space:]]*Wake-on:/{print $2}'"
)


@router.post("/hosts/{mid}/mac-refresh")
async def host_mac_refresh(request: Request, mid: str, user: str = Depends(get_current_user)):
    """手动「刷新 MAC」：SSH 读默认路由网卡的真实 MAC 并落库。

    补的是「换网卡」盲区（2026-11-14 tvai 实锤）：唤醒自动纠正只在 MAC **非法**时
    触发，旧网卡的 MAC 格式合法 → 魔法包永远静默发给一块不存在的网卡，
    审计还显示「已发送」。格式合法 ≠ 是当前网卡，只有在线时实测才知道。
    """
    mon = _monitor(request, mid)
    pstore = _pstore(request)
    ps = _power(request)
    old = (_host_cfg_dict(pstore, mid).get("mac") or "").strip()
    probed = (await _probe_mac(mon)).strip()
    if not valid_mac(probed):
        pstore.record_action(mid, "mac_refresh_error", "MAC 刷新失败：SSH 不可达或未找到默认路由网卡")
        raise HTTPException(
            status_code=502,
            detail="MAC 刷新失败：主机 SSH 不可达（睡着的机器没法自报 MAC）。"
                   "请先开机/唤醒，上线后再刷新，然后才轮到挂起。")
    wol = (await _probe_wol(mon)).strip().lower()
    changed = bool(old) and normalize_mac(old) != normalize_mac(probed)
    if not old or changed:
        pstore.upsert_host_config(mid, mac=probed)
    if changed:
        pstore.record_action(mid, "mac_refresh", "MAC 刷新：旧网卡 %s → 现网卡 %s" % (old, probed))
        ps._emit(mid, "info", "power_mac_refresh", "MAC 刷新：%s → %s" % (old, probed))
    return {"ok": True, "old": old, "new": probed, "changed": changed,
            "wol_flag": wol, "wol_disabled": bool(wol) and wol != "g"}


@router.post("/hosts/{mid}/broadcast-refresh")
async def host_broadcast_refresh(request: Request, mid: str, user: str = Depends(get_current_user)):
    """手动「自动获取」广播地址：SSH 读默认路由网卡子网的 brd 并落库（主机须在线）。"""
    mon = _monitor(request, mid)
    pstore = _pstore(request)
    # 与存储原值比对，不与归一后的默认值比——否则默认恰好等于实测时永远不落库
    old = ((pstore.get_host_config(mid) or {}).get("broadcast") or "").strip()
    probed = (await _probe_broadcast(mon)).strip()
    if not probed:
        pstore.record_action(mid, "broadcast_refresh_error", "广播地址刷新失败：SSH 不可达或未找到默认路由子网")
        raise HTTPException(
            status_code=502,
            detail="广播地址获取失败：主机 SSH 不可达（睡着的机器没法自报子网）。上线后再获取。")
    if probed != old:
        pstore.upsert_host_config(mid, broadcast=probed)
    return {"ok": True, "old": old, "new": probed, "changed": bool(old) and probed != old}


# ----------------------------------------------------------------------
# 空闲三值探测（能读则读：GPU=nvidia-smi 实测，CPU=RAPL 差分；主板不可测→手填）
# ----------------------------------------------------------------------
IDLE_PROBE_CMD = (
    "echo '@@GPU'; nvidia-smi --query-gpu=utilization.gpu,power.draw "
    "--format=csv,noheader,nounits 2>&1; "
    "echo '@@SOCK'; sort -u /sys/devices/system/cpu/cpu[0-9]*/topology/"
    "physical_package_id 2>/dev/null | wc -l; "
    "echo '@@RAPL'; D=/sys/class/powercap/intel-rapl:0; "
    "if [ -r $D/energy_uj ]; then E1=$(cat $D/energy_uj); sleep 5; "
    "E2=$(cat $D/energy_uj); echo \"$E1 $E2\"; else echo NO_RAPL; fi"
)

# RAPL 合法读数域：低于 5W = 计数器不累计（EP/ES 平台常见），高于 300W = 差分窗撞负载
RAPL_MIN_W, RAPL_MAX_W = 5.0, 300.0
# GPU 空闲探测的当前利用率上限：超过则读数不是空闲值，明说而非采脏
GPU_PROBE_UTIL_MAX = 10.0


def _split_probe_sections(out: str) -> Dict[str, list]:
    sec: Dict[str, list] = {}
    cur = None
    for ln in (out or "").splitlines():
        s = ln.strip()
        if s.startswith("@@"):
            cur = s[2:]
            sec[cur] = []
        elif cur is not None and s:
            sec[cur].append(s)
    return sec


@router.post("/hosts/{mid}/idle-probe")
async def host_idle_probe(request: Request, mid: str,
                          user: str = Depends(get_current_user)):
    """探测空闲三值：GPU 空闲 = nvidia-smi 单卡 power.draw 空闲读数中位（当前有负载则拒采）；
    CPU 空闲 = RAPL package 5s 差分 ÷ 路数（读数出合法域即判坏，ai 的 E5-ES 就是这种）；
    主板 = 软件永远不可测，固定返回手填提示。只回读不写瓦数——入不入库由用户保存决定；
    卡数/路数是机器事实，直接落库供判定与展示。"""
    mon = _monitor(request, mid)
    pstore = _pstore(request)
    out = await mon.ssh.exec_command(IDLE_PROBE_CMD, timeout=20)
    if out is None:
        raise HTTPException(
            status_code=502,
            detail="探测失败：主机 SSH 不可达（睡着的机器没法自报功耗）。上线后再探测，或直接手填。")
    sec = _split_probe_sections(out)
    res: Dict[str, Any] = {
        "gpu": {"value": None, "reason": None},
        "cpu": {"value": None, "reason": None},
        "mobo": {"value": None, "reason": "主板功耗测不到，只能手动填写"},
        "gpu_count": 0, "cpu_count": 1,
    }
    rows = []
    for ln in sec.get("GPU") or []:
        parts = [x.strip() for x in ln.split(",")]
        if len(parts) == 2:
            try:
                rows.append((float(parts[0]), float(parts[1])))
            except ValueError:
                pass
    if not rows:
        joined = " ".join(sec.get("GPU") or []).lower()
        res["gpu"]["reason"] = ("本机无 nvidia-smi（无 GPU 或未装驱动），请手动填写"
                                if "not found" in joined
                                else "GPU 读数没读出来，请手动填写")
    else:
        res["gpu_count"] = len(rows)
        busy = max(r[0] for r in rows)
        if busy > GPU_PROBE_UTIL_MAX:
            res["gpu"]["reason"] = ("GPU 正有负载（最高利用率 %.0f%%），"
                                    "等它闲下来再测，或手动填写" % busy)
        else:
            pw = sorted(r[1] for r in rows)
            res["gpu"]["value"] = round(pw[len(pw) // 2], 1)
    try:
        res["cpu_count"] = max(1, int((sec.get("SOCK") or ["0"])[0]))
    except ValueError:
        res["cpu_count"] = 1
    rapl = (sec.get("RAPL") or [""])[0].strip()
    if not rapl or rapl == "NO_RAPL":
        res["cpu"]["reason"] = "这台机器无 RAPL 功耗计数，CPU 空闲只能手动填写"
    else:
        try:
            e1, e2 = (int(x) for x in rapl.split()[:2])
            w = (e2 - e1) / 5.0 / 1e6
            if not (RAPL_MIN_W <= w <= RAPL_MAX_W):
                res["cpu"]["reason"] = (
                    "CPU 功耗读数异常（%.2f W，这台机器的计数器不可信），只能手动填写" % w)
            else:
                res["cpu"]["value"] = round(w / res["cpu_count"], 1)
        except ValueError:
            res["cpu"]["reason"] = "CPU 功耗读数没读出来，请手动填写"
    pstore.upsert_host_config(mid, cpu_count=res["cpu_count"])
    pstore.record_action(mid, "idle_probe", "空闲三值探测：GPU 空闲 %s，CPU 空闲 %s（%d 卡 / %d 路）" % (
        ("%.1f W" % res["gpu"]["value"]) if res["gpu"]["value"] is not None
        else "读不到（%s）" % (res["gpu"]["reason"] or "?"),
        ("%.1f W/路" % res["cpu"]["value"]) if res["cpu"]["value"] is not None
        else "读不到（%s）" % (res["cpu"]["reason"] or "?"),
        res["gpu_count"], res["cpu_count"]))
    return res


@router.post("/hosts/{mid}/wake")
async def host_wake(request: Request, mid: str, user: str = Depends(get_current_user)):
    mon = _monitor(request, mid)
    pstore = _pstore(request)
    ps = _power(request)
    hcfg = _host_cfg_dict(pstore, mid)
    mac = (hcfg.get("mac") or "").strip()
    # 无论存的 MAC 合法与否都先探测：主机醒着时 SSH 能读到**当前**网卡，
    # 这是唯一能戳穿「合法但陈旧」MAC 的机会（idlehub 事故 + 2026-11-14 tvai 换网卡）
    probed = await _probe_mac(mon)
    if valid_mac(probed) and (not valid_mac(mac) or normalize_mac(probed) != normalize_mac(mac)):
        mac = probed
        pstore.upsert_host_config(mid, mac=probed)
        pstore.record_action(mid, "mac_corrected",
                             "唤醒前实测网卡与存储值不符，纠正为 %s" % probed)
        pstore.add_flow(mid, "wake", "mac_probe", "ok",
                        "实测网卡与存储值不符，MAC 纠正为 %s" % probed)
        ps._emit(mid, "info", "power_mac_corrected",
                 "唤醒前实测网卡与存储值不符，纠正为 %s" % probed)
    if not valid_mac(mac):
        pstore.record_action(mid, "wake_error",
                             "唤醒失败：MAC 无效且主机不可达（无法探测）")
        pstore.add_flow(mid, "wake", "wol_sent", "fail", "MAC 无效且不可达，唤醒未发出")
        raise HTTPException(
            status_code=400,
            detail="MAC 无效且主机当前不可达（无法自动探测）。请先在配置中填写正确 MAC。")
    import asyncio
    loop = asyncio.get_running_loop()
    n = await loop.run_in_executor(None, send_wol, mac, [hcfg.get("broadcast") or "10.0.0.255"])
    # 清 SSH 重连退避：机器一爬坡就重连，别让它醒着却因残余 backoff（≤30s）继续显示离线
    nw = getattr(getattr(mon, "ssh", None), "notify_wake", None)
    if nw:
        nw()
    pstore.record_action(mid, "wake", "WOL 唤醒发送（%d 广播目标）" % n)
    pstore.add_flow(mid, "wake", "wol_sent", "ok", "MAC %s，%d 个广播目标" % (mac, n))
    ps._emit(mid, "info", "power_wake_sent",
             "WOL 唤醒已发送（MAC %s，%d 广播目标）" % (mac, n))
    return {"ok": True, "mac": mac, "broadcast_targets": n}


@router.get("/hosts/{mid}/flow")
async def host_flow(request: Request, mid: str, after_id: int = 0, limit: int = 80,
                    user: str = Depends(get_current_user)):
    """挂起/唤醒分步流水（id 升序，前端 after_id 增量轮询）：
    suspend/poweroff/wake 三条流程的每一步落 power_flow 表，UI 时间线渲染。"""
    _monitor(request, mid)
    rows = _pstore(request).list_flow(mid, after_id=after_id, limit=limit)
    return {"rows": rows}


# ----------------------------------------------------------------------
# 手动挂起 / 关机（功耗页按钮）
# ----------------------------------------------------------------------
@router.post("/hosts/{mid}/action")
async def host_action(request: Request, mid: str,
                      user: str = Depends(get_current_user)):
    """手动 suspend/poweroff：跳过检测窗口与空闲累计，但复用同一条授权与审计路径。

    闸门只有策略启用开关（2026-11-29 用户定稿：一个参数、一个开关）；
    actions_allowed 预授权已从判定与手动路径下线。
    """
    _monitor(request, mid)  # 未知主机 → 404
    body = await request.json()
    action = str((body or {}).get("action") or "").strip()
    if action not in ("suspend", "poweroff"):
        raise HTTPException(status_code=400, detail="action 必须是 suspend/poweroff")
    ps = _power(request)
    try:
        await ps.manual_action(mid, action)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown host: %s" % mid)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "mid": mid, "action": action}


async def _probe_mac(mon) -> str:
    try:
        out = await mon.ssh.exec_command(PROBE_MAC_CMD, timeout=10)
    except Exception as e:
        log.warning("[power] MAC 探测失败: %s", e)
        return ""
    return (out or "").strip()


async def _probe_broadcast(mon) -> str:
    try:
        out = await mon.ssh.exec_command(PROBE_BROADCAST_CMD, timeout=10)
    except Exception as e:
        log.warning("[power] 广播地址探测失败: %s", e)
        return ""
    return (out or "").strip()


async def _probe_wol(mon) -> str:
    try:
        out = await mon.ssh.exec_command(PROBE_WOL_CMD, timeout=10)
    except Exception as e:
        log.warning("[power] WoL 开关探测失败: %s", e)
        return ""
    return (out or "").strip()


# ----------------------------------------------------------------------
# 动作审计
# ----------------------------------------------------------------------
@router.get("/actions")
async def list_power_actions(request: Request,
                             mid: Optional[str] = Query(default=None, max_length=64),
                             limit: int = Query(default=25, ge=1, le=200),
                             offset: int = Query(default=0, ge=0),
                             start: Optional[int] = Query(default=None),
                             end: Optional[int] = Query(default=None),
                             user: str = Depends(get_current_user)):
    """功耗审计分页。mid 为空 = 全部主机；start/end（epoch 秒）= 时间区间过滤
    （功耗页顶部统一时间带）；返回 {rows, total, limit, offset}。

    以前是「一次性拉 100 条全局记录，前端再按主机过滤」，结果某台主机刷屏时
    这台主机的历史直接看不见（2026-11-09 用户反馈「这个日志你搞一个分页啊」）。
    """
    if start is not None and end is not None and end < start:
        start, end = end, start
    return _pstore(request).page_actions(mid=mid, limit=limit, offset=offset,
                                         start=start, end=end)


# ----------------------------------------------------------------------
# 夜间报告
# ----------------------------------------------------------------------
@router.get("/reports")
async def list_reports(request: Request,
                       limit: int = Query(default=14, ge=1, le=60),
                       user: str = Depends(get_current_user)):
    return _pstore(request).list_reports(limit)


@router.get("/reports/{date}")
async def get_report(request: Request, date: str,
                     mid: Optional[str] = Query(default=None),
                     user: str = Depends(get_current_user)):
    """不带 mid：报告行原样（Markdown，兼容旧调用）。带 mid：只回**该主机**的
    结构化视图（前端【夜间报告】按主机画图，不再返回他机数据）。"""
    pstore = _pstore(request)
    r = pstore.get_report(date)
    if r is None:
        raise HTTPException(status_code=404, detail="report not found: %s" % date)
    if mid is None:
        return r
    summary = None
    if r.get("summary"):
        try:
            summary = json.loads(r["summary"])
        except ValueError:
            summary = None
    if summary is None:
        # 旧行没有 summary：现场重算并回填（历史库不可用则保持 None → 前端回落 Markdown）
        summary = await _rebuild_summary(request, date)
    if summary is None:
        return {"date": date, "generated_at": r["generated_at"],
                "window": None, "host": None, "content": r.get("content") or ""}
    host = next((h for h in summary.get("hosts", []) if h.get("mid") == mid), None)
    if host is None:
        raise HTTPException(status_code=404,
                            detail="该报告不含此主机: %s（%s）" % (mid, date))
    return {"date": date, "generated_at": r["generated_at"],
            "window": summary.get("window"), "total_wh": summary.get("total_wh"),
            "host": host, "content": None}


def _tz(request: Request):
    """判窗/报告同源时区（config power.timezone，挂在 scheduler 上）；缺省 None=系统本地。"""
    return getattr(getattr(request.app.state, "power", None), "tz", None)


async def _rebuild_summary(request: Request, date: str) -> Optional[Dict[str, Any]]:
    """旧报告（无 summary）按现配置重算结构化摘要并回填。失败回 None，不造假。"""
    import asyncio
    store = request.app.state.history
    if store is None:
        return None
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return None
    pstore = _pstore(request)
    hosts = []
    for mid, mon in list(request.app.state.registry.monitors.items()):
        hosts.append({"mid": mid, "name": mon.cfg.name or mid,
                      "cfg": _host_cfg_dict(pstore, mid)})
    if not hosts:
        return None
    try:
        content, stats = await asyncio.get_running_loop().run_in_executor(
            None, build_report, store, pstore, hosts, date, _tz(request))
    except Exception:
        log.exception("[power] 报告 summary 重算失败: %s", date)
        return None
    pstore.save_report(date, content, stats)
    return stats


@router.post("/reports/{date}/regenerate")
async def regen_report(request: Request, date: str,
                       user: str = Depends(get_current_user)):
    import asyncio
    store = request.app.state.history
    if store is None:
        raise HTTPException(status_code=400, detail="历史存储未启用，无法生成报告")
    # 日期必须先校验：否则 report_window() 的 ValueError 会走 except Exception → 500，
    # 而且任意字符串会被 save_report 原样入库，在【夜间报告】列表里长出幽灵行。
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400,
                            detail="报告日期格式应为 YYYY-MM-DD，当前: %r" % date)
    pstore = _pstore(request)
    hosts = []
    for mid, mon in list(request.app.state.registry.monitors.items()):
        hosts.append({"mid": mid, "name": mon.cfg.name or mid,
                      "cfg": _host_cfg_dict(pstore, mid)})
    if not hosts:
        raise HTTPException(status_code=400, detail="无在线主机配置")
    try:
        content, stats = await asyncio.get_running_loop().run_in_executor(
            None, build_report, store, pstore, hosts, date, _tz(request))
    except Exception as e:
        log.exception("[power] 报告重新生成失败")
        raise HTTPException(status_code=500, detail="报告生成失败: %s" % e)
    pstore.save_report(date, content, stats)
    ps = _power(request)
    ps._emit(hosts[0]["mid"], "info", "power_report",
             "夜间报告已重新生成: %s（总 %.1f Wh）" % (date, stats["total_wh"]))
    return {"date": date, "total_wh": stats["total_wh"], "window": stats["window"]}
