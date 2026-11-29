"""功耗策略调度器（PowerScheduler）。

- 不重复 SSH 采集：直接读各主机 SshPoller.metrics 共享输出；
- 策略窗口内判定空闲并累计空闲时长，满足连续空闲 ≥ idle_minutes
  时执行 log / suspend / poweroff（该主机 actions_allowed=0 时
  自动降级为 log + 事件，防误挂起的安全底线）；
- asyncio 单任务调度（20s tick）。tick 异常只记 last_error + 日志，
  任务绝不死亡（idlehub 教训：裸 except: pass 曾致调度静默死亡）；
- report_at 起自动生成夜间报告（窗口 D-1 21:00 → D 09:30；当天错过
  report_at 那一分钟会在后续 tick 补生成，不再要求面板正好活着）。

两道防抖闸门（2026-11-08）：判定侧 idle.py 的进入-idle 迟滞（连续 3 tick），
审计侧 SPELL_LOG_DELAY_S（空闲段满 5 分钟才写 idle_start/idle_break）。
两者都不削弱挂起安全性：离开 idle 立即清零累计，碎段照样打断计时。

执行挂起/关机复用监控器现有 SSH 连接（mon.ssh.exec_command），
suspend 后连接断开属预期（与 idlehub 行为一致）。
兼容 Python 3.9。
"""
import asyncio
import logging
import shlex
import socket
import time
from datetime import datetime
from typing import Any, Dict, Optional

from .estimator import normalize_cfg
from .idle import SETTLE_IDLE_TICKS, PowerDetector
from .report import build_report, today_report_date
from .store import in_window, parse_hhmm, resolve_tz

log = logging.getLogger("llmlens.power")

TICK_S = 20.0

# 空闲段持续满该秒数才写 idle_start/idle_break 审计与事件。
# 阈值线附近的抖动会切出大量 20~60s 碎段，除了把 power_actions 和 events 刷成
# 噪音没有别的作用（实测 2026-11-06 00:02–00:32 tvai 刷出 30+ 对，累计 108/107 行）。
# 注意：空闲累计的清零与此无关——碎段不写日志，但立即中断累计（见 _break_idle）。
SPELL_LOG_DELAY_S = 300.0

# 挂起前内存保护阈值：已用内存 ≥ 此百分比时，先停掉主机配置的 systemd 服务
# （推理引擎是这些机器上最大的 RAM 占用者）再挂起——53GB 用量直接 suspend，
# 混合休眠/镜像写盘会把机器拖死（2026-11-18 用户实报）。停掉的服务挂号在
# power_pending_restore，主机醒来（SSH 恢复）后自动拉起。
SUSPEND_MEM_PCT = 80.0

# who 会话排除列表的 ctl settings 键（逗号分隔 IP/hostname 追加）
SETTINGS_MONITOR_PEERS_KEY = "power_monitor_peers"


