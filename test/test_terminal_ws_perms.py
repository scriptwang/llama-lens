"""terminal/du WS 权限回归（r4-G4/G5）。

G4：guard(HTTP 依赖)曾被挂到 WS 路由 → guard(request) TypeError → 握手 500，
    auth 开启后终端/磁盘占用 WS 全员断。修复=WS 拆到无 guard 的 ws_router。
G5：WS handler 必须内联角色/可见性——terminal=admin 独有（权限页文案承诺），
    du=host 可见（不得比 HTTP GET files 宽）。只修 G4 不修 G5 就是越权侧门。
"""
import tempfile
import time

import pytest
from fastapi.testclient import TestClient

from backend.ctl import config as ctl_config
from backend.ctl import database as ctl_db
from backend.ctl import perm
from backend.ctl.security import hash_password
from backend.main import create_app

_seq = [0]


def _uname(prefix):
    _seq[0] += 1
    return "%s%d" % (prefix, int(time.time() * 1000) % 100000000)


def _mkuser(username, password, role):
    ctl_db.execute("DELETE FROM user_grants WHERE user_id = (SELECT id FROM users WHERE username = ?)",
                   (username,))
    ctl_db.execute("DELETE FROM users WHERE username = ?", (username,))
    ctl_db.execute("INSERT INTO users (username, password_hash, role) VALUES (?,?,?)",
                   (username, hash_password(password), role))
    perm.invalidate()


def _login_token(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200 and r.json()["code"] == 0, r.json()
    return r.json()["data"]["token"]


@pytest.fixture()
def app_auth(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", True)
    ctl_db.init_db()
    perm.invalidate()
    return create_app(tempfile.mkdtemp(prefix="twsp-"))


def _recv_error(ws):
    """握手成功的判据=收到应用层信封（不是 500/断连）。返回首帧 dict。"""
    return ws.receive_json()


def test_terminal_ws_rejects_non_admin(app_auth):
    """普通用户（哪怕授了 host 页+主机可见）终端 WS 必被应用层拒绝，且不是 500。"""
    u = _uname("tws_u")
    _mkuser(u, "Passw0rd!", "user")
    uid = ctl_db.query_one("SELECT id FROM users WHERE username=?", (u,))["id"]
    ctl_db.execute("INSERT INTO user_grants (user_id,kind,pattern) VALUES (?,?,?)", (uid, "page", "host"))
    ctl_db.execute("INSERT INTO user_grants (user_id,kind,pattern) VALUES (?,?,?)", (uid, "host", "*"))
    perm.invalidate()
    with TestClient(app_auth) as client:
        tok = _login_token(client, u, "Passw0rd!")
        with client.websocket_connect("/api/hosts/1/terminal/ws?token=%s" % tok) as ws:
            msg = _recv_error(ws)
            assert msg.get("type") == "status" and msg.get("state") == "error"
            assert "管理员" in msg.get("reason", "")


def test_terminal_ws_admin_passes_perm_layer(app_auth):
    """admin 过权限层：报错帧来自「主机不存在」（下一步），而非权限拒绝——
    证明握手不再 TypeError 500（G4），也没被 G5 检查误拦。"""
    u = _uname("tws_a")
    _mkuser(u, "Passw0rd!", "admin")
    with TestClient(app_auth) as client:
        tok = _login_token(client, u, "Passw0rd!")
        with client.websocket_connect("/api/hosts/999999/terminal/ws?token=%s" % tok) as ws:
            msg = _recv_error(ws)
            assert msg.get("type") == "status" and msg.get("state") == "error"
            assert "主机不存在" in msg.get("reason", "")


def test_du_stream_respects_host_visibility(app_auth):
    """du_stream：可见性=HTTP GET files 同款（host 通配未命中 → 拒）。"""
    u = _uname("tws_c")
    _mkuser(u, "Passw0rd!", "user")
    uid = ctl_db.query_one("SELECT id FROM users WHERE username=?", (u,))["id"]
    ctl_db.execute("INSERT INTO user_grants (user_id,kind,pattern) VALUES (?,?,?)", (uid, "page", "host"))
    ctl_db.execute("INSERT INTO user_grants (user_id,kind,pattern) VALUES (?,?,?)", (uid, "host", "10.9.9.9"))
    perm.invalidate()
    with TestClient(app_auth) as client:
        tok = _login_token(client, u, "Passw0rd!")
        with client.websocket_connect(
                "/api/hosts/999999/files/du_stream?path=/tmp&token=%s" % tok) as ws:
            msg = _recv_error(ws)
            assert msg.get("ev") == "err"
            assert "无权" in msg.get("msg", "")


def test_ws_no_token_rejected_when_auth_on(app_auth):
    """auth 开启时无 token 的 WS 仍拒（登录校验没被拆掉）。"""
    with TestClient(app_auth) as client:
        with client.websocket_connect("/api/hosts/1/files/du_stream?path=/tmp") as ws:
            msg = _recv_error(ws)
            assert msg.get("ev") == "err" and "token" in msg.get("msg", "")


def test_ws_open_when_auth_off(monkeypatch):
    """auth 关闭=单用户 dev 语义：无 token 直通到业务层（主机不存在），不再「缺少 token」。"""
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    app = create_app(tempfile.mkdtemp(prefix="twsp-off-"))
    with TestClient(app) as client:
        with client.websocket_connect("/api/hosts/999999/terminal/ws") as ws:
            msg = _recv_error(ws)
            assert msg.get("type") == "status" and "主机不存在" in msg.get("reason", "")
