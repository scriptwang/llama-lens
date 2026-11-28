"""P4 网关分析快照：聚合口径、ts 水位不重复计数、归档覆盖、API 权限。"""
import os
import tempfile
import time

import pytest
from fastapi.testclient import TestClient

from backend.ctl import config as ctl_config
from backend.ctl import database as ctl_db
from backend.ctl import perm
from backend.ctl.errors import FORBIDDEN
from backend.ctl.security import hash_password
from backend.gateway import analytics as an
from backend.gateway.store import GatewayStore
from backend.main import create_app


@pytest.fixture(autouse=True)
def _ensure_ctl_db():
    ctl_db.init_db()


def _row(i, ts, model="m1", key_id="k1", host="h1", status=200,
         ptok=10, ctok=5, cost=0.01):
    return (f"req{i}", key_id, ts, "/v1/chat/completions", model,
            host, host, 0, status, ptok, ctok, 100.0, 500.0, 0, cost, None,
            "p" * 50, "r" * 50)


def _store(tmp):
    return GatewayStore(os.path.join(tmp, "gateway.db"),
                        archive_dir=os.path.join(tmp, "archive"))


def test_analytics_aggregates_overview(tmp_path):
    st = _store(str(tmp_path))
    st.upsert_key(("k1", "ll-abc", "n", 1, 0, 0, 0, 0, "", None, "2026-01-01", "alice"))
    now = time.time()
    for i in range(3):
        st.write_request(_row(i, ts=now - 60 + i))
    st.write_request(_row(9, ts=now - 30, status=429, ptok=0, ctok=0, cost=0.0))
    ap = os.path.join(str(tmp_path), "analytics.db")
    r = an.refresh(st, ap, force=True)
    assert r["online"] == 4
    ov = an.overview(ap, time.time() - 86400, time.time())
    t = ov["totals"]
    assert t["reqs"] == 4 and t["ok"] == 3 and t["err"] == 1
    assert t["ptok"] == 30 and t["ctok"] == 15
    assert abs(t["cost"] - 0.03) < 1e-9
    assert ov["top"]["users"][0]["g"] == "alice"
    names = {n["name"] for n in ov["sankey"]["nodes"]}
    assert "用户:alice" in names and "模型:m1" in names
    assert ov["heatmap"]


def test_analytics_watermark_no_double_count(tmp_path):
    st = _store(str(tmp_path))
    now = time.time()
    for i in range(4):
        st.write_request(_row(i, ts=now - 100 + i))
    ap = os.path.join(str(tmp_path), "analytics.db")
    an.refresh(st, ap, force=True)
    for i in range(10, 12):
        st.write_request(_row(i, ts=now + i))
    r2 = an.refresh(st, ap, force=True)
    assert r2["online"] == 2
    ov = an.overview(ap, time.time() - 86400, time.time())
    assert ov["totals"]["reqs"] == 6  # 不重复计数
    # 节流：非 force 立刻再刷应跳过
    r3 = an.refresh(st, ap)
    assert r3.get("skipped") == "throttled"
    assert an.overview(ap, time.time() - 86400, time.time())["totals"]["reqs"] == 6


def test_analytics_scans_archives_once(tmp_path):
    st = _store(str(tmp_path))
    now = time.time()
    for i in range(5):
        st.write_request(_row(i, ts=now - 500 + i, key_id="kold"))
    path = os.path.join(str(tmp_path), "archive", "gateway-a.db")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    assert st.rollover(path) is True
    st.add_archive(("gateway-a", path, now - 500, now - 496, 5, 0,
                    os.path.getsize(path), "", time.time()))
    st.write_request(_row(99, ts=now))  # 新在线行
    ap = os.path.join(str(tmp_path), "analytics.db")
    r = an.refresh(st, ap, force=True)
    assert r["archives"] == 5 and r["online"] == 1  # 换库后在线库只剩新行
    ov = an.overview(ap, time.time() - 86400, time.time())
    assert ov["totals"]["reqs"] == 6
    r2 = an.refresh(st, ap, force=True)
    assert r2["archives"] == 0  # 归档完结，不再重扫


def test_analytics_legacy_and_orphan_key_ownership(tmp_path):
    """legacy 空 owner key、已删 key（孤儿 id）兜底归 default_owner；无 key 行不兜底。"""
    st = _store(str(tmp_path))
    st.upsert_key(("kleg", "ll-leg", "legacy", 1, 0, 0, 0, 0, "", None,
                   "2026-01-01", ""))  # 单管理员时代建的：owner 空
    now = time.time()
    st.write_request(_row(1, ts=now - 50, key_id="kleg"))
    st.write_request(_row(2, ts=now - 40, key_id="kdeleted"))  # key 已删：api_keys 无此行
    st.write_request(_row(3, ts=now - 30, key_id=None))        # 无 key：保持未归属
    ap = os.path.join(str(tmp_path), "analytics.db")
    r = an.refresh(st, ap, force=True, default_owner="root")
    assert r["online"] == 3
    ov = an.overview(ap, time.time() - 86400, time.time())
    names = {n["name"] for n in ov["sankey"]["nodes"]}
    assert "用户:root" in names          # legacy + 孤儿都归 root
    assert "用户:(未归属)" in names      # 无 key 行不伪造归属
    users = {u["g"]: u["reqs"] for u in ov["top"]["users"]}
    assert users.get("root") == 2 and users.get("") == 1


# ---- API 权限 ----

_u_seq = [0]


def _uname(p="au"):
    _u_seq[0] += 1
    return "%s%d" % (p, int(time.time() * 1000) % 100000000)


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


def test_analytics_endpoints_admin_only(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", True)
    perm.invalidate()
    app = create_app(tempfile.mkdtemp(prefix="an-test-"))
    admin = _uname("anadmin")
    _mkuser(admin, "pw123456", "admin")
    name = _uname("anuser")
    _mkuser(name, "pw123456", "user")
    with TestClient(app) as client:
        h = _login(client, admin, "pw123456")
        d = client.get("/api/gateway/analytics", headers=h).json()
        assert d["code"] == 0
        assert "sankey" in d["data"] and "totals" in d["data"]
        hu = _login(client, name, "pw123456")
        d2 = client.get("/api/gateway/analytics", headers=hu).json()
        assert d2["code"] == FORBIDDEN
        d3 = client.post("/api/gateway/analytics/refresh", json={}, headers=hu).json()
        assert d3["code"] == FORBIDDEN
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
