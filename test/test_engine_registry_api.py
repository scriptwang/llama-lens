"""P3b：引擎下拉接口 = 规格表（新增引擎无需改前端）。"""
from backend.ctl.routers.hosts import list_engine_types
from backend.engine.spec import SPECS


def test_engine_options_cover_all_registered_specs():
    payload = list_engine_types(request=None, user=None)
    engines = payload["data"]["engines"]
    assert {e["type"] for e in engines} == set(SPECS)
    for e in engines:
        assert e["display"] and e["default_port"] > 0
        assert isinstance(e["capabilities"], list) and e["capabilities"]
        assert isinstance(e["model_switchable"], bool)


def test_engine_options_are_json_serialisable():
    import json
    json.dumps(list_engine_types(request=None, user=None)["data"])
