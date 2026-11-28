import logging
import sqlite3
import threading
import time
from typing import Optional

from .config import settings

log = logging.getLogger(__name__)

# hosts 的建表语句单独成一个常量：旧库升级时要照这份新建表再搬数据（见
# _migrate_drop_legacy_addr），放在 SCHEMA 里就没法只取这一段。
HOSTS_DDL = """
CREATE TABLE IF NOT EXISTS hosts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  mid           TEXT    NOT NULL DEFAULT '' UNIQUE,
  alias         TEXT    NOT NULL DEFAULT '',
  host          TEXT    NOT NULL,
  port          INTEGER NOT NULL DEFAULT 22,
  username      TEXT    NOT NULL,
  encrypted_pwd TEXT,
  auth_type     TEXT    NOT NULL DEFAULT 'password',
  key_passphrase_enc TEXT,
  key_path      TEXT,
  browse_paths  TEXT    NOT NULL DEFAULT '',
  monitor_enabled INTEGER NOT NULL DEFAULT 1,
  -- 只有采集节奏保留 llama_ 前缀：llama.cpp 的 HTTP 轮询器（LlamaPoller）确实是它自己的
  -- 一路节奏。地址不在这里——主机地址就是 host，引擎地址是 engine_host/engine_port。
  -- （旧版另有 llama_host/llama_port 一列一套端口，2026-11-10 折进 engine_* 后删除。）
  llama_interval REAL   NOT NULL DEFAULT 1.0,
  llama_slow_interval REAL NOT NULL DEFAULT 30.0,
  llama_timeout REAL    NOT NULL DEFAULT 3.0,
  ssh_interval  REAL    NOT NULL DEFAULT 2.0,
  ssh_keepalive INTEGER NOT NULL DEFAULT 15,
  ssh_timeout   REAL    NOT NULL DEFAULT 15.0,
  -- 进程身份三列的默认值必须是空：空 = 按引擎端口反查（见 docs/02 2026-11-10 节）。
  -- 这里写死 'llama-server' 会让任何省略列的插入长回 llama.cpp 的假身份，
  -- 进而把日志/服务/进程卡片全部指向一个不存在的单元。
  process_name  TEXT    NOT NULL DEFAULT '',
  systemd_unit  TEXT    NOT NULL DEFAULT '',
  log_source    TEXT    NOT NULL DEFAULT 'journal',
  log_unit      TEXT    NOT NULL DEFAULT '',
  log_path      TEXT,
  log_follow    INTEGER NOT NULL DEFAULT 1,
  log_catchup_sec INTEGER NOT NULL DEFAULT 30,
  disk_mounts   TEXT    NOT NULL DEFAULT '["/"]',
  thresholds    TEXT,
  gateway_excluded INTEGER NOT NULL DEFAULT 0,
  -- auto = 由引擎端口/HTTP 自证指纹反查引擎类型；写死 llama_cpp 会让非 llama 主机
  -- 用错解析器（详见 docs/02 引擎自动识别一节）。
  engine_type     TEXT    NOT NULL DEFAULT 'auto',
  -- engine_host 空 = 引擎就在 host 这个地址上（和 SSH 同一台）。只有引擎在别的地址才填。
  engine_host     TEXT    NOT NULL DEFAULT '',
  -- engine_port 0 = 用该引擎规格的默认端口（动态）；显式填了才钉住。
  engine_port     INTEGER NOT NULL DEFAULT 0,
  engine_interval REAL    NOT NULL DEFAULT 1.0,
  engine_slow_interval REAL NOT NULL DEFAULT 30.0,
  engine_timeout  REAL    NOT NULL DEFAULT 3.0,
  engine_api_key_enc TEXT,
  process_cmdline TEXT    NOT NULL DEFAULT '',
  created_at    TEXT    NOT NULL DEFAULT (datetime('now')),
  last_connected_at TEXT,
  UNIQUE (host, port, username)
)
"""

