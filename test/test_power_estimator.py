"""功耗估算与 WOL（idlehub 公式/事故防护移植）。"""
from backend.power.estimator import DEFAULT_HOST_POWER, estimate_w, normalize_cfg
from backend.power.wol import magic_packet, normalize_mac, send_wol, valid_mac


def test_estimate_formula_idle_no_gpu():
    cfg = normalize_cfg(None)
    # base + cpu_idle = 40 + 45
    assert estimate_w(0.0, [], cfg) == 85.0
    # cpu 缺失按 0 计（与 idlehub 一致）
    assert estimate_w(None, [], cfg) == 85.0


def test_estimate_formula_full_cpu_with_gpus():
    cfg = normalize_cfg(None)
    # base + cpu_max + Σ gpu = 40 + 135 + 300 + 310
    assert estimate_w(100.0, [300.0, 310.0], cfg) == 785.0


def test_estimate_formula_linear_cpu():
    cfg = normalize_cfg(None)
    # 50% CPU = 45 + 0.5*(135-45) = 90 → 40 + 90
    assert estimate_w(50.0, [], cfg) == 130.0


def test_normalize_cfg_row_and_defaults():
    cfg = normalize_cfg({"base_w": "42", "mac": "aa:bb:cc:dd:ee:ff", "actions_allowed": 1})
    assert cfg["base_w"] == 42.0
    assert cfg["cpu_max_w"] == DEFAULT_HOST_POWER["cpu_max_w"]
    assert cfg["mac"] == "aa:bb:cc:dd:ee:ff"
    assert cfg["actions_allowed"] == 1
    # 脏值不覆盖默认
    assert normalize_cfg({"base_w": "bad"})["base_w"] == DEFAULT_HOST_POWER["base_w"]


def test_valid_mac():
    assert valid_mac("52:54:00:AA:bb:cc")
    assert valid_mac("52-54-00-aa-bb-cc")
    assert valid_mac("525400aabbcc")
    assert not valid_mac("52:54:00:aa:bb")      # 5 字节（idlehub 事故形态）
    assert not valid_mac("zz5400aabbcc")
    assert not valid_mac("")
    assert not valid_mac(None)


def test_normalize_mac():
    assert normalize_mac("AA:BB:CC:dd:EE:ff") == "aabbccddeeff"


def test_magic_packet_102_bytes():
    pkt = magic_packet("52:54:00:aa:bb:cc")
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:12] == bytes.fromhex("525400aabbcc")


def test_magic_packet_rejects_short_mac():
    # idlehub 事故防护：86B 包（MAC 少一字节）必须抛错而不是发出
    try:
        magic_packet("52:54:00:aa:bb")
        raise AssertionError("短 MAC 未抛 ValueError")
    except ValueError:
        pass


def test_send_wol_returns_int():
    # 沙箱/无广播路由环境允许 0，只验证不抛异常且返回计数
    n = send_wol("52:54:00:aa:bb:cc", ["127.0.0.1"])
    assert isinstance(n, int) and n >= 0
