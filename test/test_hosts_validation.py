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


# 空串不在这里：进程名留空是合法值（= 按端口反查），见 test_empty_identity_passes_validation
@pytest.mark.parametrize("bad_name", ["x; rm -rf /", "a$(reboot)", "a`id`", "a b"])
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


# ---- 监控身份字段默认留空 = 按引擎端口反查（不回填任何字面量）----

def test_monitor_defaults_are_empty_by_design():
    """留空是契约：含义是「不写死，采集器按端口在 OS 侧反查 pid/comm/unit」。

    旧行为是按引擎规格兜底——那只是把 llama-server 换成 strata-host / sglang.service，
    引擎一换或 unit 一改名就又变成垃圾值（进程卡找不到进程、日志查别人的单元）。
    """
    for et in [None, "auto"] + list(known_types()):
        assert spec_monitor_defaults(et) == ("", "", ""), et


def test_empty_identity_passes_validation():
    """清空这三个字段必须过校验：清空 = 回到自动，不是非法输入。"""
    validate_monitor_fields("", "", "journal", "", None, ["/"])
    validate_monitor_fields(None, None, "journal", None, None, ["/"])
    # 非空仍然要防命令注入
    with pytest.raises(ApiError):
        validate_monitor_fields("ok.service", "rm -rf /", "journal", "ok", None, ["/"])


# ---- 体检点名：写死的 unit 与端口反查结果冲突 ----

def test_mismatch_compares_configured_unit_with_port_lookup():
    """只点名冲突，不覆盖人填的值（自动改写会静默推翻用户配置）。"""
    hints = _monitor_mismatch(
        _row(engine_type="strata", log_unit="", systemd_unit="old-name.service"),
        {"unit": "strata-iq3-2p.service", "port": 8080, "psrc": "port"})
    assert len(hints) == 1, hints
    assert "old-name.service" in hints[0] and "strata-iq3-2p.service" in hints[0]
    # 与反查一致 → 不吵
    assert _monitor_mismatch(
        _row(engine_type="strata", log_unit="", systemd_unit="strata-iq3-2p.service"),
        {"unit": "strata-iq3-2p.service", "port": 8080}) == []
    # 全留空（当前自动状态）→ 不吵
    assert _monitor_mismatch(_row(engine_type="auto", log_unit="", systemd_unit=""),
                             {"unit": "anything.service"}) == []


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
