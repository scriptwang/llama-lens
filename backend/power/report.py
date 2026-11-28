"""夜间功耗报告（idlehub 报告口径移植）。

窗口 = D-1 21:00 → D 09:30（13 小时桶），数据源为 LLMLens 历史库
ts_host_1m（1 分钟聚合）现算 est/energy。

与 idlehub 的口径差异（必须向用户说明，文档化）：
- 数据源是 1m 聚合（cpu_avg + gpu power_avg），不是 idlehub 300s 原始采样；
- 历史 1m 数据无法回溯"活跃会话"条件 → 报告中的空闲分钟只按 cpu+gpu 判定；
- 离线/挂起区间无采样点 → 不计能耗（挂起实际仍有 10~20W 底耗，为下限估计）。
兼容 Python 3.9。
"""
from bisect import bisect_right
import json
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .estimator import estimate_w, gpu_powers_of

log = logging.getLogger("llmlens.power.report")

WINDOW_START_HM = (21, 0)    # D-1 21:00
WINDOW_END_HM = (9, 30)      # D 09:30
BUCKETS = 13                 # 每小时桶（21→09，跨午夜）


def report_window(date_str: str) -> Tuple[int, int]:
    """报告日期 D → 窗口 (D-1 21:00, D 09:30) 本地时间戳。"""
    d = datetime.strptime(date_str, "%Y-%m-%d")
    start = (d - timedelta(days=1)).replace(hour=WINDOW_START_HM[0],
                                            minute=WINDOW_START_HM[1],
                                            second=0, microsecond=0)
    end = d.replace(hour=WINDOW_END_HM[0], minute=WINDOW_END_HM[1],
                    second=0, microsecond=0)
    return int(start.timestamp()), int(end.timestamp())


