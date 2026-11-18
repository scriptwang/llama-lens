"""集群卡顺序入库（二十一批续4）：GET/PUT /api/ui/card-order 往返 + 脏值兜底。"""
import pytest
from fastapi.testclient import TestClient

from backend.ctl import database as db
from backend.ctl import security
from backend.main import create_app


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


def _headers():
    return {"Authorization": "Bearer %s" % security.create_token("admin")}


def _get(client):
    r = client.get("/api/ui/card-order", headers=_headers())
    assert r.status_code == 200
    return r.json()["data"]["order"]


def test_card_order_roundtrip(client):
    original = _get(client)
    try:
        r = client.put("/api/ui/card-order", json={"order": ["tvai", "2080ai", "ai"]},
                       headers=_headers())
        assert r.status_code == 200
        assert r.json()["data"]["order"] == ["tvai", "2080ai", "ai"]
        assert _get(client) == ["tvai", "2080ai", "ai"]   # 真落库读回
        r = client.put("/api/ui/card-order", json={"order": ["2080ai"]}, headers=_headers())
        assert _get(client) == ["2080ai"]                 # UPSERT 覆盖不追加
    finally:
        client.put("/api/ui/card-order", json={"order": original}, headers=_headers())


def test_card_order_empty_roundtrip(client):
    original = _get(client)
    try:
        r = client.put("/api/ui/card-order", json={"order": []}, headers=_headers())
        assert r.status_code == 200
        assert _get(client) == []
    finally:
        client.put("/api/ui/card-order", json={"order": original}, headers=_headers())


def test_card_order_bad_json_falls_back_empty(client):
    row = db.query_one("SELECT value FROM settings WHERE key='card_order'")
    saved = row["value"] if row else None
    db.execute("INSERT INTO settings(key, value) VALUES('card_order', '{broken') "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    try:
        assert _get(client) == []                        # 脏 JSON 不炸 500
    finally:
        if saved is not None:                            # 原值原样回写，不毁用户真实序
            db.execute("INSERT INTO settings(key, value) VALUES('card_order', ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (saved,))
        else:
            db.execute("DELETE FROM settings WHERE key='card_order'")
