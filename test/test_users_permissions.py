"""P2 用户与权限体系：role 迁移、默认拒绝、host 授权过滤、key 归属与模型天花板。

约定：错误走信封（HTTP 200 + code），FORBIDDEN=3003。auth 关闭的既有用例不受影响。
"""
import sqlite3
import tempfile
import time

from fastapi.testclient import TestClient

from backend.ctl import config as ctl_config
from backend.ctl import database as ctl_db
from backend.ctl import perm
from backend.ctl.errors import FORBIDDEN
from backend.ctl.security import hash_password
from backend.gateway import keys as keys_mod
from backend.main import create_app

import pytest


@pytest.fixture(autouse=True)
def _ensure_ctl_db():
    ctl_db.init_db()   # 幂等；单文件跑时 lifespan 不一定先跑过


_u_seq = [0]


def _uname(prefix="u"):
    _u_seq[0] += 1
    return "%s%d" % (prefix, int(time.time() * 1000) % 100000000, )


def _mkuser(username, password, role):
    ctl_db.execute("DELETE FROM user_grants WHERE user_id = (SELECT id FROM users WHERE username = ?)",
                   (username,))
    ctl_db.execute("DELETE FROM users WHERE username = ?", (username,))
    ctl_db.execute("INSERT INTO users (username, password_hash, role) VALUES (?,?,?)",
                   (username, hash_password(password), role))
    perm.invalidate()


def _login(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200 and r.json()["code"] == 0, r.json()
    return {"Authorization": "Bearer " + r.json()["data"]["token"]}


def _app_auth(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", True)
    perm.invalidate()
    return create_app(tempfile.mkdtemp(prefix="perm-test-"))


def test_me_returns_role_and_grants(monkeypatch):
    app = _app_auth(monkeypatch)
    name = _uname("meadmin")
    _mkuser(name, "pw123456", "admin")
    with TestClient(app) as client:
        h = _login(client, name, "pw123456")
        d = client.get("/api/auth/me", headers=h).json()["data"]
        assert d["role"] == "admin"
        assert d["username"] == name


def test_role_migration_backfills_admin(monkeypatch, tmp_path):
    """旧库（users 无 role 列）init_db 后：补列且存量账号全部升 admin，不能升级即锁死。"""
    old = str(tmp_path / "old_ctl.db")
    conn = sqlite3.connect(old)
    conn.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now')));"
        "INSERT INTO users (username, password_hash) VALUES ('legacy', 'x');")
    conn.commit()
    conn.close()
    saved_conn, saved_path = ctl_db._conn, ctl_config.settings.db_path
    try:
        ctl_db._conn = None
        monkeypatch.setattr(ctl_config.settings, "db_path", old)
        ctl_db.init_db()
        row = ctl_db.query_one("SELECT role FROM users WHERE username = 'legacy'")
        assert row is not None and row["role"] == "admin"
    finally:
        if ctl_db._conn is not None:
            ctl_db._conn.close()
        ctl_db._conn = saved_conn
        monkeypatch.setattr(ctl_config.settings, "db_path", saved_path)
        perm.invalidate()


_host_seq = [0]


def _mk_host(tag):
    _host_seq[0] += 1
    ip = "10.77.%d.%d" % (_host_seq[0] % 250 + 1, int(time.time()) % 250)
    ctl_db.execute(
        "INSERT INTO hosts (mid, alias, host, username, encrypted_pwd)"
        " VALUES (?,?,?,?, 'x')", ("mid-%s" % tag, "alias-%s" % tag, ip, "root"))
    row = ctl_db.query_one("SELECT id FROM hosts WHERE mid = ?", ("mid-%s" % tag,))
    return row["id"], "mid-%s" % tag, ip


def test_user_host_grant_filters_list_and_blocks_mutation(monkeypatch):
    app = _app_auth(monkeypatch)
    name = _uname("viewer")
    _mkuser(name, "pw123456", "user")
    db_id, mid, ip = _mk_host("grant")
    with TestClient(app) as client:
        h = _login(client, name, "pw123456")
        # 默拒：无 page 点 → 监控接口整组 403（新矩阵：页面点是第一道闸）
        assert client.get("/api/hosts", headers=h).json()["code"] == FORBIDDEN
        # admin 看得到
        aname = _uname("adm")
        _mkuser(aname, "pw123456", "admin")
        ha = _login(client, aname, "pw123456")
        rows = client.get("/api/hosts", headers=ha).json()
        assert any(r["db_id"] == db_id for r in rows)
        # 授权按 IP 通配 + host 页面点 → 可见（新矩阵：页面点+通配两层叠加）
        gid = ctl_db.query_one("SELECT id FROM users WHERE username = ?", (name,))["id"]
        ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                       (gid, "host", "10.77.*"))
        ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                       (gid, "page", "host"))
        perm.invalidate()
        rows = client.get("/api/hosts", headers=h).json()
        assert any(r["db_id"] == db_id for r in rows)
        # 写操作一律 admin-only
        r = client.post("/api/hosts/%d/test" % db_id, headers=h).json()
        assert r["code"] == FORBIDDEN
        # 未授权的全局只读也被拒（会话审计）
        assert client.get("/api/logs", headers=h).json()["code"] == FORBIDDEN
        # 管理端点非 admin 拒
        assert client.get("/api/auth/users", headers=h).json()["code"] == FORBIDDEN


