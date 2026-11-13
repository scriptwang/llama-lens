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
        llama=LlamaCfg(),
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

    def spy(http, proc=None):
        calls.append(http)
        return None
    monkeypatch.setattr(mon, "detect_engine", spy)
    m = mon.HostMonitor(_cfg("basalt"), GlobalConfig())
    assert m._auto is False
    assert m.engine.spec.type == "basalt"
    assert calls == []      # 没探测：手动指定就是用户覆盖


def test_resolved_type_swaps_adapter(monkeypatch, fake_factory):
    async def fake_detect(http, proc=None):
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
    async def none_detect(http, proc=None):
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
    async def fake_detect(http, proc=None):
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


def test_resolve_passes_process_identity_to_detect(monkeypatch, fake_factory):
    """端口反查到的进程身份必须参与判定（ninfer 冒充 llama 形状时的正解来源）。"""
    seen = []

    async def fake_detect(http, proc=None):
        seen.append(proc)
        return None
    monkeypatch.setattr(mon, "detect_engine", fake_detect)

    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    m.ssh_poller.identity = {"pid": 7, "comm": "ninfer-serve", "psrc": "port"}
    run(m._resolve_engine())
    assert seen and seen[0] and seen[0]["comm"] == "ninfer-serve"


def test_recheck_reruns_even_when_identified_online(monkeypatch, fake_factory):
    """识别过 + 在线不再免检：2026-11-12 用户换服务后顶栏抱旧结论的根因修复。"""
    calls = []

    async def fake_detect(http, proc=None):
        calls.append(1)
        return Detection("basalt", "/health 自报 service=basalt")
    monkeypatch.setattr(mon, "detect_engine", fake_detect)

    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    m.engine.online = True
    m.detect = Detection("basalt", "x")
    m._last_detect = 0.0          # 距上次探测远超 60s

    n = [0]

    async def fake_sleep(_s):
        n[0] += 1
        if n[0] >= 2:
            m._stopped = True
    monkeypatch.setattr(mon.asyncio, "sleep", fake_sleep)
    run(m._auto_recheck_loop())
    assert len(calls) == 1


def test_identity_change_reprobes_bypassing_throttle(monkeypatch, fake_factory):
    """端口进程换人（服务被切换）：不等 60s 节流，下一拍立刻重探。"""
    calls = []

    async def fake_detect(http, proc=None):
        calls.append(proc)
        return Detection("basalt", "端口进程自证：comm=basalt")
    monkeypatch.setattr(mon, "detect_engine", fake_detect)

    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    m._identity_sig = (111, "basalt", "/usr/bin/basalt", "/usr/bin/basalt", "", "")
    m._last_detect = __import__("time").time() + 10**6   # 节流窗口内
    m.ssh_poller.identity = {"pid": 222, "comm": "ninfer-serve",
                             "argv0": "/usr/bin/ninfer-serve"}

    n = [0]

    async def fake_sleep(_s):
        n[0] += 1
        if n[0] >= 2:
            m._stopped = True
    monkeypatch.setattr(mon.asyncio, "sleep", fake_sleep)
    run(m._auto_recheck_loop())
    assert len(calls) == 1 and calls[0]["comm"] == "ninfer-serve"


def test_identity_arrival_after_shape_guess_reprobes_immediately(monkeypatch, fake_factory):
    """开机竞态（2026-11-13 tvai 实锤）：首探早于 SSH 身份到位，HTTP 形状把 ninfer
    判成 llama_cpp；身份下一拍到齐 → 立刻重判，不许顶满 60s 节流。"""
    calls = []

    async def fake_detect(http, proc=None):
        calls.append(proc)
        if proc:
            return Detection("ninfer", "端口进程自证：comm=ninfer-serve")
        return Detection("llama_cpp", "/props+/slots 形状")
    monkeypatch.setattr(mon, "detect_engine", fake_detect)

    m = mon.HostMonitor(_cfg("auto"), GlobalConfig())
    m._last_detect = __import__("time").time() + 10**6   # 节流窗口内
    m.ssh_poller.identity = {}                           # 首拍身份还没反查到

    n = [0]

    async def fake_sleep(_s):
        n[0] += 1
        if n[0] == 1:
            m.ssh_poller.identity = {"pid": 971656, "comm": "ninfer-serve",
                                     "argv0": "/root/ninfer-gsq/build/apps/ninfer-serve"}
        else:
            m._stopped = True
    monkeypatch.setattr(mon.asyncio, "sleep", fake_sleep)
    run(m._auto_recheck_loop())
    # 第一拍（身份空）不探；第二拍身份到齐立即探，且带着进程自证
    assert len(calls) == 1 and calls[0]["comm"] == "ninfer-serve"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
