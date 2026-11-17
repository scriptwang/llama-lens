"""list_services 缓存（2026-11-17 性能重构）：TTL 内秒回、过期回旧值+后台刷、
首次同步扫、写操作即时失效。全部走 monkeypatch，不碰真 SSH/DB。"""
import time
from types import SimpleNamespace

from backend.ctl.routers import services as svc


class _FakeBg:
    def __init__(self):
        self.tasks = []

    def add_task(self, fn, *args):
        self.tasks.append((fn, args))


def _fake_db(state):
    class D:
        def query_one(self, sql, params=()):
            return state.get("row")

        def execute(self, sql, params=()):
            state.setdefault("execs", []).append((sql, params))
    return D()


def _patch_common(monkeypatch, state, scans):
    monkeypatch.setattr(svc, "db", _fake_db(state))
    monkeypatch.setattr(svc, "get_host_row", lambda hid: {"mid": "m"})

    def _scan(hid):
        scans.append(hid)
        return [{"name": "fresh.service"}]
    monkeypatch.setattr(svc, "_services_scan_store", _scan)


def test_fresh_cache_returns_immediately_no_scan(monkeypatch):
    state = {"row": {"scanned_at": int(time.time()), "payload": '[{"name":"cached.service"}]'}}
    scans = []
    _patch_common(monkeypatch, state, scans)
    bg = _FakeBg()
    out = svc.list_services(1, bg, user="t")
    assert out["data"] == [{"name": "cached.service"}]
    assert scans == [] and bg.tasks == []


def test_stale_cache_serves_old_and_refreshes_in_background(monkeypatch):
    state = {"row": {"scanned_at": int(time.time()) - svc.SERVICES_CACHE_TTL - 10,
                     "payload": '[{"name":"old.service"}]'}}
    scans = []
    real_store = svc._services_scan_store   # 保留真身（_patch_common 会换掉模块属性）
    _patch_common(monkeypatch, state, scans)
    bg = _FakeBg()
    out = svc.list_services(1, bg, user="t")
    # 页面拿到的仍是旧数据（秒开），刷新挂在后台
    assert out["data"] == [{"name": "old.service"}]
    assert scans == []
    assert len(bg.tasks) == 1
    fn, args = bg.tasks[0]
    assert args == (1,)
    # 后台真身（_services_scan_bg）最终走真实扫描并回写缓存
    monkeypatch.setattr(svc.pool, "checkout", lambda conn: "client")
    monkeypatch.setattr(svc.pool, "checkin", lambda c: None)
    monkeypatch.setattr(svc, "host_to_conn_dict", lambda row: {"id": 1})
    monkeypatch.setattr(svc.scanner, "scan_services", lambda client, rules: [{"name": "x.service"}])
    monkeypatch.setattr(svc, "_get_rules", lambda: {})
    real_store(1)
    assert any("INSERT OR REPLACE INTO services_cache" in sql for sql, _ in state["execs"])


def test_cold_cache_scans_synchronously(monkeypatch):
    state = {"row": None}
    scans = []
    _patch_common(monkeypatch, state, scans)
    out = svc.list_services(1, _FakeBg(), user="t")
    assert scans == [1]
    assert out["data"] == [{"name": "fresh.service"}]


def test_corrupt_payload_falls_back_to_sync_scan(monkeypatch):
    state = {"row": {"scanned_at": int(time.time()), "payload": "{broken json"}}
    scans = []
    _patch_common(monkeypatch, state, scans)
    out = svc.list_services(1, _FakeBg(), user="t")
    assert scans == [1]
    assert out["data"] == [{"name": "fresh.service"}]


def test_invalidate_issues_delete(monkeypatch):
    state = {}
    monkeypatch.setattr(svc, "db", _fake_db(state))
    svc.invalidate_services(7)
    sql, params = state["execs"][0]
    assert "DELETE FROM services_cache" in sql and params == (7,)
