"""主机删除时的从属数据清理 + 操作审计保留期。

这类东西的共同点：没人清就永远涨，而且涨的是"再也看不见"的行——
- chat_sessions.host_id 存 mid（TEXT），没有外键级联，删主机后会话行还在但界面上选不到；
- power_host_config 按 mid 存 WOL MAC / 功率模型 / 动作授权，同名 mid 复用时会悄悄继承；
- session_logs 是纯追加的审计流水，无保留期就是无上限。
"""
import pytest
from fastapi.testclient import TestClient

from backend.ctl import config as ctl_config
from backend.ctl import database as db
from backend.main import create_app
from backend.power.store import PowerStore


@pytest.fixture()
def ctl_db(tmp_path, monkeypatch):
    """把控制库指到 tmp，跑完把模块级连接换回去（别的测试可能已经连着真实库）。"""
    path = tmp_path / "llama_ctl.db"
    original = db._conn
    monkeypatch.setattr(ctl_config.settings, "db_path", str(path))
    monkeypatch.setattr(ctl_config.settings, "session_logs_retention_days", 90)
    monkeypatch.setattr(db, "_last_prune_ts", 0.0)
    db._conn = None
    try:
        yield path
    finally:
        mine = db._conn
        db._conn = original
        if mine is not None and mine is not original:
            mine.close()


def _rows(conn, sql):
    return [tuple(r) for r in conn.execute(sql).fetchall()]


def test_audit_prune_keeps_recent_drops_old(ctl_db):
    db.init_db()
    conn = db.get_conn()
    conn.execute("INSERT INTO session_logs (user, action, created_at)"
                 " VALUES ('admin', 'start', datetime('now','-400 days'))")
    conn.execute("INSERT INTO session_logs (user, action, created_at)"
                 " VALUES ('admin', 'start', datetime('now','-10 days'))")
    conn.commit()
    assert db.prune_session_logs() == 1
    assert _rows(conn, "SELECT action, created_at FROM session_logs") == [
        ("start", conn.execute("SELECT datetime('now','-10 days')").fetchone()[0])]


def test_audit_prune_can_be_disabled(ctl_db, monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "session_logs_retention_days", 0)
    db.init_db()
    conn = db.get_conn()
    conn.execute("INSERT INTO session_logs (user, action, created_at)"
                 " VALUES ('admin', 'start', datetime('now','-4000 days'))")
    conn.commit()
    assert db.prune_session_logs() == 0
    assert conn.execute("SELECT COUNT(*) FROM session_logs").fetchone()[0] == 1


def test_log_action_triggers_prune_once_per_interval(ctl_db, monkeypatch):
    """清理挂在审计写入上（不额外起定时任务），但必须限流，不能每条审计都扫一遍全表。"""
    db.init_db()
    conn = db.get_conn()

    def stale(tag):
        conn.execute("INSERT INTO session_logs (user, action, detail, created_at)"
                     " VALUES ('admin', 'x', ?, datetime('now','-400 days'))", (tag,))
        conn.commit()

    stale("第一次")
    db.log_action(None, "admin", "config_save")          # _last_prune_ts=0 → 这次会清
    assert conn.execute("SELECT COUNT(*) FROM session_logs WHERE detail='第一次'").fetchone()[0] == 0

    stale("第二次")
    db.log_action(None, "admin", "config_save")          # 间隔未到 → 不清
    assert conn.execute("SELECT COUNT(*) FROM session_logs WHERE detail='第二次'").fetchone()[0] == 1
    assert db.prune_session_logs(400 - 1) == 1           # 手动清仍可