def test_ws_host_gate_closes_4403_for_ungranted(monkeypatch):
    """WS 与 REST 同一道 host 门：无授权 4403 断开；有授权进 accept（无 monitor 则 4004）。"""
    from starlette.websockets import WebSocketDisconnect
    app = _app_auth(monkeypatch)
    name = _uname("wsuser")
    _mkuser(name, "pw123456", "user")
    db_id, mid, ip = _mk_host("wsgate")
    with TestClient(app) as client:
        h = _login(client, name, "pw123456")
        tok = h["Authorization"].split()[1]
        try:
            with client.websocket_connect("/ws/hosts/%s?token=%s" % (db_id, tok)):
                raise AssertionError("无授权不应建立连接")
        except WebSocketDisconnect as e:
            assert e.code == 4403
        # 授权后：越过权限门（monitor 不存在时到 4004，不再是 4403）
        ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) "
                       "VALUES ((SELECT id FROM users WHERE username = ?), 'host', ?)",
                       (name, str(db_id)))
        perm.invalidate()
        try:
            with client.websocket_connect("/ws/hosts/%s?token=%s" % (db_id, tok)) as ws:
                try:
                    ws.receive_json()
                except WebSocketDisconnect as e2:
                    assert e2.code == 4004
        except WebSocketDisconnect as e:
            assert e.code != 4403


def test_perm_units(tmp_path):
    name = _uname("unit")
    _mkuser(name, "pw123456", "user")
    gid = ctl_db.query_one("SELECT id FROM users WHERE username = ?", (name,))["id"]
    db_id, mid, ip = _mk_host("unit")
    assert perm.host_visible(name, db_id) is False      # 默拒
    ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                   (gid, "host", "alias-unit"))
    perm.invalidate()
    # alias 授权：按 id、mid、IP 访问都可见（同一行匹配）
    assert perm.host_visible(name, db_id) is True
    assert perm.host_visible(name, mid) is True
    assert perm.host_visible(name, ip) is True
    assert perm.host_visible(name, 999999) is False
    # model ceiling：无授权任何模型都不行；'qwen*' 不含 '*' 级
    assert perm.can_model(name, "qwen3.8") is False
    ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                   (gid, "model", "qwen*"))
    perm.invalidate()
    assert perm.can_model(name, "qwen3.8") is True
    assert perm.can_model(name, "llama") is False
    assert perm.can_model(name, "*") is False           # 不限模型 key 需要 '*' 授权


