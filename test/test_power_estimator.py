"""功耗估算与 WOL（2026-11-30 三值口径：主板 + CPU空闲×路数 + Σ GPU 实测）。"""
from backend.power.estimator import (DEFAULT_HOST_POWER, cpu_count_of, estimate_w,
                                     idle_line_w, idle_terms, idle_threshold_w,
                                     normalize_cfg)
from backend.power.wol import magic_packet, normalize_mac, send_wol, valid_mac


def _cfg3(**kw):
    base = {"gpu_idle_w": 20, "cpu_idle_w": 50, "mobo_idle_w": 40, "cpu_count": 2}
    base.update(kw)
    return normalize_cfg(base)


def test_estimate_sum_three_value():
    cfg = _cfg3()
    # mobo 40 + cpu 50×2 + Σ gpu (300+310)
    assert estimate_w([300.0, 310.0], cfg) == 750.0
    assert estimate_w([], cfg) == 140.0
    # None GPU 读数按 0 计（不影响常数项）
    assert estimate_w([None], cfg) == 140.0


def test_estimate_missing_terms_count_zero():
    # 常数项未填按 0：估算只含已知项（缺什么数字就少什么，不掺猜测）
    cfg = normalize_cfg({"gpu_idle_w": 20})
    assert estimate_w([10.0], cfg) == 10.0


def test_idle_line_requires_all_three():
    cfg = normalize_cfg({"gpu_idle_w": 20, "cpu_idle_w": 50})
    assert idle_line_w(cfg, 2) is None
    assert idle_threshold_w(cfg, 2) is None
    cfg = _cfg3()
    # 20×2卡 + 50×2路 + 40 = 180；判定线 ×1.25 = 225
    assert idle_line_w(cfg, 2) == 180.0
    assert idle_threshold_w(cfg, 2) == 225.0


def test_idle_terms_counts_and_subs():
    by = {t["key"]: t for t in idle_terms(_cfg3(), 3)}
    assert by["gpu_idle_w"]["count"] == 3 and by["gpu_idle_w"]["sub"] == 60.0
    assert by["cpu_idle_w"]["count"] == 2 and by["cpu_idle_w"]["sub"] == 100.0
    assert by["mobo_idle_w"]["count"] == 1 and by["mobo_idle_w"]["sub"] == 40.0
    # 未填项：w/sub 均 None（UI 据此给「未填」提示）
    by = {t["key"]: t for t in idle_terms(normalize_cfg(None), 2)}
    assert by["gpu_idle_w"]["w"] is None and by["gpu_idle_w"]["sub"] is None
    assert by["gpu_idle_w"]["count"] == 2


def test_normalize_cfg_defaults_and_dirty():
    cfg = normalize_cfg(None)
    assert cfg["gpu_idle_w"] is None and cfg["cpu_idle_w"] is None
    assert cfg["mobo_idle_w"] is None and cfg["cpu_count"] is None
    assert cpu_count_of(cfg) == 1
    cfg = normalize_cfg({"gpu_idle_w": "42", "mac": "aa:bb:cc:dd:ee:ff",
                         "actions_allowed": 1})
    assert cfg["gpu_idle_w"] == 42.0
    assert cfg["mac"] == "aa:bb:cc:dd:ee:ff"
    assert cfg["actions_allowed"] == 1
    # 脏值/负值 = 未填（不猜测、不兜底默认瓦数）
    assert normalize_cfg({"gpu_idle_w": "bad"})["gpu_idle_w"] is None
    assert normalize_cfg({"mobo_idle_w": -5})["mobo_idle_w"] is None
    # 旧列不再进模型：静默忽略
    assert "base_w" not in normalize_cfg({"base_w": 40})
    assert DEFAULT_HOST_POWER["cpu_idle_w"] is None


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
