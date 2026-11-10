"""engine_type=auto 在 HostMonitor 里的落地：先探测、再建适配器、认不出不装懂。

不碰网络：detect_engine 与 create_engine 都换成替身，只验编排逻辑。
"""
import asyncio
from types import SimpleNamespace

import pytest

from backend import monitor as mon
from backend.config import EngineCfg, GlobalConfig, HostConfig, LlamaCfg, SshCfg
from backend.engine.detect import Detection


class FakeAdapter:
    """EngineAdapter 替身：只带 monitor 真正会用的那几个成员。"""

    def __init__(self, etype):
        self.spec = SimpleNamespace(type=etype, display=etype.title())
        self.stopped = False
        self.started = False
        self.online = False
        self.process_flags = {}

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True

    def speeds(self):
        return 0.0, 0.0, "none"

    def ring_extras(self):
        return {}

    def snapshot_block(self, host_metrics, gen, prompt, source):
        return {"online": self.online, "type": self.spec.type, "display": self.spec.display}


def _cfg(etype="auto"):
    return HostConfig(
        id="dt", name="探测主机",
        llama=LlamaCfg(host="e2e.lan", port=8080),
        ssh=SshCfg(host="e2e.lan"),
        engine=EngineCfg(type=etype, host="e2e.lan", port=8080),
    )


@pytest.fixture(autouse=True)
def _loop():
    """Py3.9 的 asyncio.Lock() 在构造时要当前 loop；每个用例给一个干净 loop。

    不能用 asyncio.run：它结束时会 set_event_loop(None)，后面的用例就构造不出 HostMonitor。
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    loop.close()
    asyncio.set_event_loop(None)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def fake_factory(monkeypatch):
    """把适配器工厂换成替身，并记下每次构造用了哪个类型。"""
    built = []

    def factory(cfg, events, ssh, ring):
        built.append(cfg.engine.type)
        return FakeAdapter(cfg.engine.type)

    monkeypatch.setattr(mon, "create_engine", factory)
    return built


def test_auto_starts_with_placeholder_not_a_guessed_type(fake_factory):
    """构造阶段还没探测，只能挂默认规格的占位适配器，不能提前声称自己是某种引擎。"""
    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    assert m._auto is True
    assert m.engine.spec.type == "llama_cpp"      # 占位
    assert m.detect is None


def test_explicit_type_is_not_probed(fake_factory, monkeypatch):
    """手动指定类型 = 用户覆盖，不该再被探测结果改写。"""
    calls = []

    def spy(http):
        calls.append(http)
        return None
    monkeypatch.setattr(mon, "detect_engine", spy)
    m = mon.HostMonitor(_cfg("basalt"), GlobalConfig())
    assert m._auto is False
    assert m.engine.spec.type == "basalt"
    assert calls == []      # 没探测：手动指定就是用户覆盖


def test_resolved_type_swaps_adapter(monkeypatch, fake_factory):
    async def fake_detect(http):
        return Detection("strata", "/health 自报 service=strata", ("/health→200(service=strata)",))
    monkeypatch.setattr(mon, "detect_engine", fake_detect)

    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    old = m.engine
    det = run(m._resolve_engine())

    assert det.type == "strata"
    assert m.engine is not old                    # 换了适配器
    assert m.engine.spec.type == "strata"
    assert old.stopped is True                    # 旧的关掉，不泄漏连接
    assert m.cfg.engine.type == "strata"
    kinds = [ev.get("type") for ev in m.events.list(20)]
    assert "engine_detected" in kinds


def test_unresolved_keeps_placeholder_and_says_so(monkeypatch, fake_factory):
    """端口上没有引擎自证：保留占位探活，但界面必须显示「未识别」而不是 llama.cpp。"""
    async def none_detect(http):
        return None
    monkeypatch.setattr(mon, "detect_engine", none_detect)

    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    assert run(m._resolve_engine()) is None
    assert m.engine.spec.type == "llama_cpp"      # 占位适配器仍在探活
    kinds = [ev.get("type") for ev in m.events.list(20)]
    assert "engine_unidentified" in kinds

    snap = m._build_snapshot(0.0, 0.0, "none")
    blk = snap["engine"]
    assert blk["type_auto"] is True
    assert blk["detected_type"] is None
    assert blk["display"] == "未识别"
    assert "重探" in blk["detect_evidence"]


def test_resolved_snapshot_carries_evidence(monkeypatch, fake_factory):
    async def fake_detect(http):
        return Detection("basalt", "/health 自报 service=basalt")
    monkeypatch.setattr(mon, "detect_engine", fake_detect)

    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    run(m._resolve_engine())
    blk = m._build_snapshot(0.0, 0.0, "none")["engine"]
    assert blk["detected_type"] == "basalt"
    assert blk["detect_evidence"] == "/health 自报 service=basalt"


def test_detect_http_uses_engine_endpoint_not_ssh_only():
    """探测目标 = 引擎地址+端口（engine_host 空时回落到 SSH 主机），与采集器同一地址来源。"""
    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    http = m._detect_http()
    assert "e2e.lan:8080" in str(http._client.base_url)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
