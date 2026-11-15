"""CPU/内存压测（stress-ng）。

设计要点
--------
- 被监控主机默认没装 stress-ng。start 前先 `command -v` 探测；缺失时抛
  StressError，UI 二次确认后走 install()（apt-get install stress-ng）。
- 压测用 `setsid nohup ... & echo $!` 后台化并拿到 PID；--timeout 让
  stress-ng 到点自退。stop 端点按进程组杀（setsid 后 PID 即组长，
  `kill -- -PID` 连带杀 worker）。
- 内存压测量 = 最新 MemAvailable 的 25%，封顶 24 GB：引擎模型常驻内存，
  压测目的只是制造 DRAM 带宽/占用压力，不是把主机 OOM 到影响推理。
- 会话状态放模块级 dict（单进程部署，重启丢失可接受：压测本身有 --timeout 自限）。
"""
import time
from typing import Dict, Optional

# ---------------------------------------------------------------------------
MAX_DURATION_S = 600      # 压测时长上限（10 分钟）
MIN_DURATION_S = 5
MEM_FRAC = 0.25           # 内存压测占用 = MemAvailable × 25%
MEM_CAP_GB = 24
MEM_MIN_GB = 1
STALE_SESSION_S = 7200    # 超过 2h 的残留会话直接清（主机重启等边界）

sessions: Dict[str, Dict] = {}      # mid -> 会话
_available_cache: Dict[str, tuple] = {}   # mid -> (ts, bool)


class StressError(Exception):
    """带 HTTP 语义的压测错误（detail 可直接给用户看）。"""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def build_cpu_cmd(duration_s: int, threads: int) -> str:
    return ("setsid nohup stress-ng --cpu %d --timeout %ds >/dev/null 2>&1 & echo $!"
            % (max(1, int(threads)), int(duration_s)))


def build_mem_cmd(duration_s: int, workers: int, gb: int) -> str:
    return ("setsid nohup stress-ng --vm %d --vm-bytes %dG --timeout %ds >/dev/null 2>&1 & echo $!"
            % (max(1, int(workers)), max(1, int(gb)), int(duration_s)))


INSTALL_CMD = "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq stress-ng"
PROBE_CMD = "command -v stress-ng >/dev/null 2>&1 && echo yes"


def _mem_plan(available_mb: Optional[float]) -> int:
    """内存压测 GB 数：MemAvailable×25%，夹在 [MEM_MIN_GB, MEM_CAP_GB]。拿不到数据时给下限。"""
    base = available_mb or 4096
    return max(MEM_MIN_GB, min(MEM_CAP_GB, int(base * MEM_FRAC / 1024)))


async def available(mon, force: bool = False) -> bool:
    """stress-ng 是否可用（结果缓存 5 分钟，UI 轮询不会打爆 SSH）。"""
    mid = mon.cfg.id
    hit = _available_cache.get(mid)
    if not force and hit and time.time() - hit[0] < 300:
        return hit[1]
    out = await mon.ssh_poller.ssh.exec_command(PROBE_CMD, timeout=10)
    first = out.splitlines()[0] if out else ""
    ok = first.strip() == "yes"
    _available_cache[mid] = (time.time(), ok)
    return ok


def _validate_duration(d: Optional[int]) -> int:
    d = int(d or 0)
    if d < MIN_DURATION_S or d > MAX_DURATION_S:
        raise StressError(400, "压测时长需在 %d-%d 秒之间" % (MIN_DURATION_S, MAX_DURATION_S))
    return d


def _session(mon) -> Optional[Dict]:
    mid = mon.cfg.id
    s = sessions.get(mid)
    if s and time.time() > s["end"] + STALE_SESSION_S:
        sessions.pop(mid, None)
        return None
    return s


def status(mon) -> Optional[Dict]:
    """当前会话（含剩余额外时间，UI 倒计时用）；无会话/已过期返回 None。"""
    s = _session(mon)
    if not s:
        return None
    now = time.time()
    s = dict(s)
    s["running"] = now < s["end"]
    s["remaining_s"] = max(0, int(s["end"] - now))
    return s


async def start(mon, kind: str, duration_s: int) -> Dict:
    if kind not in ("cpu", "mem"):
        raise StressError(400, "kind 必须是 cpu 或 mem")
    if _session(mon):
        raise StressError(409, "该主机已有压测在进行中，先停止再开新的")
    if not await available(mon):
        raise StressError(409, "主机未安装 stress-ng，请先点「安装 stress-ng」")
    d = _validate_duration(duration_s)
    ssh = mon.ssh_poller.ssh

    if kind == "cpu":
        threads = int(mon.ssh_poller.metrics.get("cpu", {}).get("cores") or 0) or 4
        cmd = build_cpu_cmd(d, threads)
        summary = "CPU ×%d 核" % threads
    else:
        avail_mb = mon.ssh_poller.metrics.get("mem", {}).get("available_mb")
        gb = _mem_plan(avail_mb)
        cmd = build_mem_cmd(d, 2, gb)
        summary = "内存 ~%d GB（可用 %d MB 的 25%%）" % (gb, int(avail_mb or 0))

    out = await ssh.exec_command(cmd, timeout=15)
    pid = None
    if out:
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                pid = int(line)
                break
    if not pid:
        raise StressError(500, "压测进程启动失败（未拿到 PID）")
    sessions[mon.cfg.id] = {
        "kind": kind, "pid": pid, "started": time.time(),
        "duration": d, "end": time.time() + d, "summary": summary,
    }
    return {"kind": kind, "pid": pid, "duration": d, "summary": summary}


async def stop(mon) -> Dict:
    s = _session(mon)
    if not s:
        raise StressError(404, "没有进行中的压测")
    pid = s["pid"]
    # setsid 后 PID 即组长：按进程组杀，连带 stress-ng 的 worker 子进程
    await mon.ssh_poller.ssh.exec_command(
        "kill -- -%d 2>/dev/null; kill %d 2>/dev/null; true" % (pid, pid), timeout=10)
    sessions.pop(mon.cfg.id, None)
    return {"stopped": pid}


async def install(mon) -> Dict:
    if await available(mon):
        raise StressError(409, "stress-ng 已安装，无需重复安装")
    out = await mon.ssh_poller.ssh.exec_command(INSTALL_CMD, timeout=300)
    if out is None:
        raise StressError(500, "安装失败：SSH 连接中断或超时")
    if not await available(mon, force=True):
        raise StressError(500, "安装命令已执行但探测仍不可用，请检查主机 apt 源/网络")
    return {"installed": True}
