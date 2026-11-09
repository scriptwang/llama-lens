"""快照「引擎块」键名回归。

背景：多引擎改造把 snapshot() 里的引擎块从 "llama" 改名为 "engine"
（backend/monitor.py:_build_snapshot）。但 playground / gateway 若干读取点
仍写 snap.get("llama")：不抛异常，只是永远拿到 {}，表现为
「引擎永远离线、模型名永远空、网关 hosts_online 永远 0、亲和路由失效」。
测试当时也用的是旧键，所以全绿而线上坏 —— 这里同时钉住两端。
"""
from backend.gateway import routing as rt
from backend.gateway.admin import _online as admin_online
from backend.gateway.router import _online as router_online
from backend.monitor import engine_of


class _Mon:
    def __init__(self, snap):
        self._snap = snap

    def snapshot(self):
        return self._snap


def test_engine_of_prefers_engine_key():
    snap = {"engine": {"online": True, "model": {"name": "new"}},
            "llama": {"online": False, "model": {"name": "old"}}}
    assert engine_of(snap)["model"]["name"] == "new"


def test_engine_of_falls_back_to_legacy_llama_key():
    # 兼容旧消费方/旧快照：只有 llama 块时仍可用
    assert engine_of({"llama": {"online": True}})["online"] is True


def test_engine_of_is_safe_on_missing_or_bad_values():
    assert engine_of({}) == {}
    assert engine_of({"engine": None}) == {}
    assert engine_of({"engine": "nope"}) == {}
    assert engine_of(None) == {}


def test_routing_helpers_read_engine_key():
    mon = _Mon({"engine": {"online": True, "model": {"name": "Swift.gguf"},
                           "gen_speed_tps": 42.5}})
    assert rt._is_online(mon) is True
    assert rt._model_name(mon) == "Swift.gguf"
    assert rt._speed(mon) == 42.5


def test_gateway_online_helpers_read_engine_key():
    mon = _Mon({"engine": {"online": True}})
    assert admin_online(mon) is True
    assert router_online(mon) is True


def test_gateway_helpers_report_offline_when_engine_block_missing():
    # 没有引擎块（例如采集还没跑过）→ 明确离线，而不是异常
    mon = _Mon({"ts": 1.0, "host": {"id": "x"}})
    assert admin_online(mon) is False
    assert router_online(mon) is False
    assert rt._is_online(mon) is False
    assert rt._model_name(mon) == ""
