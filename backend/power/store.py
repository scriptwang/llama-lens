"""功耗模块数据访问层（独立 SQLite：data/power.db，与 history/gateway 同模式）。

- power_policy：全局策略（id=1 单行）。
- power_host_config：每主机功耗参数 + WOL MAC/广播 + 动作授权开关。
- power_actions：动作审计（log/suspend/poweroff/wake/idle_start/idle_break）。
- power_reports：夜间报告（Markdown 全文）。

独立成库的原因：策略/WOL 属"控制面"数据，与只读监控时序（history.db）、
网关（gateway.db）解耦，各自迁移/清理互不影响。兼容 Python 3.9。
"""
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

log = logging.getLogger("llmlens.powerstore")

SCHEMA = """
CREATE TABLE IF NOT EXISTS power_policy (
  id INTEGER PRIMARY KEY CHECK (id=1),
  enabled INTEGER NOT NULL DEFAULT 0,
  window_start TEXT NOT NULL DEFAULT '00:00',
  window_end TEXT NOT NULL DEFAULT '09:00',
  idle_minutes INTEGER NOT NULL DEFAULT 180,
  action TEXT NOT NULL DEFAULT 'log',
  check_sessions INTEGER NOT NULL DEFAULT 1,
  report_at TEXT NOT NULL DEFAULT '09:35'
    -- 09:35 而不是 09:05：报告统计区间固定 D-1 21:00 → D 09:30（report.py WINDOW_END_HM），
    -- 生成时刻早于 09:30 就必然缺最后那一段的样本
);
CREATE TABLE IF NOT EXISTS power_host_policy (
  mid TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 0,
  window_start TEXT NOT NULL DEFAULT '00:00',
  window_end TEXT NOT NULL DEFAULT '09:00',
  idle_minutes INTEGER NOT NULL DEFAULT 180,
  action TEXT NOT NULL DEFAULT 'log',
  check_sessions INTEGER NOT NULL DEFAULT 1
  -- 只存这 6 个字段：report_at 是面板级设置（夜间报告全面板一天只生成一张），
  -- 继续放 power_policy 全局行。每主机行不存 report_at，避免「每台一个报告时刻」的
  -- 假象（调度器也只按全局 report_at 触发）
);
CREATE TABLE IF NOT EXISTS power_host_config (
  mid TEXT PRIMARY KEY,
  mac TEXT NOT NULL DEFAULT '',
  broadcast TEXT NOT NULL DEFAULT '10.0.0.255',
  base_w REAL NOT NULL DEFAULT 40.0,      -- 2026-11-30 退役：不再读写（列保留避免迁移风险）
  cpu_idle_w REAL,                        -- 单路 CPU 空闲 W（NULL=未填；首次升级把旧默认猜测 45 清掉，见迁移）
  cpu_max_w REAL NOT NULL DEFAULT 135.0,  -- 2026-11-30 退役
  gpu_power_w REAL NOT NULL DEFAULT 25.0, -- 2026-11-30 退役
  gpu_util_pct REAL NOT NULL DEFAULT 10.0,-- 2026-11-30 退役
  cpu_pct REAL NOT NULL DEFAULT 5.0,      -- 2026-11-30 退役
  idle_power_w REAL NOT NULL DEFAULT 0,   -- 2026-11-30 退役：判定线由三值推导（见 estimator）
  actions_allowed INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  gpu_idle_w REAL,                        -- 单卡空闲 W（NULL=未填；nvidia-smi 实测或手填）
  mobo_idle_w REAL,                       -- 主板空闲 W（NULL=未填；软件不可测，只能手填）
  cpu_count INTEGER                       -- CPU 路数（探测回填；NULL 按 1）
);
CREATE TABLE IF NOT EXISTS power_actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mid TEXT NOT NULL,
  ts INTEGER NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_power_actions_ts ON power_actions(ts);
CREATE TABLE IF NOT EXISTS power_reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL UNIQUE,
  generated_at INTEGER NOT NULL,
  content TEXT NOT NULL,
  summary TEXT
  -- 结构化摘要 JSON（build_report 第二返回值：每主机 online/idle/energy/hourly/events）。
  -- 前端【夜间报告】按主机渲染图表读它，不解析 Markdown 全文；旧库缺列自动 ALTER 补
);
CREATE TABLE IF NOT EXISTS power_pending_restore (
  mid TEXT PRIMARY KEY,
  unit TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  ts REAL NOT NULL
  -- 挂起前因内存保护停掉的服务（systemd unit）在此挂号：主机醒来（SSH 恢复上线）
  -- 后由策略自动拉起并清号。必须落库——挂起后面板也可能重启，内存挂号会丢。
);

CREATE TABLE IF NOT EXISTS power_flow (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mid TEXT NOT NULL,
  flow TEXT NOT NULL,
  step TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'ok',
  detail TEXT NOT NULL DEFAULT '',
  ts REAL NOT NULL
  -- 挂起/唤醒的分步流水（2026-11-18 用户点单「点按钮要看得到过程」）：
  -- flow: suspend / poweroff / wake；step: begin / check_mem / stop_unit / send_cmd
  --       / wol_sent / ssh_up / start_unit / verify；status: ok / skip / fail。
  -- 与 power_actions（人读的文本审计）并存：audit 说发生了什么，flow 供 UI 按步渲染。
);
CREATE INDEX IF NOT EXISTS idx_power_flow_mid ON power_flow(mid, id);
"""

