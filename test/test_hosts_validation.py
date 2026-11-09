import pytest

from backend.ctl.errors import ApiError
from backend.ctl.routers.diagnostic import _monitor_mismatch
from backend.ctl.routers.hosts import spec_monitor_defaults, validate_monitor_fields
from backend.engine.spec import known_types


def test_valid_fields_pass():
    validate_monitor_fields("llama-server.service", "llama-server", "journal",
                            "llama-server", None, ["/", "/share"])
    validate_monitor_fields("llama.service", "llama-server", "file",
                            "llama-server", "/var/log/llama.log", ["/"])


@pytest.mark.parametrize("bad_name", ["x; rm -rf /", "a$(reboot)", "a`id`", "a b", ""])
def test_process_name_injection_rejected(bad_name):
    with pytest.raises(ApiError):
        validate_monitor_fields("u.service", bad_name, "journal", "u", None, ["/"])


@pytest.mark.parametrize("bad_unit", ["u; rm -rf /", "a b", "a$(x)"])
def test_systemd_unit_injection_rejected(bad_unit):
    with pytest.raises(ApiError):
        validate_monitor_fields(bad_unit, "llama-server", "journal", "u", None, ["/"])


@pytest.mark.parametrize("bad_log_unit", ["u; x", "a b"])
def test_log_unit_injection_rejected(bad_log_unit):
    with pytest.raises(ApiError):
        validate_monitor_fields("u.service", "llama-server", "journal", bad_log_unit, None, ["/"])


@pytest.mark.parametrize("bad_mount", ["/; rm", "/a b", "relative", ""])
def test_mount_injection_rejected(bad_mount):
    with pytest.raises(ApiError):
        validate_monitor_fields("u.service", "llama-server", "journal", "u", None, [bad_mount])


def test_file_source_requires_path():
    with pytest.raises(ApiError):
        validate_monitor_fields("u.service", "llama-server", "file", "u", None, ["/"])


def test_file_source_bad_path_rejected():
    with pytest.raises(ApiError):
        validate_monitor_fields("u.service", "llama-server", "file", "u", "/var/log/a b.log", ["/"])
    with pytest.raises(ApiError):
        validate_monitor_fields("u.service", "llama-server", "file", "u", "relative.log", ["/"])


def test_bad_log_source_rejected():
    with pytest.raises(ApiError):
        validate_monitor_fields("u.service", "llama-server", "syslog", "u", None, ["/"])


# ---- 监控默认值按引擎规格兜底（不再是 llama-server 字面量）----

def test_monitor_defaults_follow_engine_spec():
    """新增主机时表单不传这三个字段，默认值必须跟着引擎规格，不能一律 llama-server。"""
    # llama_cpp：与历史字面量完全一致（回归护栏）
    assert spec_monitor_defaults("llama_cpp") == ("llama-server", "llama-server.service", "llama-server")
    assert spec_monitor_defaults(None) == ("llama-server", "llama-server.service", "llama-server")
    assert spec_monitor_defaults("strata") == ("strata-host", "strata.service", "strata")
    assert spec_monitor_defaults("basalt") == ("basalt-host", "basalt.service", "basalt")
    assert spec_monitor_defaults("ninfer") == ("ninfer-serve", "ninfer.service", "ninfer")
    # sglang / vllm 的 comm 为空（主进程是 python3），进程名留占位、匹配靠 process_cmdline
    proc, unit, log_unit = spec_monitor_defaults("sglang")
    assert (proc, unit, log_unit) == ("llama-server", "sglang.service", "sglang")


def test_monitor_defaults_pass_own_validation():
    """兜底值本身必须能通过注入校验（否则新增引擎就会把 connect 变成 400）。"""
    for et in known_types():
        proc, unit, log_unit = spec_monitor_defaults(et)
        validate_monitor_fields(unit, proc, "journal", log_unit, None, ["/"])


# ---- 体检点名：引擎类型与监控字段不一致 ----

def _row(**kw):
    base = {"id": 1, "engine_type": "llama_cpp", "log_unit": "llama-server",
            "systemd_unit": "llama-server.service"}
    base.update(kw)
    return base


def test_mismatch_flags_stale_llama_defaults():
    hints = _monitor_mismatch(_row(engine_type="ninfer"))
    assert len(hints) == 2
    assert "llama-server" in hints[0] and "ninfer.service" in hints[0]


def test_mismatch_silent_for_correct_or_llama():
    assert _monitor_mismatch(_row()) == []   # llama_cpp 用 llama-server 是对的
    assert _monitor_mismatch(_row(engine_type="strata", log_unit="strata-iq3-2p",
                                  systemd_unit="strata-iq3-2p.service")) == []
    assert _monitor_mismatch(_row(engine_type="bogus")) == []   # 未知类型不猜
