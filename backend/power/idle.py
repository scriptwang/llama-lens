"""空闲判定（2026-11-30 三值定待机口径）。

空闲 = 整机估算功耗（主板 + CPU空闲×路数 + GPU 实测） < 待机线×余量
     + 无真人活跃会话（who，监控器自身连接自动排除）
（待机线 = GPU空闲×卡数 + CPU空闲×路数 + 主板空闲；三值未填齐 = 线不成立 = 永不空闲）

关键语义（防误挂起）：
- GPU 读数失败（驱动异常，nvidia-smi 存在但无输出）→ 按 busy 处理；
- 无任何 GPU 读数（无 nvidia-smi 或空列表）→ GPU 实测缺位、整机无从核实 → 同样 busy；
- 待机三值未填齐 → 按 busy 处理（没有线就没有判定）。

迟滞（2026-11-08 加）：即时判定 raw_state 每 tick 都变，阈值线附近的抖动会让
空闲累计反复起停（实测 2026-11-06 tvai 半分钟刷出 30+ 对 idle_start/idle_break）。
故进入 idle 需连续 SETTLE_IDLE_TICKS 个 tick；离开 idle（busy/offline）立即生效
——迟滞只加在"更容易挂起"的方向，不加在"更安全"的方向。
兼容 Python 3.9。
"""
import logging
import time
from typing import Any, Dict, Iterable, Optional

from .estimator import estimate_w, gpu_powers_of, idle_terms, idle_threshold_w

log = logging.getLogger("llmlens.power.idle")

# 进入 idle 所需的连续 idle tick 数（3 × 20s = 60s）
SETTLE_IDLE_TICKS = 3

# who 输出中"非真人"的 peer（无括号/本地终端）
_BUILTIN_MONITOR_PEERS = ("localhost", "", "console", "(none)")


def is_monitor_peer(peer: str, extra: Iterable[str] = ()) -> bool:
    """监控器自身连接（本机出口 IP / hostname / 本地终端）不算真人会话。"""
    return peer in _BUILTIN_MONITOR_PEERS or peer in set(extra)


def gpu_error(metrics: Dict[str, Any]) -> bool:
    """nvidia-smi 存在但读数失败（驱动异常）→ True（按 busy 防误挂起）。

    依据 SshPoller 新增的 gpu_exit（nvidia-smi 退出码）：
    - exit 127 = 命令不存在（无 GPU，不算错误）；
    - exit 0 = 正常（含"无 GPU 输出"的正常空输出）；
    - 其他且无 GPU 数据 = 读数失败。
    无 gpu_exit（旧采集器/测试桩）→ False（不臆断）。
    """
    exit_code = metrics.get("gpu_exit")
    if exit_code is None:
        return False
    try:
        exit_code = int(exit_code)
    except (TypeError, ValueError):
        return False
    if exit_code in (0, 127):
        return False
    return not (metrics.get("gpus") or [])