# 动作白名单（log 为安全默认）
ACTIONS = ("log", "suspend", "poweroff")
RE_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# power_host_config 允许写入的字段（API 白名单）。
# 2026-11-30 三值定待机：只留 gpu_idle_w/cpu_idle_w/mobo_idle_w + 探测的 cpu_count；
# base_w/cpu_max_w/gpu_power_w/gpu_util_pct/cpu_pct/idle_power_w 退出白名单（列留在库里历史可读）。
HOST_CFG_FIELDS = ("mac", "broadcast", "gpu_idle_w", "cpu_idle_w", "mobo_idle_w",
                   "cpu_count", "actions_allowed", "note")


def parse_hhmm(s: str) -> int:
    """'HH:MM' → 当日分钟数；格式非法抛 ValueError。"""
    m = RE_HHMM.match(str(s).strip())
    if not m:
        raise ValueError("时间格式应为 HH:MM，当前: %r" % (s,))
    return int(m.group(1)) * 60 + int(m.group(2))


# 窗口"止"额外允许 24:00 = 止于当日结束（含 23:59 那一分钟），用于表达"全天检测"。
# 没有它，全天无法表达：HH:MM 最大 23:59 会漏掉 23:59；而 start=end=00:00 在
# [start,end) 语义下是空窗口（永远不检测）——用户想"30 分钟空闲就挂起"时必踩。
END_OF_DAY = "24:00"
END_OF_DAY_MIN = 24 * 60


def parse_hm_end(s: str) -> int:
    """窗口止时刻解析：'24:00' → 1440，其余走 parse_hhmm（起点不接受 24:00）。"""
    v = str(s).strip()
    if v == END_OF_DAY:
        return END_OF_DAY_MIN
    return parse_hhmm(v)


def resolve_tz(name: str):
    """把配置里的时区名解析为 tzinfo；空=跟随系统（旧行为），坏名=None+告警。
    存在理由（2026-11-28 prod 事故）：容器 TZ=UTC 时窗口 00:00-09:00 实际盖住北京
    白天 08:00-17:00，白天 suspend/poweroff 误杀。判窗时区必须显式，不赌宿主/容器。"""
    if not name or not str(name).strip():
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name).strip())
    except Exception:
        log.warning("[power] 无效时区 %r，功耗判窗回退系统本地时区", name)
        return None


def in_window(window_start: str, window_end: str, ts: Optional[float] = None,
              tz=None) -> bool:
    """当前时刻是否处于 [start, end) 窗口；支持跨午夜（22:00 → 06:00）
    与全天（00:00 → 24:00）。tz=None=系统本地（旧行为）。"""
    from datetime import datetime
    cur = datetime.fromtimestamp(ts or time.time(), tz)
    cur_min = cur.hour * 60 + cur.minute
    s, e = parse_hhmm(window_start), parse_hm_end(window_end)
    if s <= e:
        return s <= cur_min < e
    return cur_min >= s or cur_min < e


