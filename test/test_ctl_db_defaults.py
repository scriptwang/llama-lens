"""控制库 hosts 列默认值的契约：进程身份留空、引擎类型 auto。

为什么单独测这个：SQLite 的列 DEFAULT 在 INSERT 省略列时才生效，所以它不是注释性
的东西，而是每次新建主机都会重新制造垃圾的机制——历史上 process_name 默认
'llama-server'、systemd_unit 默认 'llama-server.service'、engine_type 默认
'llama_cpp'，于是 sglang / strata / basalt 主机一入库就带上别人的进程名和日志单元，
界面、体检、错误日志全部按不存在的单元去查（2026-11-10 清库即为此）。
"""
import sqlite3

import pytest

from backend.ctl import database as db

# 老库形状：这几列还不存在（迁移前的样子）
OLD_SCHEMA = """
CREATE TABLE hosts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  mid           TEXT    NOT NULL DEFAULT '' UNIQUE,
  alias         TEXT    NOT NULL DEFAULT '',
  host          TEXT    NOT NULL,
  port          INTEGER NOT NULL DEFAULT 22,
  username      TEXT    NOT NULL,
  encrypted_pwd TEXT
);
"""


def _insert_minimal(conn):
    """省略身份列——这正是默认值唯一会生效的场合。"""
    conn.execute("INSERT INTO hosts (host, username) VALUES ('10.0.0.9', 'root')")
    return conn.execute(
        "SELECT process_name, process_cmdline, systemd_unit, log_unit, engine_type "
        "FROM hosts ORDER BY id DESC LIMIT 1"
    ).fetchone()


def _assert_contract(row):
    assert row["process_name"] == "", "进程名默认值不能写死：空 = 按引擎端口反查"
    assert row["process_cmdline"] == ""
    assert row["systemd_unit"] == "", "systemd 单元默认写死会让服务启停查错单元"
    assert row["log_unit"] == "", "日志单元默认写死会让 journalctl 查不存在的单元"
    assert row["engine_type"] == "auto", "引擎类型默认必须是 auto（由端口/自证指纹反查）"


@pytest.fixture()
def fresh_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    yield conn
    conn.close()


@pytest.fixture()
def migrated_conn():
    """老库补列：走 init_db 同一份 _HOSTS_MIGRATIONS，不抄一份。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(OLD_SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(hosts)").fetchall()}
    for col, ddl in db._HOSTS_MIGRATIONS.items():
        if col not in cols:
            conn.execute(ddl)
    yield conn
    conn.close()


def test_fresh_schema_identity_empty_engine_auto(fresh_conn):
    _assert_contract(_insert_minimal(fresh_conn))


def test_migrated_schema_identity_empty_engine_auto(migrated_conn):
    _assert_contract(_insert_minimal(migrated_conn))


def test_explicit_values_still_win(fresh_conn):
    """留空是默认，不是强制：手工填的身份照旧原样存，用于端口反查不适用的场合。"""
    fresh_conn.execute(
        "INSERT INTO hosts (host, username, process_name, systemd_unit, log_unit,"
        " engine_type) VALUES ('10.0.0.9', 'root', 'llama-server',"
        " 'llama-server.service', 'llama-server', 'llama_cpp')"
    )
    row = fresh_conn.execute(
        "SELECT process_name, process_cmdline, systemd_unit, log_unit, engine_type "
        "FROM hosts WHERE host = '10.0.0.9'"
    ).fetchone()
    assert row["process_name"] == "llama-server"
    assert row["systemd_unit"] == "llama-server.service"
    assert row["engine_type"] == "llama_cpp"
