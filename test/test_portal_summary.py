"""portal_summary 的 gpus 载荷：主页卡直读功耗/温度（二十一批）。"""
import asyncio

import pytest

from backend.monitor import HostMonitor
from backend.config import EngineCfg, GlobalConfig, HostConfig, LlamaCfg, SshCfg


@pytest.fixture(autouse=True)
def _loop():
    """HostMonitor 构造要当前 event loop；全量跑时别家的 loop fixture 会置 None
    （test_monitor_engine_auto 同款先例），单跑绿全量红就是它。"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    loop.close()
    asyncio.set_event_loop(None)


def _monitor():
    cfg = HostConfig(
        id="h1", name="主机一",
        llama=LlamaCfg(),
        ssh=SshCfg(host="h1.lan"),
        engine=EngineCfg(type="vllm", host="h1.lan", port=8080),
    )
    m = HostMonitor(cfg, GlobalConfig())
    m.snapshot = lambda: {
        "engine": {"online": True, "model": {"name": "m"}, "gen_speed_tps": 10.0,
                   "prompt_speed_tps": 100.0, "speed_source": "metrics"},
        "host_metrics": {
            "reachable": True, "cpu": {"usage_pct": 5.0}, "mem": {"used_mb": 1, "total_mb": 2},
            "gpus": [{"index": 0, "util_pct": 100.0, "mem_used_mb": 9000, "mem_total_mb": 10000,
                      "temp_c": 78.4, "power_w": 165.2, "power_limit_w": 175.0}],
        },
        "alerts": [],
    }
    return m


def test_portal_gpus_carry_temp_and_power():
    s = _monitor().portal_summary()
    g = s["gpus"][0]
    assert g["temp_c"] == 78.4
    assert g["power_w"] == 165.2
    assert g["power_limit_w"] == 175.0
    assert g["mem_pct"] == 90.0
