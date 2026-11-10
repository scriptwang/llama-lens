"""P2c：默认引擎类型只有一个真相（engine/spec.py DEFAULT_ENGINE_TYPE）。"""
from backend.config import _build_engine
from backend.ctl.schemas import HostConnectReq
from backend.engine.spec import AUTO_TYPE, DEFAULT_ENGINE_TYPE, SPECS, get_spec


def test_default_engine_type_is_registered():
    assert DEFAULT_ENGINE_TYPE in SPECS
    assert get_spec(DEFAULT_ENGINE_TYPE).default_port == 8080


def test_empty_engine_config_falls_back_to_default_type():
    assert _build_engine({}, {"host": "1.2.3.4"}).type == DEFAULT_ENGINE_TYPE


def test_request_schema_default_is_auto_not_a_concrete_engine():
    """表单/接口的新主机默认 auto（按端口探测），不再预设成某个具体引擎。

    DEFAULT_ENGINE_TYPE 仍然兜另外两处：YAML 里写了 engine 段但没写 type，
    以及 DB 列的 DEFAULT 值（历史行为，不动它免得把老库里的行读成 auto）。
    """
    assert HostConnectReq(host="10.0.0.1", username="root").engine_type == AUTO_TYPE
    assert _build_engine({"host": "1.2.3.4"}, {"host": "1.2.3.4"}).type == DEFAULT_ENGINE_TYPE