def _my_ip() -> str:
    """本机 LAN 出口 IP（监控器自身 SSH 连接的 peer，需从真人会话中排除）。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 9))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ""


class PowerScheduler:
    """asyncio 单任务调度；由 main.py lifespan 启停。"""

    def __init__(self, registry, pstore, history,
                 event_sink=None, settle_idle_ticks: int = SETTLE_IDLE_TICKS,
                 timezone: str = ""):
        """registry: MonitorRegistry；history: HistoryStore（报告用，可 None）；
        event_sink(mid, ev): 把 power_* 事件写入 history events 的回调（可 None）；
        settle_idle_ticks: 进入 idle 所需连续 tick 数（防抖，测试可缩短）；
        timezone: 判窗/报告时区（IANA 名，如 Asia/Shanghai）。空=跟随系统——
        prod 曾因容器 TZ=UTC 把 00:00-09:00 窗口执行成北京白天（2026-11-28），
        部署时必须显式配置，见 config.yaml power.timezone。"""
        self.registry = registry
        self.pstore = pstore
        self.history = history
        self.event_sink = event_sink
        self.settle_idle_ticks = settle_idle_ticks
        self.tz = resolve_tz(timezone)
        self.detectors: Dict[str, PowerDetector] = {}
        self.monitor_peers = self._build_monitor_peers()
        self.last_tick = 0.0
        self.last_error: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._stopped = False
        self._last_report_date: Optional[str] = None
        # 每主机上一次观测到的 SSH 在线态（None=还没看过）。False→True 跳变 = 醒来/上线，
        # 触发「挂起前停掉的服务」自动恢复。
        self._ssh_up: Dict[str, Optional[bool]] = {}

    # ------------------------------------------------------------------
    def _build_monitor_peers(self) -> set:
        peers = {socket.gethostname(), "localhost", "", "console", "(none)"}
        ip = _my_ip()
        if ip:
            peers.add(ip)
        try:
            from ..ctl import database as ctl_db
            row = ctl_db.query_one(
                "SELECT value FROM settings WHERE key=?",
                (SETTINGS_MONITOR_PEERS_KEY,))
            if row and row.get("value"):
                peers.update(p.strip() for p in str(row["value"]).split(",")
                             if p.strip())
        except Exception:
            pass  # ctl db 未初始化（测试环境）不影响运行
        return peers

    def _host_cfg(self, mid: str) -> Dict[str, Any]:
        return normalize_cfg(self.pstore.get_host_config(mid))

    def _emit(self, mid: str, level: str, type_: str, msg: str) -> None:
        ev = {"ts": time.time(), "level": level, "type": type_, "msg": msg}
        if self.event_sink is not None:
            try:
                self.event_sink(mid, ev)
            except Exception:
                log.exception("[power] 事件写入失败: %s/%s", mid, type_)

    # ------------------------------------------------------------------
    async def start(self) -> None:
        if self._task is None:
            self._stopped = False
            self._task = asyncio.create_task(self._loop(), name="power-scheduler")
            log.info("[power] PowerScheduler 已启动（tick %.0fs，监控 peer: %s）",
                     TICK_S, ",".join(sorted(p for p in self.monitor_peers if p)))

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
            log.info("[power] PowerScheduler 已停止")

    def health(self) -> Dict[str, Any]:
        return {
            "running": self._task is not None and not self._task.done(),
            "last_tick": self.last_tick,
            "last_error": self.last_error,
            "tick_s": TICK_S,
        }

    # ------------------------------------------------------------------
    async def _loop(self) -> None:
        while not self._stopped:
            try:
                await self.tick_once()
            except Exception as e:
                # 心跳自愈：异常落盘 last_error + 日志，任务继续
                self.last_error = "%s tick 异常: %r" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), e)
                log.exception("[power] tick 异常（任务继续）")
            # 心跳 = 循环存活（tick 异常不阻塞心跳；异常看 last_error）
            self.last_tick = time.time()
            try:
                await asyncio.sleep(TICK_S)
            except asyncio.CancelledError:
                return

    # ------------------------------------------------------------------
    async def tick_once(self) -> None:
        gpolicy = self.pstore.get_policy()
        now = time.time()
        now_local = datetime.fromtimestamp(now, self.tz)

        # 实时态评估始终执行（功耗页常态可见）；策略启用才累计空闲/执行动作。
        # 空闲判定按主机各自的策略（power_host_policy；未保存过的主机回退全局行），
        # 「改一台只管一台」——不再一台改了全员跟着变。
        for mid, mon in list(self.registry.monitors.items()):
            try:
                await self._tick_host(mid, mon, self.pstore.get_host_policy(mid), now)
            except Exception:
                log.exception("[power] %s 主机 tick 失败", mid)

        # 夜间报告（与策略启停无关，report_at 时刻总生成；report_at 是面板级设置，
        # 取全局行，不随主机策略走）
        report_at_min = parse_hhmm(gpolicy["report_at"])
        cur_min = now_local.hour * 60 + now_local.minute
        today = now_local.strftime("%Y-%m-%d")
        # >= 而不是 ==：用 == 等于把当天的报告押在"面板正好活着且正好跑过那一分钟"上
        # ——report_at 前后重启一次，那天就永远没有报告。窗口（D-1 21:00 → D 09:30）在
        # report_at 之后补生成的时刻早已闭合，补出来的内容与准点生成一致（save_report 幂等）。
        # 注意 report_at 必须 ≥ 09:30，否则生成时最后那一段（09:30 之前）的样本还没落库：
        # 默认值已改为 09:35，UI 侧对早于 09:30 的设置会给警告。
        # 同日重复生成由 save_report 的 ON CONFLICT(date) upsert 兜底，不会堆重复行。
        if cur_min >= report_at_min and self._last_report_date != today:
            self._last_report_date = today
            try:
                await self._generate_report(today)
            except Exception:
                log.exception("[power] 夜间报告生成失败")

    async def _tick_host(self, mid: str, mon, policy: Dict[str, Any], now: float) -> None:
        d = self.detectors.setdefault(
            mid, PowerDetector(mid, self.monitor_peers, self.settle_idle_ticks))
        metrics = mon.ssh_poller.metrics
        hcfg = self._host_cfg(mid)
        # 上线跳变：断线后恢复（醒来/开机）→ 恢复挂起前被内存保护停掉的服务。
        # 放在策略 enabled 判断之前：挂号是之前某次挂起留下的，现在策略关了也得认账。
        up = bool(metrics.get("reachable"))
        was_up = self._ssh_up.get(mid)
        self._ssh_up[mid] = up
        if up and was_up is not True:
            # 上线跳变（WOL 唤醒/开机/断线恢复）：wake flow 的落地标记，前端时间线靠它闭合
            self.pstore.add_flow(mid, "wake", "ssh_up", "ok", "SSH 连接恢复")
            await self._restore_pending(mid, mon)
        ev = d.evaluate(metrics, hcfg, bool(policy["check_sessions"]))

        if not policy["enabled"]:
            # 策略停用：实时态已更新；不累计空闲、不发事件、不执行动作
            return

        # 用迟滞后的稳定态（d.state）而不是本 tick 即时值：抖动碎段既不进也不出 idle
        state = d.state or ev["state"]

        if state == "offline":
            if d.idle_since:
                self._break_idle(mid, d, now, "主机离线")
            return

        if not in_window(policy["window_start"], policy["window_end"], now, self.tz):
            if d.idle_since:
                self._break_idle(mid, d, now, "离开检测窗口 %s-%s" % (
                    policy["window_start"], policy["window_end"]))
            return

        if state != "idle":
            if d.idle_since:
                self._break_idle(mid, d, now, "负载恢复（%s）" % self._busy_why(d))
            return

        # 空闲
        if not d.idle_since:
            d.idle_since = now
            return

        idle_sec = now - d.idle_since
        if not d.idle_start_logged and idle_sec >= SPELL_LOG_DELAY_S:
            d.idle_start_logged = True
            # 逐卡口径（2026-11-29 用户：「GPU 合计」与逐卡判定口径错位，误导）
            gpus = d.details.get("gpus") or []
            gtxt = " / ".join("%.1f" % g["w"] if g.get("w") is not None else "?" for g in gpus) or "无读数"
            detail = ("空闲开始（连续 %.0f 分钟，CPU %s%%（阈值 %s%%），GPU 逐卡 %s W（阈值逐卡 %s W），估算 %.1f W）" % (
                idle_sec / 60.0, self._fmt(d.details.get("cpu_pct")), self._fmt(hcfg.get("cpu_pct")),
                gtxt, self._fmt(hcfg.get("gpu_power_w")), ev["est_w"] or 0.0))
            self._emit(mid, "info", "power_idle_start", detail)
            self.pstore.record_action(mid, "idle_start", detail)

        if idle_sec >= policy["idle_minutes"] * 60:
            await self._do_action(mid, mon, hcfg, policy, d, idle_sec)
            d.idle_since = now  # 动作后可再次触发（与 idlehub 一致）
            d.idle_start_logged = False

    @staticmethod
    def _busy_why(d) -> str:
        """空闲被打断时点名具体条件（审计里一句「负载恢复」不够用）。"""
        det = getattr(d, "details", None) or {}
        parts = []
        if not det.get("gpu_ok"):
            parts.append("GPU 超阈值")
        if not det.get("cpu_ok"):
            parts.append("CPU %s%% 超阈值" % PowerScheduler._fmt(det.get("cpu_pct")))
        if not det.get("sess_ok"):
            parts.append("有真人会话")
        return "; ".join(parts) or "指标恢复"

    def _break_idle(self, mid: str, d: PowerDetector, now: float, reason: str) -> None:
        """结束一段空闲累计：立即清零，但短空闲段不留审计/事件。

        累计清零与是否写日志是两件事：碎段不写审计，但照样打断空闲计时，
        所以挂起安全性完全不依赖这道噪音闸门。
        """
        dur = now - d.idle_since if d.idle_since else 0.0
        logged = d.idle_start_logged
        d.reset_idle()
        if logged:
            detail = "%s，空闲累计中断（累计 %.0f 分钟）" % (reason, dur / 60.0)
            self._emit(mid, "info", "power_idle_break", detail)
            self.pstore.record_action(mid, "idle_break", detail)
        else:
            log.debug("[power] %s 空闲段仅 %.0fs（< %.0fs），打断累计但不记审计",
                      mid, dur, SPELL_LOG_DELAY_S)

    @staticmethod
    def _fmt(v) -> str:
        return ("%g" % v) if v is not None else "?"

    async def manual_action(self, mid: str, action: str) -> str:
        """UI 手动挂起/关机：跳过检测窗口与空闲累计，复用同一条执行+审计路径。

        授权模型不另开一套：主机未开 actions_allowed 时手动动作同样拒绝——
        否则【允许自动动作】这道安全底线就多了个绕过口子（手动点一下就能关机）。
        """
        mon = self.registry.monitors.get(mid)
        if mon is None:
            raise KeyError("unknown host: %s" % mid)
        if action not in ("suspend", "poweroff"):
            raise ValueError("action 必须是 suspend/poweroff")
        hcfg = self._host_cfg(mid)
        if not hcfg.get("actions_allowed"):
            raise PermissionError(
                "%s 未开启【允许自动动作】，手动挂起/关机同样被拦截" % mid)
        ok = await self._do_action(mid, mon, hcfg, self.pstore.get_host_policy(mid),
                                   self.detectors.get(mid), 0.0,
                                   force_action=action, manual=True)
        if not ok:
            raise RuntimeError("%s 手动 %s 执行失败（原因见【功耗审计】）" % (mid, action))
        # 手动动作后打断当前空闲累计（与自动动作后的处理一致）
        d = self.detectors.get(mid)
        if d is not None:
            d.idle_since = None
            d.idle_start_logged = False
        return action

    async def _do_action(self, mid: str, mon, hcfg: Dict[str, Any],
                         policy: Dict[str, Any], d: Optional[PowerDetector],
                         idle_sec: float, force_action: Optional[str] = None,
                         manual: bool = False) -> bool:
        action = force_action or policy["action"]
        note = "（手动触发）" if manual else ""
        if action in ("suspend", "poweroff") and not hcfg.get("actions_allowed"):
            action = "log"
            note += "（actions_allowed 未开启，已自动降级为 log）"
        dur_h = idle_sec / 3600.0

        if action == "log":
            if manual:
                detail = "手动触发 dry-run：仅记录审计，未执行挂起/关机%s" % note
            else:
                detail = "空闲策略达成（连续空闲 %.1fh ≥ %dh），dry-run 未执行动作%s" % (
                    dur_h, policy["idle_minutes"] / 60.0, note)
            self._emit(mid, "info", "power_action", detail)
            self.pstore.record_action(mid, "action_log", detail)
            return True

        # suspend / poweroff：复用监控器 SSH 连接执行
        if d is not None:
            d.last_action = action
            d.last_action_ts = time.time()
        self.pstore.add_flow(mid, action, "begin", "ok",
                             ("手动触发" if manual else "空闲达标 %.1fh" % dur_h))
        guard_note = ""
        if action == "suspend":
            # 内存保护：RAM 占用高时先停引擎（最大 RAM 占用者）再挂——挂号待醒来恢复
            guard_note = await self._pre_suspend_guard(mid, mon)
        cmd = "systemctl suspend" if action == "suspend" else "systemctl poweroff"
        try:
            out = await mon.ssh.exec_command(cmd, timeout=30)
            if manual:
                base = "手动执行 %s" % action
            elif out is not None:
                base = "已执行 %s（连续空闲 %.1fh）" % (action, dur_h)
            else:
                base = "已发送 %s（连接断开=预期，连续空闲 %.1fh）" % (action, dur_h)
            detail = "%s%s" % (base, note) if manual else base
            detail += guard_note
            self._emit(mid, "warn", "power_action", detail)
            self.pstore.record_action(mid, "action_%s" % action, detail)
            # flow 终点=指令送达；主机真正下线由前端 watch/在线态确认
            self.pstore.add_flow(mid, action, "send_cmd", "ok", cmd)
        except Exception as e:
            detail = "动作 %s 失败: %s: %s" % (action, e.__class__.__name__, e)
            self._emit(mid, "error", "power_action", detail)
            self.pstore.record_action(mid, "action_error", detail)
            self.pstore.add_flow(mid, action, "send_cmd", "fail",
                                 "%s: %s" % (e.__class__.__name__, e))
            log.exception("[power] %s 动作执行失败", mid)
            return False
        return True

    # ------------------------------------------------------------------
    # 挂起前内存保护：高 RAM 占用先停引擎，醒来后自动拉起
    # ------------------------------------------------------------------
    async def _pre_suspend_guard(self, mid: str, mon) -> str:
        """返回审计后缀（无动作时空串）。绝不因保护失败而阻断挂起本身——
        保护是尽力而为，挂起是既定动作；失败只如实落审计。每步同时写 flow 供 UI。"""
        unit = (getattr(mon.cfg, "systemd_unit", "") or "").strip()
        mem = (mon.ssh_poller.metrics or {}).get("mem") or {}
        total = mem.get("total_mb") or 0
        used = mem.get("used_mb")
        if used is None or total <= 0:
            self.pstore.add_flow(mid, "suspend", "check_mem", "skip",
                                 "内存未采集，无法判断是否需停服务")
            return "（内存未采集，挂起前未做内存保护）"
        pct = 100.0 * used / total
        if pct < SUSPEND_MEM_PCT:
            self.pstore.add_flow(mid, "suspend", "check_mem", "ok",
                                 "内存已用 %.0f%%（%d/%d MB），低于保护线 %.0f%%，无需停服务"
                                 % (pct, used, total, SUSPEND_MEM_PCT))
            return ""
        if not unit:
            self.pstore.add_flow(mid, "suspend", "check_mem", "ok",
                                 "内存已用 %.0f%% ≥ %.0f%% 保护线" % (pct, SUSPEND_MEM_PCT))
            self.pstore.add_flow(mid, "suspend", "stop_unit", "skip",
                                 "该机未配置 systemd 服务，无从停起，直接挂起")
            return ("（内存 %.0f%% 偏高但未配置 systemd 服务，无从停起，直接挂起）" % pct)
        # 停服务 + 2 秒后读回释放量：一条命令拿到因果证据
        self.pstore.add_flow(mid, "suspend", "check_mem", "ok",
                             "内存已用 %.0f%%（%d/%d MB）≥ 保护线 %.0f%%，先停 %s"
                             % (pct, used, total, SUSPEND_MEM_PCT, unit))
        probe = ("systemctl stop %s; sleep 2; free -m | awk '/^Mem:/{print $3}'"
                 % shlex.quote(unit))
        out = await mon.ssh.exec_command(probe, timeout=30)
        if out is None:
            self.pstore.add_flow(mid, "suspend", "stop_unit", "fail",
                                 "停 %s 失败：连接已断" % unit)
            return "（内存 %.0f%%：尝试停 %s 失败——连接已断）" % (pct, unit)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        after = None
        if lines:
            try:
                after = int(lines[-1])
            except ValueError:
                pass
        self.pstore.set_pending_restore(
            mid, unit, "挂起前内存 %.0f%% ≥ %.0f%%，停服务待醒来恢复" % (pct, SUSPEND_MEM_PCT))
        freed = ("%dMB→%dMB" % (used, after)) if after is not None else "释放量未读到"
        self.pstore.add_flow(mid, "suspend", "stop_unit", "ok",
                             "已停 %s，内存 %s（已挂号，醒来自动拉起）" % (unit, freed))
        return "（内存 %.0f%%：已先停 %s，%s）" % (pct, unit, freed)

    async def _restore_pending(self, mid: str, mon) -> None:
        """主机上线跳变：把挂起前挂号停掉的服务拉起。start 幂等，可放心重试。"""
        pend = self.pstore.get_pending_restore(mid)
        if not pend:
            return
        unit = pend["unit"]
        probe = "systemctl start %s 2>&1; systemctl is-active %s" % (
            shlex.quote(unit), shlex.quote(unit))
        out = await mon.ssh.exec_command(probe, timeout=30)
        if out is None:
            # 刚上线通道未稳：保留挂号，下次上线跳变再试（不清号）
            self.pstore.add_flow(mid, "wake", "start_unit", "fail",
                                 "启动 %s 未成：连接断开，挂号保留待重试" % unit)
            self._emit(mid, "warn", "power_restore",
                       "恢复 %s 未确认（连接断开），挂号保留待重试" % unit)
            self.pstore.record_action(mid, "restore_retry",
                                      "恢复 %s：连接断开，保留挂号" % unit)
            return
        state = out.strip().splitlines()[-1] if out.strip() else "?"
        ok = state == "active"
        self.pstore.add_flow(mid, "wake", "start_unit", "ok",
                             "systemctl start %s（挂起前原因：%s）" % (unit, pend.get("reason") or "-"))
        self.pstore.add_flow(mid, "wake", "verify", "ok" if ok else "fail",
                             "is-active 读回：%s" % state)
        self.pstore.clear_pending_restore(mid)
        detail = "唤醒恢复 %s：%s（挂起前原因：%s）" % (unit, state, pend.get("reason") or "-")
        self._emit(mid, "info" if ok else "warn", "power_restore", detail)
        self.pstore.record_action(mid, "restore_%s" % ("ok" if ok else "fail"), detail)

    # ------------------------------------------------------------------
    async def _generate_report(self, date_str: str) -> None:
        if self.history is None:
            log.warning("[power] 未配置 history store，跳过报告生成")
            return
        hosts = []
        for mid, mon in list(self.registry.monitors.items()):
            hosts.append({"mid": mid, "name": mon.cfg.name or mid,
                          "cfg": self._host_cfg(mid),
                          "policy": self.pstore.get_host_policy(mid)})
        content, stats = await asyncio.get_running_loop().run_in_executor(
            None, build_report, self.history, self.pstore, hosts, date_str, self.tz)
        self.pstore.save_report(date_str, content, stats)
        self._emit(hosts[0]["mid"] if hosts else "-", "info", "power_report",
                   "夜间报告已生成: %s（总 %.1f Wh）" % (date_str, stats["total_wh"]))
        log.info("[power] 夜间报告已生成: %s（%d 主机，总 %.1f Wh）",
                 date_str, len(hosts), stats["total_wh"])
