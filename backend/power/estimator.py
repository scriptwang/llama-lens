"""整机功耗估算（2026-11-30 三值定待机口径）。

待机线 = gpu_idle_w × n_gpu + cpu_idle_w × n_cpu + mobo_idle_w
估算   = mobo_idle_w + cpu_idle_w × n_cpu + Σ GPU 实测(nvidia-smi power.draw)
判定线 = 待机线 × IDLE_MARGIN（整机关估算低于判定线 = 空闲）

三个空闲参数的出处规则（用户定稿）：能读则读——GPU 空闲由 nvidia-smi 实测、
CPU 空闲由 RAPL 差分（合法域校验），主板软件不可测只能手填；读不到就明说，
绝不写死 40/45 这类猜测常量。未填齐的项按 0 计（估算只含已知项，口径可见），
但判定必须三项填齐才生效（不填不睡，永不瞎猜）。兼容 Python 3.9。
"""
from typing import Any, Dict, Iterable, List, Optional

# 判定线相对待机线的余量（吸收 GPU 空闲实测抖动；口径沿用旧「凌晨中位+25%」）
IDLE_MARGIN = 1.25

# 每主机默认（power_config 无行时/字段缺省用）。
# 瓦数项一律 None = 未填（不猜测）；判定在缺项时不生效。
DEFAULT_HOST_POWER: Dict[str, Any] = {
    "gpu_idle_w": None,    # 单卡空闲功耗 W（nvidia-smi 实测或手填），×n_gpu
    "cpu_idle_w": None,    # 单路 CPU 空闲功耗 W（RAPL 差分实测或手填），×n_cpu
    "mobo_idle_w": None,   # 主板空闲 W（主板/内存/外设；软件不可测，只能手填）
    "cpu_count": None,     # CPU 路数（探测回填；未知按 1）
    "mac": "",
    "broadcast": "10.0.0.255",
    "actions_allowed": 0,  # 0=仅 log（安全默认）；1=允许 suspend/poweroff
}

# power_host_config 允许写入的字段（API 白名单）
HOST_POWER_FIELDS = ("mac", "broadcast", "gpu_idle_w", "cpu_idle_w",
                     "mobo_idle_w", "cpu_count", "actions_allowed")


def _w(v: Any) -> Optional[float]:
    """瓦数字段严格解析：None/空/非法 → None（=未填，不猜测）。"""
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f >= 0 else None


def normalize_cfg(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """DB 行（或 None）→ 完整参数表。瓦数缺省 None；旧列（base_w/cpu_max_w 等）
    不再进模型，静默忽略。"""
    cfg = dict(DEFAULT_HOST_POWER)
    for k, v in (row or {}).items():
        if k not in cfg:
            continue
        if k in ("mac", "broadcast"):
            cfg[k] = str(v or "")
        elif k == "actions_allowed":
            cfg[k] = 1 if v else 0
        elif k == "cpu_count":
            try:
                cfg[k] = max(1, int(v))
            except (TypeError, ValueError):
                cfg[k] = None
        else:
            cfg[k] = _w(v)
    return cfg


def cpu_count_of(cfg: Dict[str, Any]) -> int:
    """CPU 路数：探测值优先，未知按 1（工作站常态）。"""
    n = cfg.get("cpu_count")
    try:
        return max(1, int(n)) if n else 1
    except (TypeError, ValueError):
        return 1


def idle_terms(cfg: Dict[str, Any], gpu_count: int) -> List[Dict[str, Any]]:
    """三值明细（UI 渲染 + 审计共用）：每项 {key,label,w,count,sub}。
    w=None 表示未填（未填项 sub=None）。"""
    nc = cpu_count_of(cfg)
    ng = max(0, int(gpu_count or 0))
    return [
        {"key": "gpu_idle_w", "label": "GPU 空闲", "w": cfg.get("gpu_idle_w"),
         "count": ng, "sub": _sub(cfg.get("gpu_idle_w"), ng)},
        {"key": "cpu_idle_w", "label": "CPU 空闲", "w": cfg.get("cpu_idle_w"),
         "count": nc, "sub": _sub(cfg.get("cpu_idle_w"), nc)},
        {"key": "mobo_idle_w", "label": "主板空闲", "w": cfg.get("mobo_idle_w"),
         "count": 1, "sub": _sub(cfg.get("mobo_idle_w"), 1)},
    ]


def _sub(w: Optional[float], count: int) -> Optional[float]:
    return None if w is None else round(w * max(int(count), 0), 1)


def idle_line_w(cfg: Dict[str, Any], gpu_count: int) -> Optional[float]:
    """待机线（三值之和）。任一项未填 → None（线不成立，判定不生效）。"""
    g, c, m = cfg.get("gpu_idle_w"), cfg.get("cpu_idle_w"), cfg.get("mobo_idle_w")
    if g is None or c is None or m is None:
        return None
    ng = max(0, int(gpu_count or 0))
    return round(g * ng + c * cpu_count_of(cfg) + m, 1)


def idle_threshold_w(cfg: Dict[str, Any], gpu_count: int) -> Optional[float]:
    """判定线 = 待机线 × IDLE_MARGIN。None = 参数未填齐，永不判空闲。"""
    line = idle_line_w(cfg, gpu_count)
    return None if line is None else round(line * IDLE_MARGIN, 1)


def estimate_w(gpu_powers: Iterable[Optional[float]],
               cfg: Dict[str, Any]) -> float:
    """整机估算功耗（W）= 主板 + 单路CPU空闲×路数 + Σ GPU 实测。
    未填的常数项按 0 计：估算只含已知项，缺什么数字就少什么（不掺猜测）。"""
    total = 0.0
    for p in gpu_powers:
        if p is not None:
            total += p
    mobo = cfg.get("mobo_idle_w") or 0.0
    cpu = (cfg.get("cpu_idle_w") or 0.0) * cpu_count_of(cfg)
    return round(mobo + cpu + total, 1)


def gpu_powers_of(gpus: List[Dict[str, Any]]) -> List[float]:
    """SshPoller gpus 列表 → 有效功耗列表（None 跳过）。"""
    return [g["power_w"] for g in (gpus or []) if g.get("power_w") is not None]
