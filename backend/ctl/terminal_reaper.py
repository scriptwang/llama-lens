"""空闲 tmux 终端会话自动回收。

为什么要有它：终端会话名由前端生成并存在浏览器 localStorage 里，用户换浏览器 / 清 localStorage /
换机器之后，远端那批 `llama-*` 会话就再也没人引用了。以前只有终端页的【清理孤儿】能杀，而它要求
前端把「当前所有标签的会话名」传上来——没人点按钮，会话就永远堆在主机上。
2026-11-11 实抓 2080ai：6 个 `llama-*` 会话全部 attached=0，其中 3 个的 pane 还挂着 btop / watch。

判定（四条同时成立才杀，缺一即跳过；自动任务旁边没有人，宁可漏杀不可错杀）：
1. 会话名以 `llama-` 开头 —— 与手动【清理孤儿】同一条护栏，别人手工建的会话绝不碰；
2. `session_attached == 0` —— 此刻没有任何客户端连着（标签页开着就是 1，正在用的一定不会被杀）；
3. 会话创建至今超过 `terminal_idle_reap_days`（默认 7 天，0 = 关闭自动回收）；
4. 该会话每个 pane 的 `pane_current_command` 都是 shell —— tmux 没有「最后活动时间」这个概念
   （`session_last_activity` 只在会话设了 activity 选项时才更新），所以「空闲」只能用
   「建了很久 + 现在没人连着」近似；而 pane 里跑着前台程序（有人在 tmux 内直接起引擎或跑长任务）
   就不算空闲：杀会话等于杀它的前台进程。

保留期与操作审计同一套思路：`session_logs` 里记一条 `terminal.auto_reap`，杀了什么、为什么杀，
事后可查。
"""
import asyncio
import logging
import shlex
import time
from typing import Any, Callable, Dict, List, Optional

from . import database as db
from .config import settings

log = logging.getLogger("llmlens.terminal.reaper")

# 与会话保持同一个前缀（terminal.py 的【清理孤儿】也只动这个前缀）
PREFIX = "llama-"
SWEEP_INTERVAL_S = 6 * 3600.0
# pane 停在 shell 才算「没人干活」。登录 shell 会以 -bash 形式出现，见 _norm_cmd。
SHELLS = {"bash", "zsh", "sh", "dash", "ksh", "fish", "csh", "tcsh", "tmux"}

_LS = "tmux ls -F '#{session_name}|#{session_attached}|#{session_created}' 2>/dev/null"
_PANES = "tmux list-panes -a -F '#{session_name}|#{pane_current_command}' 2>/dev/null"


def _norm_cmd(cmd: str) -> str:
    c = (cmd or "").strip().lower()
    return c[1:] if c.startswith("-") else c