def test_last_admin_guard(monkeypatch, tmp_path):
    """共享库必有种子 root，'唯一管理员' 分支在隔离库里测纯函数；自删保护走 HTTP。"""
    from backend.ctl.routers import auth as auth_mod
    saved_conn, saved_path = ctl_db._conn, ctl_config.settings.db_path
    try:
        ctl_db._conn = None
        monkeypatch.setattr(ctl_config.settings, "db_path", str(tmp_path / "solo.db"))
        ctl_db.init_db()
        _mkuser("solo", "pw123456", "admin")
        assert auth_mod._last_admin("solo") is True
        assert auth_mod._last_admin("nobody") is False
        _mkuser("two", "pw123456", "admin")
        assert auth_mod._last_admin("solo") is False
    finally:
        if ctl_db._conn is not None:
            ctl_db._conn.close()
        ctl_db._conn = saved_conn
        monkeypatch.setattr(ctl_config.settings, "db_path", saved_path)
        perm.invalidate()
    app = _app_auth(monkeypatch)
    aname = _uname("selfdel")
    _mkuser(aname, "pw123456", "admin")
    with TestClient(app) as client:
        h = _login(client, aname, "pw123456")
        assert client.delete("/api/auth/users/%s" % aname, headers=h).json()["code"] != 0


def test_user_grants_replace_endpoint(monkeypatch):
    app = _app_auth(monkeypatch)
    aname = _uname("boss")
    _mkuser(aname, "pw123456", "admin")
    uname = _uname("grante")
    _mkuser(uname, "pw123456", "user")
    with TestClient(app) as client:
        h = _login(client, aname, "pw123456")
        r = client.put("/api/auth/users/%s/grants" % uname,
                       json={"grants": [{"kind": "page", "pattern": "gateway/keys"},
                                        {"kind": "model", "pattern": "q*"}]}, headers=h)
        assert r.json()["code"] == 0
        hu = _login(client, uname, "pw123456")
        d = client.get("/api/auth/me", headers=hu).json()["data"]
        assert d["grants"]["model"] == ["q*"]
        # 整组替换：page 清空
        client.put("/api/auth/users/%s/grants" % uname,
                   json={"grants": [{"kind": "model", "pattern": "m1"}]}, headers=h)
        d = client.get("/api/auth/me", headers=hu).json()["data"]
        assert d["grants"]["page"] == []
        assert d["grants"]["model"] == ["m1"]
        # 非法 kind 拒
        assert client.put("/api/auth/users/%s/grants" % uname,
                          json={"grants": [{"kind": "evil", "pattern": "x"}]},
                          headers=h).json()["code"] != 0
        # 非法 page 点拒（页面点是枚举，不是通配——写错即拒，不静默收下）
        assert client.put("/api/auth/users/%s/grants" % uname,
                          json={"grants": [{"kind": "page", "pattern": "portal"}]},
                          headers=h).json()["code"] != 0


