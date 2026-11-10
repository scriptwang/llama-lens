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


def test_process_identity_left_empty_for_port_lookup():
    """进程名 / cmdline / unit 一律留空：写死的值会过期，端口和 cgroup 才是事实。

    旧行为是按规格表猜（sglang → cmdline "sglang serve"、ninfer → ninfer-serve、
    llama_cpp → llama-server 三件套）。引擎一换、服务一改名，这些值就成了垃圾：
    进程卡找不到进程、日志 Tab 查别人的单元。现在留空，由采集器在 OS 侧按
    引擎端口反查（见 pollers/ssh_host.py 的 ==PIDMETA== 段）。
    """
    for t in ("sglang", "ninfer", "llama_cpp", "strata", "basalt", "vllm"):
        h = _yaml_host(type=t)
        assert (h.process_name, h.process_cmdline, h.systemd_unit, h.log.unit) == \
            ("", "", "", ""), t


def test_explicit_identity_still_wins():
    """留空才自动；人显式填的值照旧优先（采集器只在端口反查失败时用它兜底）。"""
    d = {"id": "h2", "name": "H2", "llama": {"host": "x"},
         "ssh": {"host": "x", "user": "u", "password": "p"},
         "engine": {"type": "sglang"}, "systemd_unit": "my-sg.service",
         "process_name": "python3", "process_cmdline": "sglang serve",
         "log": {"unit": "my-sg"}}
    h = _build_host(d, {})
    assert h.systemd_unit == "my-sg.service"
    assert h.process_name == "python3"
    assert h.process_cmdline == "sglang serve"
    assert h.log.unit == "my-sg"


def test_auto_engine_type_in_yaml_does_not_crash():
    """engine.type=auto 是指令不是规格：yaml 路径不能去 get_spec("auto")，
    进程身份留空，端口取显式值或 llama.port。"""
    h = _yaml_host(type="auto", port=8080)
    assert h.engine.type == "auto"
    assert h.engine.port == 8080
    assert h.process_name == "" and h.systemd_unit == ""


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