SCHEMA = HOSTS_DDL + """;

CREATE TABLE IF NOT EXISTS users (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  username      TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role          TEXT NOT NULL DEFAULT 'user',
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS user_grants (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind       TEXT    NOT NULL CHECK (kind IN ('page','host','model','scope')),
  pattern    TEXT    NOT NULL,
  created_at TEXT    NOT NULL DEFAULT (datetime('now')),
  UNIQUE (user_id, kind, pattern)
);

CREATE TABLE IF NOT EXISTS session_logs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  host_id      INTEGER REFERENCES hosts(id) ON DELETE SET NULL,
  user         TEXT NOT NULL DEFAULT 'admin',
  action       TEXT NOT NULL,
  service_name TEXT,
  detail       TEXT,
  ip           TEXT,
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_logs_host_time ON session_logs (host_id, created_at);

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_sessions (
  id          TEXT PRIMARY KEY,
  host_id     TEXT NOT NULL,
  user        TEXT NOT NULL DEFAULT 'admin',
  title       TEXT NOT NULL DEFAULT '新会话',
  created_at  INTEGER NOT NULL,
  updated_at  INTEGER NOT NULL,
  messages    TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS services_cache (
  host_id    INTEGER PRIMARY KEY,
  scanned_at INTEGER NOT NULL,
  payload    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_marks (
  host_id    INTEGER NOT NULL,
  path       TEXT    NOT NULL,
  color      TEXT    NOT NULL DEFAULT '',
  starred    INTEGER NOT NULL DEFAULT 0,
  dir        INTEGER NOT NULL DEFAULT -1,
  note       TEXT    NOT NULL DEFAULT '',
  updated_at TEXT    NOT NULL,
  PRIMARY KEY (host_id, path)
);

CREATE TABLE IF NOT EXISTS models_cache (
  host_id    INTEGER PRIMARY KEY,
  scanned_at INTEGER NOT NULL,
  partial    INTEGER NOT NULL DEFAULT 0,
  skipped    TEXT    NOT NULL DEFAULT '',
  payload    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_host ON chat_sessions (host_id, user, updated_at);
"""