class PowerDetector:
    """每主机空闲状态机。evaluate() 每 tick 更新实时态；
    idle_since 的推进/重置由调度器（policy.py）负责。

    两个状态字段：
    - raw_state：本 tick 的即时判定（调试/取证用）；
    - state：迟滞后的稳定态，策略与 UI 读它（进入 idle 需连续 N tick，离开立即）。
    """

    def __init__(self, mid: str, monitor_peers: Iterable[str] = (),
                 settle_idle_ticks: int = SETTLE_IDLE_TICKS):
        self.mid = mid
        self.monitor_peers = set(monitor_peers)
        self.settle_idle_ticks = max(1, int(settle_idle_ticks))
        self.idle_since: Optional[float] = None
        self.idle_start_logged = False   # 本段空闲是否已写 idle_start（见 policy.SPELL_LOG_DELAY_S）
        self.raw_state: Optional[str] = None
        self.state: Optional[str] = None     # 稳定态（迟滞后）
        self._idle_run = 0                   # 连续 idle tick 计数
        self.last_state: Optional[str] = None   # idle / busy / offline（即时值，兼容旧读法）
        self.last_ts: Optional[float] = None
        self.est_w: Optional[float] = None
        self.gpu_total_w: float = 0.0
        self.active_sessions: int = 0
        self.details: Dict[str, Any] = {}
        self.last_action: Optional[str] = None    # suspend / poweroff
        self.last_action_ts: Optional[float] = None

    def reset_idle(self) -> None:
        self.idle_since = None
        self.idle_start_logged = False

    def _settle(self, raw: str) -> None:
        """即时判定 → 稳定态。

        进入 idle 需连续 settle_idle_ticks 个 tick；离开 idle（busy/offline）立即生效。
        只给"更容易挂起"的方向加迟滞，不给"更安全"的方向加延迟。
        """
        self.raw_state = raw
        self._idle_run = self._idle_run + 1 if raw == "idle" else 0
        if self.state is None or raw != "idle":
            self.state = raw
        elif self._idle_run >= self.settle_idle_ticks:
            self.state = "idle"

    def evaluate(self, metrics: Dict[str, Any], cfg: Dict[str, Any],
                 check_sessions: bool = True) -> Dict[str, Any]:
        """metrics = SshPoller.metrics 共享输出（只读）。

        返回 {state(本 tick 即时判定), settled, est_w, gpu_total_w,
        active_sessions, details}；同时更新实例实时态与稳定态（不动 idle_since）。
        """
        if not metrics.get("reachable"):
            self._settle("offline")
            self.last_state = "offline"
            self.est_w = None
            self.gpu_total_w = 0.0
            self.active_sessions = 0
            self.last_ts = time.time()
            self.details = {"gpu_ok": False, "cpu_ok": False, "sess_ok": False,
                            "gpu_error": False, "gpu_count": 0}
            return {"state": "offline", "settled": self.state, "est_w": None,
                    "gpu_total_w": None, "active_sessions": 0, "details": self.details}

        gpus = metrics.get("gpus") or []
        gerr = gpu_error(metrics)
        powers = gpu_powers_of(gpus)
        cpu_pct = (metrics.get("cpu") or {}).get("usage_pct")
        est = estimate_w(powers, cfg)

        # 判定一条线（2026-11-30 三值定待机）：待机线 = GPU空闲×卡数 + CPU空闲×路数 + 主板空闲。
        # 整机估算功耗(=主板 + CPU空闲×路数 + GPU实测) < 待机线×余量 = 空闲。
        # GPU 实测是主负载：GPU 真忙会抬高 est 顶线，无需独立 CPU/util 线。
        # 待机线为 None（三值未填齐）→ 永不判空闲（不填不睡）。
        th = idle_threshold_w(cfg, len(gpus))
        readings_ok = (not gerr) and bool(gpus) and all(g.get("power_w") is not None for g in gpus)
        # cpu 读数缺失时 est 不受影响（CPU 已是常数项），但 GPU 实测仍是判定主项，读数须完整
        power_ok = (th is not None) and readings_ok and est is not None and est < th
        # CPU 使用率仅供参考展示（CPU 已在 est 里作常数底耗，不参与即时判定）
        cpu_ok = th is not None

        sessions = metrics.get("sessions") or {}
        peers = sessions.get("peers") or []
        active = sum(1 for p in peers if not is_monitor_peer(p, self.monitor_peers))
        sess_ok = (active == 0) if check_sessions else True

        state = "idle" if (power_ok and sess_ok) else "busy"
        self._settle(state)
        self.last_state = state
        self.last_ts = time.time()
        self.est_w = est
        self.gpu_total_w = round(sum(powers), 1)
        self.active_sessions = active
        self.details = {"gpu_ok": readings_ok, "cpu_ok": cpu_ok, "sess_ok": sess_ok,
                        "power_ok": power_ok, "power_th": th,
                        "idle_terms": idle_terms(cfg, len(gpus)),
                        "gpu_error": gerr, "cpu_pct": cpu_pct, "gpu_count": len(gpus),
                        "gpus": [{"w": g.get("power_w"), "u": g.get("util_pct")} for g in gpus]}
        return {"state": state, "settled": self.state, "est_w": est,
                "gpu_total_w": round(sum(powers), 1),
                "active_sessions": active, "details": self.details}

    def snapshot(self, now: float) -> Dict[str, Any]:
        """API overview 用快照。state=稳定态（迟滞后），raw_state=本 tick 即时值。"""
        idle_sec = int(now - self.idle_since) if self.idle_since else 0
        return {
            "mid": self.mid,
            "state": self.state or "unknown",
            "raw_state": self.raw_state or "unknown",
            "est_w": self.est_w,
            "gpu_total_w": self.gpu_total_w,
            "active_sessions": self.active_sessions,
            "details": self.details,
            "idle_since": self.idle_since,
            "idle_sec": idle_sec,
            "last_action": self.last_action,
            "last_action_ts": self.last_action_ts,
            "last_ts": self.last_ts,
            "suspended": (self.last_action in ("suspend", "poweroff")
                          and self.last_state == "offline"),
        }
