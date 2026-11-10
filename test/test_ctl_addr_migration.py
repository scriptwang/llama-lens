"""legacy 地址列（llama_host / llama_port）的删列迁移契约。

为什么单独测：这台库里 43 列有 3 列（notify_*）只存在于 _HOSTS_MIGRATIONS，建新表时照
HOSTS_DDL 抄会把它们连同数据一起删掉；折叠规则写错则等于把用户填过的引擎端口悄悄改掉。
这两件事没有别的测试覆盖，而它们都发生在服务启动路径上（init_db），出事就是起不来。
"""
import json
import sqlite3

import pytest

from backend.ctl import database as db

# 一台用了几年的库长这样：legacy 两列在列中间（当年是 ALTER 加的），默认值还是 llama.cpp 时代的，
# notify_* 是迁移加出来的，created_at 的默认值里带括号和逗号（考验 DDL 解析的括号深度）。
OLD_SCHEMA = """
CREATE TABLE hosts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  alias         TEXT    NOT NULL DEFAULT '',
  host          TEXT    NOT NULL,
  port          INTEGER NOT NULL DEFAULT 22,
  username      TEXT    NOT NULL,
  encrypted_pwd TEXT,
  created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
  mid           TEXT    NOT NULL DEFAULT '',
  monitor_enabled INTEGER NOT NULL DEFAULT 1,
  llama_host    TEXT    NOT NULL DEFAULT '',
  llama_port    INTEGER NOT NULL DEFAULT 8080,
  process_name  TEXT    NOT NULL DEFAULT 'llama-server',
  systemd_unit  TEXT    NOT NULL DEFAULT 'llama-server.service',
  log_unit      TEXT    NOT NULL DEFAULT 'llama-server',
  disk_mounts   TEXT    NOT NULL DEFAULT '[''/'']',
  engine_type   TEXT    NOT NULL DEFAULT 'llama_cpp',
  engine_host   TEXT    NOT NULL DEFAULT '',
  engine_port   INTEGER NOT NULL DEFAULT 0,
  notify_enabled INTEGER NOT NULL DEFAULT 0,
  notify_url    TEXT    NOT NULL DEFAULT '',
  UNIQUE (host, port, username)
);
CREATE UNIQUE INDEX idx_hosts_mid ON hosts(mid);
CREATE TABLE session_logs (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  host_id    INTEGER REFERENCES hosts(id) ON DELETE SET NULL,
  action     TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# (id, mid, host, llama_host, llama_port, engine_host, engine_port)
ROWS = [
    (4, "ai", "10.0.0.28", "10.0.0.28", 8080, "", 30000),      # 副本列 + 已填端口：都不动
    (5, "tvai", "tvai.lan", "tvai.lan", 8080, "", 0),          # 副本 + 默认端口：不折
    (6, "odd", "2080ai.lan", "other.lan", 18080, "", 0),       # 真信息：折进 engine_*
    (7, "keep", "keep.lan", "wrong.lan", 19999, "set.lan", 9000),   # engine_* 已填：不被覆盖
]


def _seed(conn, rows=ROWS):
    for (_id, mid, host, llama_host, llama_port, ehost, eport) in rows:
        conn.execute(
            "INSERT INTO hosts (id, mid, host, port, username, alias, llama_host, llama_port,"
            " engine_type, engine_host, engine_port, notify_url)"
            " VALUES (?, ?, ?, 22, 'root', ?, ?, ?, 'auto', ?, ?, ?)",
            (_id, mid, host, mid.upper(), llama_host, llama_port, ehost, eport, "https://x/hook"))
        conn.execute("INSERT INTO session_logs (host_id, action) VALUES (?, '重启服务')", (_id,))
    conn.commit()


@pytest.fixture()
def old_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(OLD_SCHEMA)
    _seed(conn)
    conn.execute("PRAGMA foreign_keys=ON")     # 与 get_conn 一致：迁移必须在这种连接上安全
    yield conn
    conn.close()


def _hosts(conn):
    return {r["mid"]: r for r in conn.execute("SELECT * FROM hosts ORDER BY id").fetchall()}


def test_folds_then_drops_legacy_columns(old_conn):
    assert db._migrate_drop_legacy_addr(old_conn) == len(ROWS)
    cols = [r["name"] for r in old_conn.execute("PRAGMA table_info(hosts)").fetchall()]
    assert "llama_host" not in cols and "llama_port" not in cols

    h = _hosts(old_conn)
    assert (h["ai"]["engine_host"], h["ai"]["engine_port"]) == ("", 30000)
    assert (h["tvai"]["engine_host"], h["tvai"]["engine_port"]) == ("", 0)
    assert (h["odd"]["engine_host"], h["odd"]["engine_port"]) == ("other.lan", 18080)
    assert (h["keep"]["engine_host"], h["keep"]["engine_port"]) == ("set.lan", 9000)
    # llama_port=8080 不折：那是 llama.cpp 的规格默认端口，钉进 engine_port 会把
    # 「0 = 用该引擎自己的默认端口」这个动态语义写成死值
    assert h["ai"]["engine_port"] == 30000 and h["tvai"]["engine_port"] == 0


def test_migration_keeps_data_and_other_columns(old_conn):
    before = _hosts(old_conn)
    db._migrate_drop_legacy_addr(old_conn)
    after = _hosts(old_conn)
    assert sorted(after) == sorted(before)
    for mid, row in after.items():
        for col in ("alias", "host", "port", "username", "mid", "monitor_enabled",
                    "notify_enabled", "notify_url", "engine_type", "created_at"):
            assert row[col] == before[mid][col], (mid, col)
    # notify_* 只存在于 _HOSTS_MIGRATIONS，不在 HOSTS_DDL：建新表时必须原样留下
    assert all(r["notify_url"] == "https://x/hook" for r in after.values())


def test_column_defaults_reconciled_to_code(old_conn):
    """旧库的列 DEFAULT 是改不掉的（ALTER TABLE 无能为力），删列重建是唯一的对齐机会。

    现场事实：本机库里 process_name 还默认 'llama-server'、engine_type 还默认 'llama_cpp'、
    disk_mounts 默认是 '['/']'（单引号，不是合法 JSON）——HOSTS_DDL 早就改了，在用库一直没跟上。
    """
    db._migrate_drop_legacy_addr(old_conn)
    old_conn.execute("INSERT INTO hosts (mid, host, port, username) VALUES ('new', 'new.lan', 22, 'root')")
    row = old_conn.execute("SELECT * FROM hosts WHERE mid = 'new'").fetchone()
    assert row["process_name"] == "" and row["systemd_unit"] == "" and row["log_unit"] == ""
    assert row["engine_type"] == "auto"
    assert json.loads(row["disk_mounts"]) == ["/"]


def test_ids_indexes_and_autoincrement_survive(old_conn):
    db._migrate_drop_legacy_addr(old_conn)
    assert [r["id"] for r in old_conn.execute("SELECT id FROM hosts ORDER BY id")] == [4, 5, 6, 7]
    # 表级 UNIQUE(host, port, username) 与 idx_hosts_mid 都得还在
    with pytest.raises(sqlite3.IntegrityError):
        old_conn.execute("INSERT INTO hosts (host, port, username) VALUES ('tvai.lan', 22, 'root')")
    with pytest.raises(sqlite3.IntegrityError):
        old_conn.execute("INSERT INTO hosts (mid, host, port, username)"
                         " VALUES ('ai', 'another.lan', 22, 'root')")
    # AUTOINCREMENT 计数器：新表叫过 hosts_new，seq 必须挂回 hosts 并续上，否则新行会复用旧 id
    old_conn.execute("INSERT INTO hosts (host, port, username) VALUES ('next.lan', 22, 'root')")
    assert old_conn.execute("SELECT MAX(id) FROM hosts").fetchone()[0] == 8


def test_child_foreign_key_still_works_after_rename(old_conn):
    """改名重建后 session_logs 的外键必须还指着 hosts——删主机时日志行 id 置 NULL，而不是悬空。"""
    db._migrate_drop_legacy_addr(old_conn)
    old_conn.execute("PRAGMA foreign_keys=ON")
    assert not old_conn.execute("PRAGMA foreign_key_check").fetchall()
    old_conn.execute("DELETE FROM hosts WHERE mid = 'ai'")
    got = old_conn.execute("SELECT host_id FROM session_logs WHERE action = '重启服务'"
                           " AND host_id IS NULL").fetchone()
    assert got is not None, "ON DELETE SET NULL 没生效：外键子句在重建时丢了"


def test_migration_is_noop_on_second_run(old_conn):
    db._migrate_drop_legacy_addr(old_conn)
    assert db._migrate_drop_legacy_addr(old_conn) == 0
    assert db._migrate_drop_legacy_addr(old_conn) == 0
    assert not old_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name LIKE '%hosts_new%'").fetchone()


def test_migrations_do_not_add_legacy_columns_back():
    """_HOSTS_MIGRATIONS 里再出现这两列，就等于把「两套端口」的病根重新种回去。"""
    assert not (set(db._HOSTS_MIGRATIONS) & set(db.LEGACY_ADDR_COLUMNS))
    ddl_names = {it.split(None, 1)[0].lower() for it in db._ddl_items(db.HOSTS_DDL)}
    assert not (ddl_names & set(db.LEGACY_ADDR_COLUMNS))


def test_handles_partially_added_legacy_columns():
    """这两列历史上是分开 ALTER 上来的：只有其中一列时也要能删干净，且不能引用不存在的列。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(OLD_SCHEMA.replace("  llama_port    INTEGER NOT NULL DEFAULT 8080,\n", ""))
    conn.execute("INSERT INTO hosts (id, mid, host, port, username, llama_host)"
                 " VALUES (9, 'half', 'h9.lan', 22, 'root', 'elsewhere.lan')")
    assert db._migrate_drop_legacy_addr(conn) == 1
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(hosts)").fetchall()]
    assert "llama_host" not in cols
    row = conn.execute("SELECT engine_host, engine_port FROM hosts WHERE mid = 'half'").fetchone()
    assert (row["engine_host"], row["engine_port"]) == ("elsewhere.lan", 0)
    conn.close()