class PowerStore:
    """SQLite 读写（单连接 + 锁；控制面数据量小，同步 API 即可）。"""

    def __init__(self, db_path: str):
        d = os.path.dirname(db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        # 旧库补列（CREATE IF NOT EXISTS 对已存在的表无效）：power_reports.summary
        cols = [r[1] for r in self._conn.execute(
            "PRAGMA table_info(power_reports)").fetchall()]
        if "summary" not in cols:
            self._conn.execute("ALTER TABLE power_reports ADD COLUMN summary TEXT")
            self._conn.commit()
        hcols = [r[1] for r in self._conn.execute(
            "PRAGMA table_info(power_host_config)").fetchall()]
        if "idle_power_w" not in hcols:
            self._conn.execute("ALTER TABLE power_host_config ADD COLUMN idle_power_w REAL NOT NULL DEFAULT 0")
            self._conn.commit()
        # 2026-11-30 三值定待机：新列（旧库补列；新库 CREATE 已含）
        for col, decl in (("gpu_idle_w", "REAL"), ("mobo_idle_w", "REAL"),
                         ("cpu_count", "INTEGER")):
            if col not in hcols:
                self._conn.execute(
                    "ALTER TABLE power_host_config ADD COLUMN %s %s" % (col, decl))
        # 一次性迁移用标记判定，不按「列缺失」判定：半途升级的库（列已补、45 未清）
        # 按列缺失判会被漏掉——dev 库实测就是这个状态。
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS power_meta "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if self._conn.execute(
                "SELECT 1 FROM power_meta WHERE key='three_value_v1'").fetchone() is None:
            # 第一次升级清掉旧列默认 45：那是软件猜的瓦数，不是用户填的，
            # 猜的数字不配拥有判定线（不填 → 判定线不成立 → 永不判空闲）。
            hinfo = {r[1]: r for r in self._conn.execute(
                "PRAGMA table_info(power_host_config)").fetchall()}
            if "cpu_idle_w" in hinfo:
                if hinfo["cpu_idle_w"][3]:
                    # 旧 schema 里 cpu_idle_w 是 NOT NULL DEFAULT 45.0：UPDATE 置 NULL 会撞
                    # IntegrityError（升级直接崩）。SQLite 不能 ALTER 列定义 → 重建表；
                    # 重建前 checkpoint 落盘并留一份 .pre3v 备份（同名只建一次）。
                    self._conn.commit()
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    if not os.path.exists(db_path + ".pre3v"):
                        shutil.copy2(db_path, db_path + ".pre3v")
                    log.warning("power_host_config.cpu_idle_w 为 NOT NULL（旧 schema），"
                                "重建表迁移；备份: %s.pre3v", db_path)
                    # 列定义与上方 SCHEMA 的 power_host_config 保持一致
                    self._conn.executescript(
                        "CREATE TABLE power_host_config_new ("
                        "  mid TEXT PRIMARY KEY,"
                        "  mac TEXT NOT NULL DEFAULT '',"
                        "  broadcast TEXT NOT NULL DEFAULT '10.0.0.255',"
                        "  base_w REAL NOT NULL DEFAULT 40.0,"
                        "  cpu_idle_w REAL,"
                        "  cpu_max_w REAL NOT NULL DEFAULT 135.0,"
                        "  gpu_power_w REAL NOT NULL DEFAULT 25.0,"
                        "  gpu_util_pct REAL NOT NULL DEFAULT 10.0,"
                        "  cpu_pct REAL NOT NULL DEFAULT 5.0,"
                        "  idle_power_w REAL NOT NULL DEFAULT 0,"
                        "  actions_allowed INTEGER NOT NULL DEFAULT 0,"
                        "  note TEXT NOT NULL DEFAULT '',"
                        "  gpu_idle_w REAL,"
                        "  mobo_idle_w REAL,"
                        "  cpu_count INTEGER"
                        ");"
                        "INSERT INTO power_host_config_new"
                        "  (mid, mac, broadcast, base_w, cpu_idle_w, cpu_max_w, gpu_power_w,"
                        "   gpu_util_pct, cpu_pct, idle_power_w, actions_allowed, note,"
                        "   gpu_idle_w, mobo_idle_w, cpu_count)"
                        "  SELECT mid, mac, broadcast, base_w,"
                        "         CASE WHEN cpu_idle_w=45.0 THEN NULL ELSE cpu_idle_w END,"
                        "         cpu_max_w, gpu_power_w, gpu_util_pct, cpu_pct,"
                        "         idle_power_w, actions_allowed, note, gpu_idle_w,"
                        "         mobo_idle_w, cpu_count"
                        "  FROM power_host_config;"
                        "DROP TABLE power_host_config;"
                        "ALTER TABLE power_host_config_new RENAME TO power_host_config;")
                else:
                    self._conn.execute(
                        "UPDATE power_host_config SET cpu_idle_w=NULL WHERE cpu_idle_w=45.0")
            # 标记落库：此后即使用户手填 45，重开也不会被误清
            self._conn.execute(
                "INSERT INTO power_meta(key, value) VALUES ('three_value_v1', '1')")
        self._conn.commit()
        if not self._conn.execute("SELECT 1 FROM power_policy WHERE id=1").fetchone():
            self._conn.execute("INSERT INTO power_policy(id) VALUES (1)")
        self._conn.commit()
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()

    # ------------------------------------------------------------------
    # 全局策略
    # ------------------------------------------------------------------
    def get_policy(self) -> Dict[str, Any]:
        with self._lock:
            r = self._conn.execute("SELECT * FROM power_policy WHERE id=1").fetchone()
        return dict(r)

    def set_policy(self, d: Dict[str, Any]) -> Dict[str, Any]:
        """整行更新（API 层已校验；此处二次兜底）。"""
        v = self._validate_policy(d, want_report_at=True)
        with self._lock:
            self._conn.execute(
                "UPDATE power_policy SET enabled=?, window_start=?, window_end=?,"
                " idle_minutes=?, action=?, check_sessions=?, report_at=? WHERE id=1",
                (v["enabled"], v["window_start"], v["window_end"], v["idle_minutes"],
                 v["action"], v["check_sessions"], v["report_at"]))
            self._conn.commit()
        return self.get_policy()

    @staticmethod
    def _validate_policy(d: Dict[str, Any], want_report_at: bool = False) -> Dict[str, Any]:
        """校验并规范化策略字段，返回规范化 dict（非法值抛 ValueError）。

        全局行与每主机行共用同一套字段语义；report_at 只属于全局行
        （面板级报告时刻），故仅 want_report_at=True 时校验。
        """
        ws, we = str(d.get("window_start", "00:00")), str(d.get("window_end", "09:00"))
        s_min, e_min = parse_hhmm(ws), parse_hm_end(we)
        # 起止相同 = 空窗口（[start,end) 语义下永不检测）。这种静默失效比报错更危险：
        # 用户以为"全天"就是 00:00→00:00（实测需求原文要"支持全天"，正是这个坑）。
        if s_min == e_min:
            raise ValueError("检测窗口起止相同（%s→%s）等于永不检测；全天请用 00:00 → 24:00"
                             % (ws, we))
        idle_min = int(d.get("idle_minutes", 180))
        if idle_min < 1:
            raise ValueError("idle_minutes 必须 ≥ 1")
        action = str(d.get("action", "log"))
        if action not in ACTIONS:
            raise ValueError("action 必须是 %s" % "/".join(ACTIONS))
        out = {
            "enabled": 1 if d.get("enabled") else 0,
            "window_start": ws, "window_end": we,
            "idle_minutes": idle_min, "action": action,
            "check_sessions": 1 if d.get("check_sessions") else 0,
        }
        if want_report_at:
            report_at = str(d.get("report_at", "09:35"))
            parse_hhmm(report_at)
            out["report_at"] = report_at
        return out

    # ------------------------------------------------------------------
    # 每主机策略（改一台只管一台；无行时回退全局行作默认）
    # ------------------------------------------------------------------
    def get_host_policy(self, mid: str) -> Dict[str, Any]:
        """取主机策略视图：有行用行，无行回退全局行；report_at 恒取全局行。

        不做迁移播种的原因：改造前所有主机本来就共享同一个全局值，改造后每台
        「未保存过的主机」继续读全局行 = 行为不变；某台第一次保存时才物化出
        自己的行，从那一刻起与其他主机解耦。
        """
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM power_host_policy WHERE mid=?", (mid,)).fetchone()
            g = self._conn.execute(
                "SELECT * FROM power_policy WHERE id=1").fetchone()
        base = dict(r) if r else dict(g)
        base["report_at"] = g["report_at"]
        return base

    def set_host_policy(self, mid: str, d: Dict[str, Any]) -> Dict[str, Any]:
        """upsert 主机策略整行（6 字段；report_at 不落主机行）。返回保存后的视图。"""
        v = self._validate_policy(d)  # 不含 report_at
        with self._lock:
            exists = self._conn.execute(
                "SELECT mid FROM power_host_policy WHERE mid=?", (mid,)).fetchone()
            if exists:
                self._conn.execute(
                    "UPDATE power_host_policy SET enabled=?, window_start=?, window_end=?,"
                    " idle_minutes=?, action=?, check_sessions=? WHERE mid=?",
                    (v["enabled"], v["window_start"], v["window_end"], v["idle_minutes"],
                     v["action"], v["check_sessions"], mid))
            else:
                self._conn.execute(
                    "INSERT INTO power_host_policy"
                    " (mid, enabled, window_start, window_end, idle_minutes, action, check_sessions)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (mid, v["enabled"], v["window_start"], v["window_end"],
                     v["idle_minutes"], v["action"], v["check_sessions"]))
            self._conn.commit()
        return self.get_host_policy(mid)

    # ------------------------------------------------------------------
    # 每主机配置
    # ------------------------------------------------------------------
    def get_host_config(self, mid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM power_host_config WHERE mid=?", (mid,)).fetchone()
        return dict(r) if r else None

    def get_all_host_configs(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM power_host_config").fetchall()
        return {r["mid"]: dict(r) for r in rows}

    def upsert_host_config(self, mid: str, **fields: Any) -> None:
        """按白名单 upsert（未提供的字段保持不变；新主机自动建行取默认值）。"""
        clean = {k: v for k, v in fields.items() if k in HOST_CFG_FIELDS}
        if not clean:
            return
        with self._lock:
            row = self._conn.execute(
                "SELECT mid FROM power_host_config WHERE mid=?", (mid,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO power_host_config (mid) VALUES (?)", (mid,))
            sets = ",".join("%s=?" % k for k in clean)
            self._conn.execute(
                "UPDATE power_host_config SET %s WHERE mid=?" % sets,
                list(clean.values()) + [mid])
            self._conn.commit()

    def delete_host_config(self, mid: str) -> bool:
        """删主机时一并清掉它的功耗配置。

        `power_host_config.mid` 是 TEXT 主键，跟 hosts 之间没有外键级联；不删的后果不是
        「多一行难看」：WOL MAC、广播地址、功率模型、动作授权都按 mid 存，同名 mid 再建一次
        主机就会继承上一台的配置（换了网卡还照旧往旧 MAC 发 magic packet）。
        power_host_policy 的主机策略行同理一并清掉（否则同名 mid 重建还会继承上一台的
        空闲策略）。power_actions 是审计流水，保留。返回是否真删掉一行。
        """
        with self._lock:
            cur = self._conn.execute("DELETE FROM power_host_config WHERE mid=?", (mid,))
            self._conn.execute("DELETE FROM power_host_policy WHERE mid=?", (mid,))
            self._conn.execute("DELETE FROM power_pending_restore WHERE mid=?", (mid,))
            self._conn.commit()
        return bool(cur.rowcount)

    # ------------------------------------------------------------------
    # 挂起前内存保护的服务挂号（醒来后自动拉起）
    # ------------------------------------------------------------------
    def set_pending_restore(self, mid: str, unit: str, reason: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO power_pending_restore(mid, unit, reason, ts) VALUES (?,?,?,?) "
                "ON CONFLICT(mid) DO UPDATE SET unit=excluded.unit, reason=excluded.reason, "
                "ts=excluded.ts",
                (mid, unit, reason, time.time()))
            self._conn.commit()

    def get_pending_restore(self, mid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM power_pending_restore WHERE mid=?", (mid,)).fetchone()
        return dict(r) if r else None

    def clear_pending_restore(self, mid: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM power_pending_restore WHERE mid=?", (mid,))
            self._conn.commit()
        return bool(cur.rowcount)

    # ------------------------------------------------------------------
    # 挂起/唤醒分步流水（UI 按步渲染；audit 仍是人读审计）
    # ------------------------------------------------------------------
    def add_flow(self, mid: str, flow: str, step: str,
                 status: str = "ok", detail: str = "") -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO power_flow(mid, flow, step, status, detail, ts) "
                "VALUES (?,?,?,?,?,?)",
                (mid, flow, step, status, detail, time.time()))
            self._conn.commit()
            return cur.lastrowid

    def list_flow(self, mid: str, after_id: int = 0, limit: int = 80) -> List[Dict[str, Any]]:
        """id 升序返回（前端按游标增量拉；limit 取尾部最近一段）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM power_flow WHERE mid=? AND id>? ORDER BY id DESC LIMIT ?",
                (mid, after_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ------------------------------------------------------------------
    # 动作审计
    # ------------------------------------------------------------------
    def record_action(self, mid: str, action: str, detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO power_actions (mid, ts, action, detail) VALUES (?,?,?,?)",
                (mid, int(time.time()), action, detail or ""))
            self._conn.commit()

    def list_actions(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT mid, ts, action, detail FROM power_actions "
                "ORDER BY ts DESC, id DESC LIMIT ?", (min(limit, 500),)).fetchall()
        return [dict(r) for r in rows]

    def page_actions(self, mid: Optional[str] = None, limit: int = 25,
                     offset: int = 0,
                     start: Optional[int] = None, end: Optional[int] = None) -> Dict[str, Any]:
        """审计日志分页：mid 为空 = 全部主机；start/end（epoch 秒）按时间区间过滤，
        与功耗页顶部统一时间带同源。

        返回 ``{rows, total, limit, offset}``。老接口 list_actions 留着不动，
        因为功耗概览/报告还要用它取最近若干条。
        """
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        conds, args = [], []
        if mid:
            conds.append("mid=?")
            args.append(mid)
        if start is not None:
            conds.append("ts>=?")
            args.append(int(start))
        if end is not None:
            conds.append("ts<=?")
            args.append(int(end))
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) FROM power_actions %s" % where, args).fetchone()[0]
            rows = self._conn.execute(
                "SELECT mid, ts, action, detail FROM power_actions %s "
                "ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?" % where,
                args + [limit, offset]).fetchall()
        return {"rows": [dict(r) for r in rows], "total": int(total),
                "limit": limit, "offset": offset}

    # ------------------------------------------------------------------
    # 夜间报告
    # ------------------------------------------------------------------
    def save_report(self, date_str: str, content: str,
                    summary: Optional[Dict[str, Any]] = None) -> None:
        payload = json.dumps(summary, ensure_ascii=False) if summary is not None else None
        with self._lock:
            self._conn.execute(
                "INSERT INTO power_reports (date, generated_at, content, summary) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(date) DO UPDATE SET generated_at=excluded.generated_at,"
                " content=excluded.content, summary=excluded.summary",
                (date_str, int(time.time()), content, payload))
            self._conn.commit()

    def get_report(self, date_str: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM power_reports WHERE date=?", (date_str,)).fetchone()
        return dict(r) if r else None

    def list_reports(self, limit: int = 14) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT date, generated_at FROM power_reports ORDER BY date DESC LIMIT ?",
                (min(limit, 60),)).fetchall()
        return [dict(r) for r in rows]