def test_orphan_chat_sessions_swept_at_startup(ctl_db):
    db.init_db()
    conn = db.get_conn()
    conn.execute("INSERT INTO hosts (mid, host, port, username) VALUES ('alive', 'a.lan', 22, 'root')")
    for mid in ("alive", "deleted-long-ago", ""):
        conn.execute("INSERT INTO chat_sessions (id, host_id, title, created_at, updated_at)"
                     " VALUES (?, ?, '会话', 1, 1)", ("s-" + (mid or "empty"), mid))
    conn.commit()
    db.init_db()                      # 第二次启动 = 历史遗留的孤儿被扫掉
    left = _rows(conn, "SELECT host_id FROM chat_sessions ORDER BY host_id")
    assert left == [("alive",)]      # 主机在的（含空 mid 这种异常行）不被误删


def test_init_db_does_not_touch_sessions_of_existing_hosts(ctl_db):
    db.init_db()
    conn = db.get_conn()
    conn.execute("INSERT INTO hosts (mid, host, port, username) VALUES ('tvai', 't.lan', 22, 'root')")
    conn.execute("INSERT INTO chat_sessions (id, host_id, title, created_at, updated_at)"
                 " VALUES ('k', 'tvai', '保留', 1, 1)")
    conn.commit()
    db.init_db()
    assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 1


def test_delete_host_removes_chat_sessions_and_power_config(tmp_path, monkeypatch, ctl_db):
    """删主机 = 主机行 + 它的聊天记录 + 它的功耗配置；审计流水（session_logs）保留。"""
    db.init_db()
    conn = db.get_conn()
    conn.execute("INSERT INTO hosts (mid, host, port, username) VALUES ('zz', 'zz.invalid', 22, 'root')")
    conn.execute("INSERT INTO hosts (mid, host, port, username) VALUES ('keep', 'k.invalid', 22, 'root')")
    for sid, mid in (("z1", "zz"), ("z2", "zz"), ("k1", "keep")):
        conn.execute("INSERT INTO chat_sessions (id, host_id, title, created_at, updated_at)"
                     " VALUES (?, ?, '会话', 1, 1)", (sid, mid))
    conn.commit()
    host_id = conn.execute("SELECT id FROM hosts WHERE mid='zz'").fetchone()[0]

    class FakePowerStore:
        def __init__(self):
            self.deleted = []

        def delete_host_config(self, mid):
            self.deleted.append(mid)
            return True

    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    app = create_app(str(tmp_path))
    with TestClient(app) as client:
        app.state.power_store = FakePowerStore()
        r = client.delete("/api/hosts/%d" % host_id)
        assert r.status_code == 200, r.text
        body = r.json()["data"]
        assert body["chat_sessions_removed"] == 2
        assert body["power_config_removed"] is True
        assert app.state.power_store.deleted == ["zz"]

    assert _rows(conn, "SELECT id FROM chat_sessions ORDER BY id") == [("k1",)]
    assert conn.execute("SELECT COUNT(*) FROM session_logs WHERE action='delete_host'").fetchone()[0] == 1
    assert conn.execute("SELECT host_id FROM session_logs WHERE action='delete_host'").fetchone()[0] is None


def test_power_store_delete_host_config_is_idempotent(tmp_path):
    store = PowerStore(str(tmp_path / "power.db"))
    try:
        store.upsert_host_config("ghost", mac="aa:bb:cc:dd:ee:ff")
        assert store.get_host_config("ghost")["mac"] == "aa:bb:cc:dd:ee:ff"
        assert store.delete_host_config("ghost") is True
        assert store.get_host_config("ghost") is None
        assert store.delete_host_config("ghost") is False
    finally:
        store.close()


def test_new_host_with_same_mid_starts_clean(tmp_path):
    """同名 mid 复用不能继承上一台的 WOL MAC——换了网卡还往旧 MAC 发包是最难查的那种。"""
    path = str(tmp_path / "power.db")
    first = PowerStore(path)
    first.upsert_host_config("ai", mac="88:88:88:88:87:88", broadcast="10.0.0.255")
    first.delete_host_config("ai")
    first.close()
    second = PowerStore(path)
    try:
        assert second.get_host_config("ai") is None
    finally:
        second.close()