def _fmt_hhmm(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _fmt_dur(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh%02dm" % (h, m)
    if m:
        return "%dm%02ds" % (m, s)
    return "%ds" % s


def _est_idle(r: Tuple, cfg: Dict[str, Any]) -> Tuple[float, bool]:
    """1m 行 → (估算功耗 W, 是否空闲)。夜间报告与区间分析共用这一条判定，
    两处口径必须一模一样，否则同一主机两个数打架。"""
    cpu_avg = r[1]
    gpu_json = r[7]
    powers: List[float] = []
    if gpu_json:
        try:
            data = json.loads(gpu_json)
        except (ValueError, TypeError):
            data = {}
        for g in data.values():
            if g.get("power_avg") is not None:
                powers.append(g["power_avg"])
    est = estimate_w(cpu_avg, powers, cfg)
    # 历史空闲口径：cpu ≤ 阈值 且 所有卡 power < 阈值（无 GPU 视为满足）
    idle = (cpu_avg is not None and cpu_avg <= cfg["cpu_pct"]
            and all(p < cfg["gpu_power_w"] for p in powers))
    return est, idle


def _host_row_stats(rows: List[Tuple], cfg: Dict[str, Any], w0: int) -> Dict[str, Any]:
    """1m 行 → 每主机统计（在线/空闲/繁忙/能耗/小时桶）。"""
    online_sec = 0
    idle_sec = 0
    energy_wh = 0.0
    w_max = 0.0
    w_sum = 0.0
    w_n = 0
    hourly = [0.0] * BUCKETS
    hourly_n = [0] * BUCKETS
    for r in rows:
        ts = r[0]
        est, idle = _est_idle(r, cfg)
        online_sec += 60
        energy_wh += est * 60.0 / 3600.0
        w_max = max(w_max, est)
        w_sum += est
        w_n += 1
        if idle:
            idle_sec += 60
        bucket = (ts - w0) // 3600
        if 0 <= bucket < BUCKETS:
            hourly[bucket] += est * 60.0 / 3600.0
            hourly_n[bucket] += 1
    busy_sec = online_sec - idle_sec
    return {
        "online_sec": online_sec,
        "idle_sec": idle_sec,
        "busy_sec": busy_sec,
        "energy_wh": round(energy_wh, 1),
        "w_max": round(w_max, 1),
        "w_avg": round(w_sum / w_n, 1) if w_n else 0.0,
        "hourly": hourly,
        "hourly_n": hourly_n,
    }


def _bucket_bounds(w0: int, w1: int) -> List[int]:
    """自适应分桶起点（本地时间对齐）：≤49h 按小时，更长按本地午夜。
    桶可首尾不完整（区间不从整点/零点开始时首尾桶偏窄），只影响柱宽不影响合计口径。"""
    if w1 - w0 <= 49 * 3600:
        d = datetime.fromtimestamp(w0).replace(minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    else:
        d = datetime.fromtimestamp(w0).replace(hour=0, minute=0, second=0, microsecond=0)
        step = timedelta(days=1)
    out: List[int] = []
    while int(d.timestamp()) < w1:
        out.append(int(d.timestamp()))
        d += step
        if len(out) >= 200:      # 90 天上限 + 冗余；防参数异常时无界循环
            break
    return out


def range_stats(rows: List[Tuple], cfg: Dict[str, Any], w0: int, w1: int) -> Dict[str, Any]:
    """任意区间 [w0,w1) 的 1m 行 → 在线/空闲/繁忙/能耗/均值/峰值 + 自适应桶。
    判定口径与 _host_row_stats 完全一致（同一 estimate_w + 空闲条件），
    只是分桶不再固定 13 小时：夜间报告与【功耗分析】共用一套数，不打架。"""
    online_sec = 0
    idle_sec = 0
    energy_wh = 0.0
    w_max = 0.0
    w_sum = 0.0
    w_n = 0
    bounds = _bucket_bounds(w0, w1)
    wh = [0.0] * len(bounds)
    n = [0] * len(bounds)
    for r in rows:
        ts = r[0]
        est, idle = _est_idle(r, cfg)
        online_sec += 60
        energy_wh += est * 60.0 / 3600.0
        w_max = max(w_max, est)
        w_sum += est
        w_n += 1
        if idle:
            idle_sec += 60
        i = bisect_right(bounds, ts) - 1
        if 0 <= i < len(bounds):
            wh[i] += est * 60.0 / 3600.0
            n[i] += 1
    busy_sec = online_sec - idle_sec
    return {
        "online_sec": online_sec,
        "idle_sec": idle_sec,
        "busy_sec": busy_sec,
        "energy_wh": round(energy_wh, 1),
        "w_max": round(w_max, 1),
        "w_avg": round(w_sum / w_n, 1) if w_n else 0.0,
        "granularity": "hour" if (w1 - w0) <= 49 * 3600 else "day",
        "buckets": [{"ts": b, "wh": round(wh[i], 2), "n": n[i]}
                    for i, b in enumerate(bounds)],
    }


def build_report(history, pstore, hosts: List[Dict[str, Any]],
                 date_str: str, tz=None) -> Tuple[str, Dict[str, Any]]:
    """生成报告 Markdown + 摘要。

    history: HistoryStore（query_host_1m / query_events_range）
    pstore: PowerStore
    hosts: [{mid, name, cfg, policy}]（policy 可缺省，缺省回退全局策略）
    tz: 生成时间显示的时区（与判窗同源）；None=系统本地（旧行为）
    """
    w0, w1 = report_window(date_str)
    gen_at = datetime.now(tz)
    total_wh = 0.0
    sections: List[str] = []

    lines: List[str] = []
    lines.append("# 夜间功耗报告 %s" % date_str)
    lines.append("")
    lines.append("- 生成时间：%s%s" % (gen_at.strftime("%Y-%m-%d %H:%M:%S"),
                                       (" " + str(gen_at.tzname())) if gen_at.tzinfo else "（本地时区）"))
    # 窗口起始以报告日期 date_str 为准（历史日期重生成时不能用生成时间）
    start_date = (datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    lines.append("- 统计窗口：%s 21:00 → %s 09:30" % (start_date, date_str))
    # 空闲策略已是每主机独立（power_host_policy）：头部不再印一行全局策略冒充所有主机，
    # 各主机自己的窗口/空闲阈值/动作落到各自的详情段里。
    lines.append("- 策略：每主机独立（窗口 / 连续空闲时长 / 动作见各主机详情）")
    lines.append("")

    summary: List[List[str]] = [["主机", "在线", "空闲", "繁忙", "平均功耗", "峰值", "估算能耗"]]
    details: List[Dict[str, Any]] = []

    for h in hosts:
        mid, name, cfg = h["mid"], h["name"], h["cfg"]
        rows = history.query_host_1m(mid, w0, w1)
        st = _host_row_stats(rows, cfg, w0)
        total_wh += st["energy_wh"]
        summary.append([name, _fmt_dur(st["online_sec"]), _fmt_dur(st["idle_sec"]),
                        _fmt_dur(st["busy_sec"]),
                        "%.0f W" % st["w_avg"], "%.0f W" % st["w_max"],
                        "%.1f Wh" % st["energy_wh"]])
        # 功耗事件（power_* 前缀）
        events = history.query_events_range(mid, w0, w1, limit=200) \
            if hasattr(history, "query_events_range") else []
        events = [e for e in events if str(e.get("type", "")).startswith("power_")]

        d_lines: List[str] = []
        d_lines.append("## %s（%s）" % (name, mid))
        d_lines.append("")
        pol = h.get("policy") or pstore.get_policy()
        d_lines.append("- 策略：窗口 %s-%s / 连续空闲 %d 分钟 / 动作 %s%s" %
                       (pol["window_start"], pol["window_end"], pol["idle_minutes"],
                        pol["action"],
                        "（启用）" if pol["enabled"] else "（停用，仅统计不执行）"))
        d_lines.append("- 在线 %s / 空闲 %s / 繁忙 %s（口径：cpu ≤ %.0f%% 且 GPU < %.0f W；"
                       "不含会话条件，见口径说明）" %
                       (_fmt_dur(st["online_sec"]), _fmt_dur(st["idle_sec"]),
                        _fmt_dur(st["busy_sec"]), cfg["cpu_pct"], cfg["gpu_power_w"]))
        d_lines.append("- 估算能耗 %.1f Wh（%.2f kWh），平均 %.0f W，峰值 %.0f W" %
                       (st["energy_wh"], st["energy_wh"] / 1000.0, st["w_avg"], st["w_max"]))
        hourly_txt = []
        for i in range(BUCKETS):
            base_h = (21 + i) % 24
            if st["hourly_n"][i]:
                hourly_txt.append("%02d:%02d %.0fW" % (base_h, 0, st["hourly"][i]))
            else:
                hourly_txt.append("%02d:%02d --" % (base_h, 0))
        d_lines.append("- 每小时能耗（21→09 桶）：" + " | ".join(hourly_txt))
        if events:
            d_lines.append("- 功耗事件：")
            for e in events:
                d_lines.append("  - [%s] **%s** %s" %
                               (datetime.fromtimestamp(e["ts"]).strftime("%H:%M"),
                                e["type"], e["msg"]))
        else:
            d_lines.append("- 功耗事件：无")
        d_lines.append("")
        sections.append("\n".join(d_lines))
        details.append({"mid": mid, "name": name,
                        "events": [{"ts": e["ts"], "type": e["type"],
                                    "msg": e.get("msg", "")} for e in events],
                        **st})

    # 汇总表
    lines.append("## 汇总")
    lines.append("")
    lines.append("| %s |" % " | ".join(summary[0]))
    lines.append("|%s|" % "|".join(["---"] * len(summary[0])))
    for row in summary[1:]:
        lines.append("| %s |" % " | ".join(row))
    lines.append("")
    lines.append("> 总估算能耗 **%.1f Wh（%.2f kWh）**" % (total_wh, total_wh / 1000.0))
    lines.append("")
    lines.append("## 各主机详情")
    lines.append("")
    content = "\n".join(lines) + "\n".join(sections) + (
        "## 口径说明\n"
        "- 功耗为估算：base_w + CPU 利用率模型（空闲→满载线性）+ Σ GPU 实测"
        "（nvidia-smi power.draw 的 1 分钟均值）；\n"
        "- 数据源为 LLMLens 历史库 1 分钟聚合（ts_host_1m），非 30s 原始采样；\n"
        "- 离线/挂起区间无采样点，不计能耗（挂起实际底耗 10~20W，本报告为下限估计）；\n"
        "- 报告中「空闲」按 cpu+gpu 功耗回推，不含「活跃会话」条件（历史数据无法回溯会话）。")
    return content, {"date": date_str, "total_wh": round(total_wh, 1),
                     "window": [w0, w1], "hosts": details}


def today_report_date(now: Optional[datetime] = None) -> str:
    """今天 09:05 生成的报告覆盖 D-1 21:00→D 09:30，date = 今天。"""
    return (now or datetime.now()).strftime("%Y-%m-%d")
