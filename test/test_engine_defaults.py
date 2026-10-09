"""P2b：引擎默认值（端口/进程识别/unit 建议）一律来自 engine/spec.py 规格表。"""
import pytest

from backend.config import _build_host
from backend.ctl.errors import ApiError
from backend.ctl.routers.hosts import validate_engine_fields
from backend.engine.spec import SPECS, get_spec


def _yaml_host(**engine):
    return _build_host({
        "id": "h1", "name": "H1",
        "llama": {"host": "10.0.0.1"},
        "ssh": {"host": "10.0.0.1", "user": "root", "password": "x"},
        "engine": engine,
    }, {})


def test_yaml_engine_default_port_from_spec():
    assert _yaml_host(type="sglang").llama is not None
    assert _yaml_host(type="sglang").engine.port == 30000
    assert _yaml_host(type="ninfer").engine.port == 8080
    assert _yaml_host(type="vllm").engine.port == 8000
    assert _yaml_host(type="strata").engine.port == 8080
    assert _yaml_host(type="llama_cpp").engine.port == 8080


def test_yaml_explicit_port_wins_over_spec():
    assert _yaml_host(type="sglang", port=30001).engine.port == 30001


def test_process_defaults_from_spec():
    # sglang：comm 名对不上 → 规格表给 cmdline 固定串
    h = _yaml_host(type="sglang")
    assert h.process_cmdline == "sglang serve"
    # ninfer：规格表给 comm 名
    h2 = _yaml_host(type="ninfer")
    assert h2.process_name == "ninfer-serve"
    # llama_cpp：保持旧默认，零回归
    h3 = _yaml_host(type="llama_cpp")
    assert h3.process_name == "llama-server"
    assert h3.systemd_unit == "llama-server.service"


def test_unit_hint_per_engine():
    assert _yaml_host(type="sglang").systemd_unit == "sglang.service"
    assert _yaml_host(type="ninfer").systemd_unit == "ninfer.service"
    # 用户显式指定优先
    d = {"id": "h2", "name": "H2", "llama": {"host": "x"}, "ssh": {"host": "x", "user": "u", "password": "p"},
         "engine": {"type": "sglang"}, "systemd_unit": "my-sg.service"}
    assert _build_host(d, {}).systemd_unit == "my-sg.service"


def test_unknown_engine_type_rejected_with_supported_list():
    with pytest.raises(ValueError) as e:
        _yaml_host(type="madeup")
    msg = str(e.value)
    assert "madeup" in msg and "sglang" in msg and "ninfer" in msg


def test_validate_engine_fields_uses_registry():
    for t in SPECS:
        validate_engine_fields(t, "")
    with pytest.raises(ApiError):
        validate_engine_fields("madeup", "")


def test_info_probe_defined_for_all_registered_engines():
    for t, s in SPECS.items():
        assert (s.info or s.probe).path.startswith("/"), t
