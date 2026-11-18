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
        # 「引擎坏了」的前提是这台真跑引擎：auto 表单、端口无自证、从未识别过
        # （dev 面板机这类）——没引擎不是故障，不发 danger。识别过的（detected_type
        # 有值）或表单写死类型的，离线照旧 danger。engine_unidentified 事件另报 warn。
        if not (engine.get("type_auto") and not engine.get("detected_type")):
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

    # 上下文占用：数字同为百分比，但两种 kind 的语义不同，评估规则必须分流。
    # kind=ctx（llama.cpp 槽位）：占用 = 真实会话上下文，高水位 = 拒绝风险 → 按阈值（80/90）。
    # kind=kv（ninfer/sglang/vllm 缓存池）：高水位 = 缓存热（正常且有益，命中率才是价值），
    #   只有准入伤害证据才告警：
    #     danger：Δexhausted > 0（引擎明确因池内放不下面拒绝请求；ninfer 提供该指标）
    #     warn：池 ≥98% 且有请求排队（高水位只有伴随准入压力才算问题）
    #   98 是规则常量而非水位阈值：可配的是「是否排队」这条已有 queue 告警，不新增配置形态。
    ctx_blk = engine.get("ctx") or {}
    if ctx_blk.get("kind") == "kv":
        d_ex = ctx_blk.get("exhausted_delta")
        if d_ex is not None and d_ex > 0:
            add("ctx", "danger", d_ex, 0)
        else:
            waiting = (engine.get("queue") or {}).get("waiting") or 0
            pct = ctx_blk.get("pct")
            if pct is not None and pct >= 98.0 and waiting > 0:
                add("ctx", "warn", pct, 98.0)
    else:
        # 会话语义引擎也可能带缓存池（ninfer 2026-11-13 起 ctx=会话 / kv=池分离）：
        # 池准入失败仍是 ctx 告警的 danger 证据，从 kv 块补读，不因口径切换丢信号。
        kv_blk = engine.get("kv") or {}
        d_ex = kv_blk.get("exhausted_delta")
        if d_ex is not None and d_ex > 0:
            add("ctx", "danger", d_ex, 0)
        else:
            check("ctx", ctx_blk.get("pct"), "ctx")

    # 投机解码接受率（统一字段 speculative.accept_rate；阈值键沿用 mtp，用户配置不变）
    spec = engine.get("speculative") or {}
    if spec.get("accept_rate") is not None:
        check("mtp", round(spec["accept_rate"] * 100.0, 1), "mtp")

    # 请求队列（统一字段 queue.waiting；无队列能力的引擎不会写入）
    queue = engine.get("queue") or {}
    if queue.get("waiting") is not None:
        check("queue", queue.get("waiting"), "queue")

    return alerts
