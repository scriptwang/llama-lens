"""P2c：默认引擎类型只有一个真相（engine/spec.py DEFAULT_ENGINE_TYPE）。"""
from backend.config import _build_engine
from backend.ctl.schemas import HostConnectReq
from backend.engine.spec import DEFAULT_ENGINE_TYPE, SPECS, get_spec


def test_default_engine_type_is_registered():
    assert DEFAULT_ENGINE_TYPE in SPECS
    assert get_spec(DEFAULT_ENGINE_TYPE).default_port == 8080


def test_empty_engine_config_falls_back_to_default_type():
    assert _build_engine({}, {"host": "1.2.3.4"}).type == DEFAULT_ENGINE_TYPE


def test_request_schema_default_matches_constant():
    assert HostConnectReq(host="10.0.0.1", username="root").engine_type == DEFAULT_ENGINE_TYPE