def test_ddl_parser_ignores_commas_inside_parens():
    """DEFAULT (datetime('now','localtime')) 里的逗号不是列分隔符——解析错就会少列。"""
    items = db._ddl_items(
        "CREATE TABLE hosts (id INTEGER PRIMARY KEY, created_at TEXT DEFAULT (datetime('now','localtime')),"
        " llama_host TEXT, llama_port INTEGER, UNIQUE (a, b))")
    assert [it.split()[0].lower() for it in items] == ["id", "created_at", "llama_host",
                                                        "llama_port", "unique"]


def test_init_db_end_to_end(tmp_path, monkeypatch):
    """走真实启动路径：init_db 必须自己完成删列，并把连接的 foreign_keys 恢复成 ON。"""
    path = tmp_path / "llama_ctl.db"
    seed = sqlite3.connect(path)
    seed.executescript(OLD_SCHEMA)
    _seed(seed)
    seed.close()

    original = db._conn
    monkeypatch.setattr(db.settings, "db_path", str(path))
    monkeypatch.setattr(db, "_conn", None)
    try:
        db.init_db()
        db.init_db()                       # 幂等：第二次不能再动 schema
        conn = db.get_conn()
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(hosts)").fetchall()]
        assert not set(cols) & set(db.LEGACY_ADDR_COLUMNS)
        assert conn.execute("SELECT COUNT(*) FROM hosts").fetchone()[0] == len(ROWS)
        assert conn.execute("SELECT COUNT(*) FROM session_logs").fetchone()[0] == len(ROWS)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "迁移把 foreign_keys 改回 ON"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        mine = db._conn
        db._conn = original
        if mine is not None and mine is not original:
            mine.close()
