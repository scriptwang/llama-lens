"""整机功耗估算（idlehub 公式移植）。

est = base_w + CPU 利用率模型(空闲→满载线性) + Σ GPU 实测(nvidia-smi power.draw)

无整机瓦表，这是估算值（口径说明见夜间报告）。CPU 读数缺失按 0% 计
（与 idlehub 一致；GPU 读数失败由空闲判定按 busy 兜底，防止误挂起）。
兼容 Python 3.9。
"""
from typing import Any, Dict, Iterable, List, Optional

# 每主机默认功耗参数（power_config 无行时/字段缺省用）
DEFAULT_HOST_POWER: Dict[str, Any] = {
    "base_w": 40.0,        # 基础功耗（主板/内存/外设，不含 CPU/GPU）
    "cpu_idle_w": 45.0,    # CPU 空闲功耗
    "cpu_max_w": 135.0,    # CPU 满载功耗
    "gpu_power_w": 25.0,   # 空闲判定兜底：单卡功耗上限（W，兜底线与无观测推荐用）
    "gpu_util_pct": 10.0,  # 旧口径遗留：不再参与判定，仅供展示/兜底推算
    "cpu_pct": 5.0,        # 旧口径遗留：不再参与判定（CPU 已入 est 模型）
    "idle_power_w": 0.0,   # 空闲功率线 W：整机估算功耗低于此线 = 空闲。0=未设，按空载等效兜底
    "mac": "",
    "broadcast": "10.0.0.255",
    "actions_allowed": 0,  # 0=仅 log（安全默认）；1=允许 suspend/poweroff
}

# power_config 表允许的字段（API 白名单）
HOST_POWER_FIELDS = ("mac", "broadcast", "base_w", "cpu_idle_w", "cpu_max_w",
                     "gpu_power_w", "gpu_util_pct", "cpu_pct", "idle_power_w",
                     "actions_allowed")


def normalize_cfg(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """DB 行（或 None）→ 完整参数表（缺字段取默认，数值强转）。"""
    cfg = dict(DEFAULT_HOST_POWER)
    for k, v in (row or {}).items():
        if k not in cfg:
            continue
        if k in ("mac", "broadcast"):
            cfg[k] = str(v or "")
        elif k == "actions_allowed":
            cfg[k] = 1 if v else 0
        else:
            try:
                cfg[k] = float(v)
            except (TypeError, ValueError):
                pass
    return cfg


def cpu_power_w(cpu_pct: Optional[float], cfg: Dict[str, Any]) -> float:
    """CPU 功耗：空闲→满载线性模型。cpu_pct 为 None 按 0 计。"""
    cpu = cpu_pct if cpu_pct is not None else 0.0
    return cfg["cpu_idle_w"] + cpu / 100.0 * max(0.0, cfg["cpu_max_w"] - cfg["cpu_idle_w"])


def estimate_w(cpu_pct: Optional[float], gpu_powers: Iterable[Optional[float]],
               cfg: Dict[str, Any]) -> float:
    """整机估算功耗（W）= base + CPU 模型 + Σ GPU 实测。"""
    total = 0.0
    for p in gpu_powers:
        if p is not None:
            total += p
    return round(cfg["base_w"] + cpu_power_w(cpu_pct, cfg) + total, 1)


def gpu_powers_of(gpus: List[Dict[str, Any]]) -> List[float]:
    """SshPoller gpus 列表 → 有效功耗列表（None 跳过）。"""
    return [g["power_w"] for g in (gpus or []) if g.get("power_w") is not None]
