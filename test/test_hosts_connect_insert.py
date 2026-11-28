"""回归：POST /api/hosts/connect 新建主机 INSERT 的列名/占位符/参数必须一致。

历史 bug（c4aa0b9 引入，2026-11-13 引爆）：INSERT 列名 38 个、VALUES 占位符 40 个，
任何「连接并保存」新建主机 100% 500（sqlite3.OperationalError: 40 values for 38 columns）。
593 个测试全绿却没人覆盖这条 INSERT——本文件用假 SSH 走真实 SQL 补上这个洞：
今后给 hosts 表或 HostConnectReq 加字段导致任何一边漂移，这里直接红。
"""
import inspect
import re

import pytest
from fastapi.testclient import TestClient

from backend.ctl import database as db
from backend.ctl import config as ctl_config
from backend.ctl import security
from backend.ctl.routers import hosts as hosts_mod
from backend.main import create_app


class _FakeSSH:
    def close(self):
        pass


@pytest.fixture()
def client(monkeypatch):
    # connect 会先 SSH 试跑 id -u / systemctl --version 再落库；测试里截掉网络半边
    monkeypatch.setattr(hosts_mod.pool, "create_client", lambda row: _FakeSSH())
    monkeypatch.setattr(hosts_mod, "run", lambda cli, cmd, timeout=None: "")
    with TestClient(create_app()) as c:
        yield c


def _headers():
    return {"Authorization": "Bearer %s" % security.create_token(ctl_config.settings.admin_user)}


def _connect(client, **over):
    body = {
        "alias": "pve-lab", "host": "10.99.9.9", "port": 22, "username": "root",
        "auth_type": "password", "password": "not-a-real-secret",
        # 测试进程里不拉起采集线程（monitor_enabled=False 只验证落库路径）
        "monitor_enabled": False,
    }
    body.update(over)
    return client.post("/api/hosts/connect", json=body, headers=_headers())


def test_new_host_insert_succeeds(client):
    r = _connect(client)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    row = db.query_one("SELECT * FROM hosts WHERE id = ?", (data["host_id"],))
    assert row is not None
    assert row["alias"] == "pve-lab"
    assert row["host"] == "10.99.9.9" and row["port"] == 22
    assert row["engine_type"] == "auto"
    assert row["mid"] == data["mid"]


def test_new_host_insert_with_engine_and_notify_fields(client):
    # 当年漂移的就是 engine/notify 段——把两组字段全带上再走一遍
    r = _connect(client, engine_type="sglang", engine_host="10.99.9.9", engine_port=30000,
                 engine_api_key="sk-test", process_cmdline="python -m sglang.launch_server",
                 notify_enabled=True, notify_type="bark", notify_url="https://x/y")
    assert r.status_code == 200, r.text
    row = db.query_one("SELECT * FROM hosts WHERE id = ?", (r.json()["data"]["host_id"],))
    assert row["engine_type"] == "sglang" and row["engine_port"] == 30000
    assert row["notify_enabled"] == 1 and row["notify_type"] == "bark"


def test_insert_placeholders_match_column_list():
    """静态对账：INSERT 的列名数 == ? 数。纯文本检查，不碰 DB。"""
    src = inspect.getsource(hosts_mod.connect)
    m = re.search(r"INSERT INTO hosts \((.*?)\)\s*\n\s*VALUES \((\?+(?:,\?\+*)*)\)", src, re.S)
    assert m, "hosts.connect 里找不到 INSERT INTO hosts"
    cols = [c.strip() for c in m.group(1).replace("\n", " ").split(",")]
    assert m.group(2).count("?") == len(cols), (
        "INSERT 列名 %d 个但占位符 %d 个——加字段时两边都要动" % (len(cols), m.group(2).count("?")))
