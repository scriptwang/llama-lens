"""阈值引擎：每次快照生成时评估，产出 alerts[]（metric/level/value/threshold）。

- 默认规则见 config.DEFAULT_THRESHOLDS；mtp（投机解码接受率）为“低于阈值告警”（inverted）。
- P2a 起本模块**不认识任何引擎名**：队列/投机接受率等按「快照块里有没有这个字段」评估，
  字段由 engine/base.py 的 snapshot_block() 归一化提供。缺能力 → 不评估，不硬造数据。
- 前端只渲染：danger → 红，warn → 黄。兼容 Python 3.9。
"""
from typing import Any, Dict, List, Optional

from .config import INVERTED_METRICS


def evaluate_alerts(thresholds: Dict[str, Dict[str, float]],
                    engine: Dict[str, Any],
                    host_metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    alerts: List[Dict[str, Any]] = []

    def add(metric: str, level: str, value: Any, threshold: Any) -> None:
        alerts.append({"metric": metric, "level": level, "value": value, "threshold": threshold})

    def check(metric: str, value: Optional[float], key: str) -> None:
        if value is None:
            return
        t = thresholds.get(key) or {}
        warn, danger = t.get("warn"), t.get("danger")
        if key in INVERTED_METRICS:
            if danger is not None and value < danger:
                add(metric, "danger", value, danger)
            elif warn is not None and value < warn:
                add(metric, "warn", value, warn)
        else:
            if danger is not None and value >= danger:
                add(metric, "danger", value, danger)
            elif warn is not None and value >= warn:
                add(metric, "warn", value, warn)

    # 服务级（统一 metric 名：engine，不再按引擎区分 llama/engine）
    if not engine.get("online"):
        add("engine", "danger", 0, 1)
    if not host_metrics.get("reachable"):
        add("ssh", "warn", 0, 1)

    # GPU（按卡）
    for g in host_metrics.get("gpus") or []:
        idx = g.get("index", 0)
        check("gpu%d.util" % idx, g.get("util_pct"), "gpu_util")
        if g.get("mem_total_mb"):
            check("gpu%d.mem" % idx, round(g["mem_used_mb"] / g["mem_total_mb"] * 100.0, 1), "gpu_mem")
        check("gpu%d.temp" % idx, g.get("temp_c"), "gpu_temp")
        if g.get("power_limit_w"):
            check("gpu%d.power" % idx, round(g["power_w"] / g["power_limit_w"] * 100.0, 1), "gpu_power")

    # CPU / 内存 / 磁盘
    check("cpu", (host_metrics.get("cpu") or {}).get("usage_pct"), "cpu")
    mem = host_metrics.get("mem") or {}
    if mem.get("total_mb"):
        check("mem", round(mem["used_mb"] / mem["total_mb"] * 100.0, 1), "mem")
    for mnt in (host_metrics.get("disk") or {}).get("mounts") or []:
        check("disk:%s" % mnt.get("mount"), mnt.get("use_pct"), "disk")

    # 上下文占用（kind 可为 ctx 或 kv，两者都是百分比，语义一致）
    check("ctx", (engine.get("ctx") or {}).get("pct"), "ctx")

    # 投机解码接受率（统一字段 speculative.accept_rate；阈值键沿用 mtp，用户配置不变）
    spec = engine.get("speculative") or {}
    if spec.get("accept_rate") is not None:
        check("mtp", round(spec["accept_rate"] * 100.0, 1), "mtp")

    # 请求队列（统一字段 queue.waiting；无队列能力的引擎不会写入）
    queue = engine.get("queue") or {}
    if queue.get("waiting") is not None:
        check("queue", queue.get("waiting"), "queue")

    return alerts
