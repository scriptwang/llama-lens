"""P3b：引擎下拉接口 = 规格表（新增引擎无需改前端）。"""
from backend.ctl.routers.hosts import list_engine_types
from backend.engine.spec import AUTO_TYPE, SPECS


def test_engine_options_cover_all_registered_specs():
    payload = list_engine_types(request=None, user=None)
    engines = payload["data"]["engines"]
    # 第一项必须是 auto（2026-11-10 机制调整：类型按端口探测，人只在认不出时覆盖）
    assert engines[0]["type"] == AUTO_TYPE and engines[0]["display"]
    assert {e["type"] for e in engines[1:]} == set(SPECS)
    for e in engines[1:]:
        assert e["display"] and e["default_port"] > 0
        assert isinstance(e["capabilities"], list) and e["capabilities"]
        assert isinstance(e["model_switchable"], bool)


def test_engine_options_are_json_serialisable():
    import json
    json.dumps(list_engine_types(request=None, user=None)["data"])