_conn = None
_lock = threading.Lock()


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(settings.db_path, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
    return _conn


# 旧库迁移：新增列（列名 -> DDL 片段）
_HOSTS_MIGRATIONS = {
    "mid": "ALTER TABLE hosts ADD COLUMN mid TEXT NOT NULL DEFAULT ''",
    "key_path": "ALTER TABLE hosts ADD COLUMN key_path TEXT",
    "monitor_enabled": "ALTER TABLE hosts ADD COLUMN monitor_enabled INTEGER NOT NULL DEFAULT 1",
    # 没有 llama_host / llama_port：它们已被 _migrate_drop_legacy_addr 折进 engine_* 并删除。
    # 这里再加回来就等于把"两个端口维度"这个病根重新种下（网关 502、监控说在线那一类矛盾）。
    "llama_interval": "ALTER TABLE hosts ADD COLUMN llama_interval REAL NOT NULL DEFAULT 1.0",
    "llama_slow_interval": "ALTER TABLE hosts ADD COLUMN llama_slow_interval REAL NOT NULL DEFAULT 30.0",
    "llama_timeout": "ALTER TABLE hosts ADD COLUMN llama_timeout REAL NOT NULL DEFAULT 3.0",
    "ssh_interval": "ALTER TABLE hosts ADD COLUMN ssh_interval REAL NOT NULL DEFAULT 2.0",
    "ssh_keepalive": "ALTER TABLE hosts ADD COLUMN ssh_keepalive INTEGER NOT NULL DEFAULT 15",
    "ssh_timeout": "ALTER TABLE hosts ADD COLUMN ssh_timeout REAL NOT NULL DEFAULT 15.0",
    "process_name": "ALTER TABLE hosts ADD COLUMN process_name TEXT NOT NULL DEFAULT ''",
    "systemd_unit": "ALTER TABLE hosts ADD COLUMN systemd_unit TEXT NOT NULL DEFAULT ''",
    "log_source": "ALTER TABLE hosts ADD COLUMN log_source TEXT NOT NULL DEFAULT 'journal'",
    "log_unit": "ALTER TABLE hosts ADD COLUMN log_unit TEXT NOT NULL DEFAULT ''",
    "log_path": "ALTER TABLE hosts ADD COLUMN log_path TEXT",
    "log_follow": "ALTER TABLE hosts ADD COLUMN log_follow INTEGER NOT NULL DEFAULT 1",
    "log_catchup_sec": "ALTER TABLE hosts ADD COLUMN log_catchup_sec INTEGER NOT NULL DEFAULT 30",
    "disk_mounts": "ALTER TABLE hosts ADD COLUMN disk_mounts TEXT NOT NULL DEFAULT '[''/'']'",
    "thresholds": "ALTER TABLE hosts ADD COLUMN thresholds TEXT",
    "notify_enabled": "ALTER TABLE hosts ADD COLUMN notify_enabled INTEGER NOT NULL DEFAULT 0",
    "notify_type": "ALTER TABLE hosts ADD COLUMN notify_type TEXT NOT NULL DEFAULT 'wecom'",
    "notify_url": "ALTER TABLE hosts ADD COLUMN notify_url TEXT NOT NULL DEFAULT ''",
    "gateway_excluded": "ALTER TABLE hosts ADD COLUMN gateway_excluded INTEGER NOT NULL DEFAULT 0",
    "engine_type": "ALTER TABLE hosts ADD COLUMN engine_type TEXT NOT NULL DEFAULT 'auto'",
    "engine_host": "ALTER TABLE hosts ADD COLUMN engine_host TEXT NOT NULL DEFAULT ''",
    "engine_port": "ALTER TABLE hosts ADD COLUMN engine_port INTEGER NOT NULL DEFAULT 0",
    "engine_interval": "ALTER TABLE hosts ADD COLUMN engine_interval REAL NOT NULL DEFAULT 1.0",
    "engine_slow_interval": "ALTER TABLE hosts ADD COLUMN engine_slow_interval REAL NOT NULL DEFAULT 30.0",
    "engine_timeout": "ALTER TABLE hosts ADD COLUMN engine_timeout REAL NOT NULL DEFAULT 3.0",
    "engine_api_key_enc": "ALTER TABLE hosts ADD COLUMN engine_api_key_enc TEXT",
    "process_cmdline": "ALTER TABLE hosts ADD COLUMN process_cmdline TEXT NOT NULL DEFAULT ''",
}


# legacy 地址列：主机地址就是 host，引擎地址是 engine_host/engine_port。
# 旧版把同一件事存了两份（llama_host 通常是 host 的副本，llama_port 是第二套端口），
# 「面板说在线、网关打过去 502」这类矛盾正是两个端口维度打架打出来的。先折叠再删除。
LEGACY_ADDR_COLUMNS = ("llama_host", "llama_port")
# llama.cpp 的规格默认端口就是 8080：旧库里的 llama_port=8080 不带额外信息，折到
# engine_port 反而会把「用该引擎默认端口」这个动态语义钉死成 8080。只有非默认端口
# 才是用户真正表达过的意图，才值得搬。
LEGACY_DEFAULT_ENGINE_PORT = 8080


def _ddl_items(sql: str) -> list:
    """把建表语句括号里的内容拆成「列/约束」项。先去掉 -- 注释，再只按顶层逗号切分
    （DEFAULT (datetime('now')) 里的逗号在括号内，不算分隔符）。
    """
    body = sql[sql.index("(") + 1: sql.rindex(")")]
    body = "\n".join(line.split("--", 1)[0] for line in body.splitlines())
    items, depth, buf = [], 0, ""
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            items.append(" ".join(buf.split()))
            buf = ""
        else:
            buf += ch
    if buf.strip():
        items.append(" ".join(buf.split()))
    return [it for it in items if it]


def _reconciled_hosts_ddl(conn, new_name: str):
    """重建 hosts 的建表语句：代码声明过的列以 HOSTS_DDL 为准，这台库特有的列原样保留，
    legacy 地址列剔除。返回 (ddl, 顺带纠正的列名)。

    为什么不能照抄 HOSTS_DDL：在用库的完整列集合 = HOSTS_DDL + _HOSTS_MIGRATIONS 历年
    ADD COLUMN 加出来的列（notify_* 只存在于迁移表里）。照抄会把它们连同数据一起删掉。
    为什么也不能照抄旧库 DDL：列 DEFAULT 是改不掉的历史包袱——本机库里 process_name 还默认
    'llama-server'、systemd_unit/log_unit 默认 'llama-server(.service)'、engine_type 默认
    'llama_cpp'，HOSTS_DDL 早就改成留空 + auto，但 ALTER TABLE 改不了默认值，那笔修复一直没
    落到这台库上；disk_mounts 的默认值在旧库里还是 '['/']'（单引号，不是合法 JSON）。
    删列重建是顺手把默认值对齐代码的唯一机会。
    例外：mid 不取 HOSTS_DDL 的行内 UNIQUE——在用库靠 idx_hosts_mid 保证唯一，再叠一条行内
    UNIQUE 只会多出一个内容重复的唯一索引。
    """
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='hosts'").fetchone()[0]
    live_items = _ddl_items(sql)
    ddl_defs = {}
    for it in _ddl_items(HOSTS_DDL):
        ddl_defs[it.split(None, 1)[0].lower()] = it
    out, refreshed = [], []
    for it in live_items:
        name = it.split(None, 1)[0].lower()
        if name in LEGACY_ADDR_COLUMNS:
            continue
        better = ddl_defs.get(name)
        if better is not None and name != "mid" and better != it:
            out.append(better)
            refreshed.append(name)
        else:
            out.append(it)
    names = [it.split(None, 1)[0].lower() for it in live_items]
    present = [c for c in LEGACY_ADDR_COLUMNS if c in names]
    if len(out) != len(live_items) - len(present):
        raise RuntimeError("hosts 的 DDL 解析异常：应剔 %d 列，实际剔掉 %d 列（%r）"
                           % (len(present), len(live_items) - len(out), sorted(present)))
    return "CREATE TABLE %s (\n%s\n)" % (new_name, ",\n".join(out)), refreshed


def _migrate_drop_legacy_addr(conn) -> int:
    """把 llama_host/llama_port 折进 engine_* 后删列；返回搬走的行数（0=无需迁移）。

    折叠规则（必须先折后删，顺序反过来就丢信息）：
      engine_host：llama_host 与 host 不同才有信息量（引擎不在 SSH 那台机器上），相同就是副本。
      engine_port：engine_port 已填（0 = 用引擎默认，是合法语义）就不动；仅当 llama_port
                   是非默认端口时，视作用户的显式端口搬过去。

    本机 python3 自带 SQLite 3.34，没有 DROP COLUMN，所以走「建新表 → 搬数据 → 删旧表 → 改名」。
    新表 DDL 由 _reconciled_hosts_ddl 生成（HOSTS_DDL 为准 + 保留这台库特有的列），索引在删之前
    取出来、改名后原样重建；整段放在一个事务里，任何一步失败都 rollback，不会留下半迁移状态。

    调用顺序有要求：init_db 先跑 _HOSTS_MIGRATIONS 再跑这里，engine_* 这三列一定已经存在，
    折叠才有落点；反过来跑就是往不存在的列写值。
    """
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(hosts)").fetchall()]
    if not any(c in cols for c in LEGACY_ADDR_COLUMNS):
        return 0
    keep = [c for c in cols if c not in LEGACY_ADDR_COLUMNS]
    names = ", ".join(keep)
    new_ddl, refreshed = _reconciled_hosts_ddl(conn, "hosts_new")
    idx_ddls = [r[0] for r in conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='hosts' AND sql IS NOT NULL")]

    conn.commit()                      # PRAGMA foreign_keys 在事务里改不动，先把隐式事务结掉
    was_fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 逐列判断存在性：这两列历史上是分开加的，老库里可能只有其中一列
        sets, params = [], []
        if "llama_host" in cols:
            sets.append("""engine_host = CASE WHEN COALESCE(engine_host, '') = ''
                                                   AND COALESCE(llama_host, '') <> ''
                                                   AND llama_host <> host
                                              THEN llama_host ELSE engine_host END""")
        if "llama_port" in cols:
            sets.append("""engine_port = CASE WHEN COALESCE(engine_port, 0) = 0
                                                   AND COALESCE(llama_port, 0) NOT IN (0, ?)
                                              THEN llama_port ELSE engine_port END""")
            params.append(LEGACY_DEFAULT_ENGINE_PORT)
        conn.execute("UPDATE hosts SET " + ", ".join(sets), params)
        moved = conn.execute("SELECT COUNT(*) FROM hosts").fetchone()[0]
        conn.execute(new_ddl)
        got = [r["name"] for r in conn.execute("PRAGMA table_info(hosts_new)").fetchall()]
        if got != keep:
            raise RuntimeError("迁移后 hosts 列不符：期望 %s，实际 %s" % (keep, got))
        conn.execute("INSERT INTO hosts_new (%s) SELECT %s FROM hosts" % (names, names))
        max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM hosts_new").fetchone()[0]
        conn.execute("DROP TABLE hosts")
        conn.execute("ALTER TABLE hosts_new RENAME TO hosts")
        for ddl in idx_ddls:            # 删表会连带删索引，按原 DDL 重建（不止 idx_hosts_mid）
            conn.execute(ddl)
        if "idx_hosts_mid" not in [r["name"] for r in conn.execute("PRAGMA index_list(hosts)")]:
            conn.execute("CREATE UNIQUE INDEX idx_hosts_mid ON hosts(mid)")
        # AUTOINCREMENT 计数器：新表的 seq 行名是 hosts_new，改名后必须让 hosts 从原 max(id) 续上，
        # 否则新建主机可能拿到已被引用过的 id（外键会指到别人身上）。
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
            conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('hosts', 'hosts_new')")
            if max_id:
                conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('hosts', ?)", (max_id,))
        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            raise RuntimeError("删除 legacy 地址列后外键不自洽：%s" % ([tuple(b) for b in bad],))
        conn.commit()
        if refreshed:
            log.info("hosts: 删列重建时把列默认值对齐 HOSTS_DDL：%s", ", ".join(refreshed))
    except Exception:
        conn.rollback()                 # 半迁移状态不落盘：旧表连它的列和数据都还在
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=%s" % ("ON" if was_fk else "OFF"))
    return moved


def _cleanup_orphan_chat_sessions(conn) -> int:
    """删掉 host_id 已经不在 hosts.mid 里的聊天记录。

    chat_sessions.host_id 存的是 mid（TEXT），没有外键约束：删主机时如果不清，这些会话就
    变成选不到的孤儿——试玩 Tab 是按现有主机列会话的，行还在库里占空间、还在被备份，但界面上
    永远看不到。删除主机现在会顺带清（routers/hosts.py: delete_host），这里兜住历史遗留与
    中途崩溃的缺口。必须在 mid 补号之后跑，否则会把刚补出来的 mid 当孤儿。
    """
    cur = conn.execute(
        "DELETE FROM chat_sessions WHERE host_id NOT IN"
        " (SELECT mid FROM hosts WHERE mid IS NOT NULL AND mid <> '')")
    return cur.rowcount or 0


# 旧库迁移：users 新增 role 列。加列后立即回填：role 列出现之前这是单管理员面板，
# 库里已有的账号全部视为 admin——否则升级那一刻所有存量账号（含 root）被默认拒绝锁死。
_USERS_MIGRATIONS = {
    "role": "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'",
}


def init_db() -> None:
    conn = get_conn()
    # file_marks.dir：标记时记录「是目录吗」（1/0，-1 未知）。老库幂等补列
    cols = [r[1] for r in conn.execute("PRAGMA table_info(file_marks)").fetchall()]
    if cols and "dir" not in cols:
        conn.execute("ALTER TABLE file_marks ADD COLUMN dir INTEGER NOT NULL DEFAULT -1")
    with _lock:
        conn.executescript(SCHEMA)
        ucols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        for col, ddl in _USERS_MIGRATIONS.items():
            if col not in ucols:
                conn.execute(ddl)
                if col == "role":
                    conn.execute("UPDATE users SET role = 'admin'")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(hosts)").fetchall()]
        for col, ddl in _HOSTS_MIGRATIONS.items():
            if col not in cols:
                conn.execute(ddl)
        if _migrate_drop_legacy_addr(conn):
            log.info("hosts: 已把 legacy llama_host/llama_port 折进 engine_host/engine_port 并删除")
        # mid 唯一索引（旧数据 mid 为空时不冲突：SQLite 唯一索引允许多个 NULL/空串？
        # 空串会冲突，故先给旧行补唯一 mid，再建索引）
        empty = conn.execute("SELECT id FROM hosts WHERE mid IS NULL OR mid = ''").fetchall()
        for i, r in enumerate(empty):
            conn.execute("UPDATE hosts SET mid = ? WHERE id = ?", ("host-%d" % r["id"], r["id"]))
        idx = [r["name"] for r in conn.execute("PRAGMA index_list(hosts)").fetchall()]
        if "idx_hosts_mid" not in idx:
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_hosts_mid ON hosts(mid)")
        orphans = _cleanup_orphan_chat_sessions(conn)
        if orphans:
            log.info("chat_sessions: 清掉 %d 条主机已不存在的聊天记录（界面上再也选不到）", orphans)
        conn.commit()


def query(sql: str, params: tuple = ()):
    with _lock:
        return get_conn().execute(sql, params).fetchall()


def query_one(sql: str, params: tuple = ()):
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: tuple = ()):
    conn = get_conn()
    with _lock:
        cur = conn.execute(sql, params)
        conn.commit()
    return cur


def log_action(host_id, user: str, action: str, service_name: str = "", detail: str = "", ip: str = "") -> None:
    execute(
        "INSERT INTO session_logs (host_id, user, action, service_name, detail, ip) VALUES (?,?,?,?,?,?)",
        (host_id, user, action, service_name, detail, ip),
    )
    _maybe_prune_session_logs()


# 操作审计保留期：这行表只在被人看的时候有用，「谁在什么时候点了重启」两年后既没人查也不能查，
# 只剩体积。默认 90 天，config.yaml 的 server.session_logs_retention_days 可改，0 = 永久保留。
_last_prune_ts = 0.0
PRUNE_MIN_INTERVAL_S = 6 * 3600      # 审计写入很频繁，清理不必每次都跑


def prune_session_logs(days: Optional[int] = None) -> int:
    """删掉超过保留期的操作审计；返回删除行数（0 = 无需清理或已关闭）。"""
    days = int(settings.session_logs_retention_days if days is None else days)
    if days <= 0:
        return 0
    cur = execute("DELETE FROM session_logs WHERE created_at < datetime('now', ?)",
                  ("-%d days" % days,))
    return cur.rowcount or 0


def _maybe_prune_session_logs() -> None:
    global _last_prune_ts
    now = time.time()
    if now - _last_prune_ts < PRUNE_MIN_INTERVAL_S:
        return
    _last_prune_ts = now
    n = prune_session_logs()
    if n:
        log.info("session_logs: 清理 %d 条超过 %d 天的操作审计", n,
                 settings.session_logs_retention_days)