def test_gateway_key_ownership_and_model_ceiling(monkeypatch):
    import backend.gateway.router as gwr
    class _NoNetClient:
        """占位 AsyncClient：接受任意构造参数，不调用即不触网。

        注意 monkeypatch 打在 httpx 模块级，lifespan 里监控客户端也会构造它，
        故构造签名必须宽容（*args/**kwargs）并带 aclose。
        """
        def __init__(self, *args, **kwargs):
            pass

        async def aclose(self):
            pass

    monkeypatch.setattr(gwr.httpx, "AsyncClient", _NoNetClient)  # 不触网：本用例不打数据面
    app = _app_auth(monkeypatch)
    aname = _uname("gadm")
    _mkuser(aname, "pw123456", "admin")
    uname = _uname("guser")
    _mkuser(uname, "pw123456", "user")
    with TestClient(app) as client:
        store = app.state.gateway["store"]
        ha = _login(client, aname, "pw123456")
        hu = _login(client, uname, "pw123456")
        # 无模型授权 → 不能建 key（含空 allowed_models = 不限模型）
        r = client.post("/api/gateway/keys", json={"name": "nope"}, headers=hu).json()
        assert r["code"] == FORBIDDEN
        # admin 给他 qwen* 模型上限 + gateway/keys 页面点（新矩阵两层都要）
        gid = ctl_db.query_one("SELECT id FROM users WHERE username = ?", (uname,))["id"]
        ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                       (gid, "model", "qwen*"))
        ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                       (gid, "page", "gateway/keys"))
        perm.invalidate()
        r = client.post("/api/gateway/keys", json={"name": "mine", "allowed_models": "qwen3.8"},
                        headers=hu).json()
        assert r["code"] == 0
        kid = r["data"]["key"]["id"]
        assert store.get_key(kid)["owner_user_id"] == uname
        # 越权模型拒
        assert client.post("/api/gateway/keys", json={"name": "x", "allowed_models": "llama"},
                           headers=hu).json()["code"] == FORBIDDEN
        # admin 经 endpoint 建的 key 归 admin 本人（观测/月额度归属链）
        ar = client.post("/api/gateway/keys", json={"name": "admkey"},
                         headers=ha).json()
        assert ar["code"] == 0
        assert store.get_key(ar["data"]["key"]["id"])["owner_user_id"] == aname
        # admin 的 legacy key（owner 空）对用户不可见；自己的可见
        akey = keys_mod.create_key(store, "adminkey", owner="")
        ids_u = [k["id"] for k in client.get("/api/gateway/keys", headers=hu).json()["data"]["keys"]]
        ids_a = [k["id"] for k in client.get("/api/gateway/keys", headers=ha).json()["data"]["keys"]]
        assert kid in ids_u and akey["id"] not in ids_u
        assert akey["id"] in ids_a and kid in ids_a
        # 用户改/删别人的 key 拒；自己的放行
        assert client.patch("/api/gateway/keys/%s" % akey["id"],
                            json={"name": "hax"}, headers=hu).json()["code"] == FORBIDDEN
        assert client.patch("/api/gateway/keys/%s" % kid,
                            json={"name": "renamed"}, headers=hu).json()["code"] == 0
        # 审计可见性（语义修正回归）：observe=全量报文点——授点后看全量，
        # 不再被 owner 过滤架空（曾 BUG：观测用户审计/拓扑恒 0 条）。
        ctl_db.execute("INSERT INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                       (gid, "page", "gateway/observe"))
        perm.invalidate()
        rid_a, rid_u = "reqadm", "requsr"
        store.write_request((rid_a, akey["id"], time.time(), "/v1/chat/completions", "m",
                             "ai", "ai", 0, 200, 1, 1, 1, 1, 0, 0, None, "a", "b"))
        store.write_request((rid_u, kid, time.time(), "/v1/chat/completions", "m",
                             "ai", "ai", 0, 200, 1, 1, 1, 1, 0, 0, None, "u", "v"))
        ids = [x["id"] for x in client.get("/api/gateway/requests", headers=hu).json()["data"]["requests"]]
        assert rid_u in ids and rid_a in ids
        ids = [x["id"] for x in client.get("/api/gateway/requests", headers=ha).json()["data"]["requests"]]
        assert rid_u in ids and rid_a in ids
        # 详情：observe 授点后全量可看（与列表语义一致）
        assert client.get("/api/gateway/requests/%s" % rid_a, headers=hu).json()["code"] == 0
        assert client.get("/api/gateway/requests/%s" % rid_u, headers=hu).json()["code"] == 0
        assert client.get("/api/gateway/archives", headers=hu).json()["code"] == FORBIDDEN
        assert client.put("/api/gateway/params", json={"threshold_mb": 64},
                          headers=hu).json()["code"] == FORBIDDEN
        r = client.get("/api/gateway/archives", headers=ha).json()
        assert r["code"] == 0 and "archives" in r["data"] and "total" in r["data"]
        rp = client.get("/api/gateway/archives?page=1&limit=2&start=0&end=9e18",
                        headers=ha).json()
        assert rp["code"] == 0 and len(rp["data"]["archives"]) <= 2
        assert rp["data"]["total"] == r["data"]["total"]
        # stats：observe 授点后聚合为全量（语义修正，同审计）
        st = client.get("/api/gateway/stats?group_by=key", headers=hu).json()["data"]["stats"]
        groups = {r["group"] for r in st}
        assert kid in groups and akey["id"] in groups
        # trace：observe 全量语义——别人请求的链路也可看
        tj = client.get("/api/gateway/requests/%s/trace" % rid_a, headers=hu).json()
        assert tj["code"] == 0 and tj["data"]["request"] is not None and "spans" in tj["data"]
        tj = client.get("/api/gateway/requests/%s/trace" % rid_u, headers=hu).json()
        assert tj["code"] == 0 and tj["data"]["request"] is not None and "spans" in tj["data"]
        tj = client.get("/api/gateway/requests/%s/trace" % rid_a, headers=ha).json()
        assert tj["code"] == 0 and tj["data"]["request"] is not None


def test_page_grants_matrix(monkeypatch):
    """二级页面点即接口组：授哪个点才能调哪组 API；父点盖子点；只授子点不开兄弟。"""
    app = _app_auth(monkeypatch)
    aname = _uname("padm")
    _mkuser(aname, "pw123456", "admin")
    uname = _uname("pmix")
    with TestClient(app) as client:
        ha = _login(client, aname, "pw123456")
        # 默认模板：经 endpoint 建的用户自带网关消费者四件套
        assert client.post("/api/auth/users", json={
            "username": uname, "password": "pw123456", "role": "user"},
            headers=ha).json()["code"] == 0
        hu = _login(client, uname, "pw123456")
        assert client.get("/api/gateway/status", headers=hu).json()["code"] == 0  # overview 已授
        assert client.get("/api/gateway/stats", headers=hu).json()["code"] == FORBIDDEN  # observe 未授
        assert client.get("/api/gateway/analytics", headers=hu).json()["code"] == FORBIDDEN
        assert client.get("/api/hosts", headers=hu).json()["code"] == FORBIDDEN   # 监控页未授
        # 只授子点 gateway/observe → stats 通，keys/归档仍拒
        client.put("/api/auth/users/%s/grants" % uname, json={"grants": [
            {"kind": "page", "pattern": "gateway/observe"}]}, headers=ha)
        assert client.get("/api/gateway/stats", headers=hu).json()["code"] == 0
        # 观测页拓扑卡（回归：guard 曾把 topology 落 overview，只授 observe 即坏卡）
        assert client.get("/api/gateway/topology", headers=hu).json()["code"] == 0
        # observe=全量报文层：授点后数据不得再被 owner 过滤架空
        # （曾 BUG：审计/拓扑/stats 无条件按 own-keys 过滤 → 观测用户恒 0 条）
        from backend.gateway import admin as gwadmin

        class _FakeStore:
            def list_keys(self):
                return [{"id": "k1", "owner_user_id": "someone-else"}]
        assert gwadmin._own_key_ids(_FakeStore(), uname, "gateway/observe") is None
        assert client.get("/api/gateway/archives", headers=hu).json()["code"] == FORBIDDEN
        assert client.get("/api/gateway/params", headers=hu).json()["code"] == FORBIDDEN
        # 只授 gateway/archive → 归档页自身端点全通（params 曾双墙：guard
        # overview + handler archive，任何单点授法都 403）
        client.put("/api/auth/users/%s/grants" % uname, json={"grants": [
            {"kind": "page", "pattern": "gateway/archive"}]}, headers=ha)
        assert client.get("/api/gateway/params", headers=hu).json()["code"] == 0
        assert client.get("/api/gateway/archives", headers=hu).json()["code"] == 0
        assert client.get("/api/gateway/topology", headers=hu).json()["code"] == FORBIDDEN
        # 个人偏好（卡片排序）：登录即可读写，与页面点无关
        assert client.put("/api/ui/card-order", json={}, headers=hu).status_code in (200, 422)
        # 父点 gateway = 全部子点
        client.put("/api/auth/users/%s/grants" % uname, json={"grants": [
            {"kind": "page", "pattern": "gateway"},
            {"kind": "page", "pattern": "host"},
            {"kind": "host", "pattern": "*"}]}, headers=ha)
        assert client.get("/api/gateway/stats", headers=hu).json()["code"] == 0
        assert client.get("/api/gateway/analytics", headers=hu).json()["code"] == 0
        assert client.get("/api/gateway/archives", headers=hu).json()["code"] == 0
        assert isinstance(client.get("/api/hosts", headers=hu).json(), list)  # 监控页通
        # 监控写操作仍不可下放（页面点开了也不给写）



def test_page_match_units():
    assert perm._page_match(["gateway"], "gateway/keys") is True      # 父盖子
    assert perm._page_match(["gateway/keys"], "gateway") is True      # 子点使主 tab 可见
    assert perm._page_match(["gateway/keys"], "gateway/observe") is False  # 兄弟不通
    assert perm._page_match(["gateway/keys"], "gateway/keys") is True
    assert perm._page_match([], "host") is False


def test_create_user_with_grants(monkeypatch):
    """建号即带权限：显式 grants 生效；非法 page 拒且不留半成品账号；[] = 无权限。"""
    app = _app_auth(monkeypatch)
    aname = _uname("cadm")
    _mkuser(aname, "pw123456", "admin")
    with TestClient(app) as client:
        h = _login(client, aname, "pw123456")
        u1 = _uname("ckeysonly")
        r = client.post("/api/auth/users", json={
            "username": u1, "password": "pw123456", "role": "user",
            "grants": [{"kind": "page", "pattern": "gateway/keys"},
                       {"kind": "model", "pattern": "q*"}]}, headers=h)
        assert r.json()["code"] == 0
        hu = _login(client, u1, "pw123456")
        assert client.get("/api/gateway/keys", headers=hu).json()["code"] == 0
        assert client.get("/api/gateway/stats", headers=hu).json()["code"] == FORBIDDEN
        # 非法 page：400 且用户未落库（先验后写）
        bad = _uname("cbad")
        assert client.post("/api/auth/users", json={
            "username": bad, "password": "pw123456", "role": "user",
            "grants": [{"kind": "page", "pattern": "nonsense"}]}, headers=h).json()["code"] != 0
        assert client.post("/api/auth/users", json={
            "username": bad, "password": "pw123456", "role": "user"},
            headers=h).json()["code"] == 0   # 重名会被拒——能建说明第一次没落库
        # 显式空 = 无权限
        u2 = _uname("cbare")
        client.post("/api/auth/users", json={
            "username": u2, "password": "pw123456", "role": "user", "grants": []}, headers=h)
        h2 = _login(client, u2, "pw123456")
        assert client.get("/api/gateway/status", headers=h2).json()["code"] == FORBIDDEN


def test_key_name_required(monkeypatch):
    """B2：无名 key 曾直落库（列表不可辨认）——前后端同一收口：名称必填非空。"""
    app = _app_auth(monkeypatch)
    name = _uname("kname")
    _mkuser(name, "pw123456", "admin")
    with TestClient(app) as client:
        h = _login(client, name, "pw123456")
        assert client.post("/api/gateway/keys", json={"name": "   "}, headers=h).json()["code"] != 0
        r = client.post("/api/gateway/keys", json={"name": "qa_nametest"}, headers=h)
        assert r.json()["code"] == 0
        kid = r.json()["data"]["key"]["id"]
        assert client.patch(f"/api/gateway/keys/{kid}", json={"name": "  "}, headers=h).json()["code"] != 0
        assert client.delete(f"/api/gateway/keys/{kid}", headers=h).json()["code"] == 0


def test_login_rate_limit_counts_failures(monkeypatch):
    """B4：限流只计失败、成功登录清零——暴力破解仍被锁，正常使用（多端/重登）不误伤。"""
    from backend.ctl.routers import auth as auth_mod
    auth_mod._login_attempts.clear()
    app = _app_auth(monkeypatch)
    name = _uname("rl")
    _mkuser(name, "pw123456", "admin")
    try:
        with TestClient(app) as client:
            for _ in range(4):
                client.post("/api/auth/login", json={"username": name, "password": "wrong"})
            _login(client, name, "pw123456")          # 4 次失败后正确密码仍可登录
            for _ in range(4):                        # 成功后计数已清零：再 4 败不触锁
                r = client.post("/api/auth/login", json={"username": name, "password": "wrong"})
                assert "尝试次数过多" not in r.json()["msg"]
            for _ in range(5):                        # 连续 5 败 → 锁（即便密码正确）
                client.post("/api/auth/login", json={"username": name, "password": "wrong"})
            r = client.post("/api/auth/login", json={"username": name, "password": "pw123456"})
            assert "尝试次数过多" in r.json()["msg"]
    finally:
        auth_mod._login_attempts.clear()