def parse_sessions(out: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for line in (out or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        try:
            rows.append({"name": parts[0], "attached": int(parts[1]), "created": int(parts[2])})
        except ValueError:
            # 老 tmux 可能没有 session_created 这类键：这条不判，不拿 0 当「很久以前」
            continue
    return rows


def parse_panes(out: str) -> Dict[str, List[str]]:
    panes: Dict[str, List[str]] = {}
    for line in (out or "").splitlines():
        parts = line.strip().split("|", 1)
        if len(parts) != 2:
            continue
        panes.setdefault(parts[0], []).append(_norm_cmd(parts[1]))
    return panes


def select_reap_candidates(sessions: List[Dict[str, Any]], panes: Dict[str, List[str]],
                           now: float, days: Any, prefix: str = PREFIX) -> List[Dict[str, Any]]:
    """按模块 docstring 的四条判定挑可回收的会话。days<=0 → 一律不收。"""
    try:
        limit = int(days)
    except (TypeError, ValueError):
        return []
    if limit <= 0:
        return []
    cutoff = now - limit * 86400
    out: List[Dict[str, Any]] = []
    for s in sessions:
        name = s.get("name") or ""
        if not name.startswith(prefix):
            continue
        if s.get("attached"):
            continue
        created = s.get("created") or 0
        if not created or created > cutoff:
            continue
        cmds = [_norm_cmd(c) for c in (panes.get(name) or [])]
        if not cmds:
            continue                                    # 拿不到 pane 明细就不动
        if any(c not in SHELLS for c in cmds):
            continue                                    # 有前台进程 = 不是空闲
        out.append({"name": name,
                    "age_days": round((now - created) / 86400.0, 1),
                    "panes": sorted(cmds)})
    return out


def reap_host_client(exec_fn: Callable[[str], Optional[str]], now: float, days: Any,
                     prefix: str = PREFIX) -> List[Dict[str, Any]]:
    """两条 tmux 查询 → 选候选 → 逐个 kill-session。exec_fn 便于测试与复用连接方式。"""
    sessions = parse_sessions(exec_fn(_LS) or "")
    if not sessions:
        return []                                       # 主机无 tmux / 无会话
    panes = parse_panes(exec_fn(_PANES) or "")
    killed: List[Dict[str, Any]] = []
    for cand in select_reap_candidates(sessions, panes, now, days, prefix):
        exec_fn("tmux kill-session -t %s" % shlex.quote(cand["name"]))
        killed.append(cand)
    return killed


class TerminalReaper:
    """周期扫描：默认每 6 小时一轮，全部主机过一遍。"""

    def __init__(self, interval_s: float = SWEEP_INTERVAL_S) -> None:
        self._interval = float(interval_s)
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="terminal-reaper")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.sweep_once)
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单轮失败不杀任务：下一轮再试（主机可能只是此刻不可达）
                log.exception("终端会话回收本轮失败，下一轮重试")
            await asyncio.sleep(self._interval)

    def sweep_once(self) -> Dict[str, Any]:
        """同步一轮（供 asyncio.to_thread 与测试直接调用）。"""
        days = int(getattr(settings, "terminal_idle_reap_days", 7) or 0)
        if days <= 0:
            return {"days": 0, "hosts": 0, "killed": []}
        # 延迟导入：ssh_pool / 路由模块在应用装配期才就绪，且避免模块级互相引用
        from .routers.hosts import host_to_conn_dict
        from .routers.terminal import _tmux_exec      # tmux 引号口径只留一处
        from .ssh_pool import pool

        rows = db.query("SELECT * FROM hosts")
        now = time.time()
        killed_all: List[Dict[str, Any]] = []
        for row in rows:
            mid = (row["mid"] or "").strip() or str(row["id"])
            try:
                client = pool.checkout(host_to_conn_dict(row))
            except Exception as e:
                log.debug("[%s] 终端回收跳过（SSH 不可达）：%s", mid, e)
                continue
            try:
                killed = reap_host_client(lambda cmd: _tmux_exec(client, cmd), now, days)
            except Exception as e:
                log.debug("[%s] 终端回收跳过：%s", mid, e)
                killed = []
            finally:
                pool.checkin(client)
            for k in killed:
                killed_all.append(dict(k, mid=mid))
                log.info("[%s] 回收空闲终端会话 %s（%.1f 天无人连接，pane 停在 %s）",
                         mid, k["name"], k["age_days"], "/".join(k["panes"]))
                db.log_action(row["id"], "system", "terminal.auto_reap", "",
                              "会话 %s：建了 %.1f 天无客户端连接、pane=%s"
                              % (k["name"], k["age_days"], ",".join(k["panes"])))
        # 每轮留一行审计：这是个会自动杀远程会话的后台任务，「它到底跑没跑、扫到了什么」
        # 得能在审计流水里看到，而不是只在动手时才有痕迹（每 6 小时一行，随保留期滚动）
        db.log_action(None, "system", "terminal.auto_sweep", "",
                      "阈值 %d 天；主机 %d 台；回收 %d 个" % (days, len(rows), len(killed_all)))
        return {"days": days, "hosts": len(rows), "killed": killed_all}
