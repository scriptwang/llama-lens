from backend.diff import DiffEngine


def test_cpu_pct_first_none_then_value():
    d = DiffEngine()
    assert d.cpu_pct("k", 1.0, 100, 50) is None
    # total 100→200 (Δ100)，idle 50→70 (Δ20) → 80%
    assert d.cpu_pct("k", 2.0, 200, 70) == 80.0


def test_cpu_pct_clamped_and_invalid():
    d = DiffEngine()
    d.cpu_pct("k", 1.0, 100, 100)
    # idle 回退（计数器异常）→ 钳制 100
    assert d.cpu_pct("k", 2.0, 200, 90) == 100.0
    # Δtotal <= 0 → None
    assert d.cpu_pct("k", 3.0, 200, 90) is None


def test_process_cpu_pct():
    d = DiffEngine()
    assert d.process_cpu_pct("p", 1.0, 0) is None
    # 1s 内 100 ticks（CLK_TCK=100）= 单核 100%
    assert d.process_cpu_pct("p", 2.0, 100) == 100.0


def test_bytes_rate():
    d = DiffEngine()
    assert d.bytes_rate("b", 1.0, 1000) is None
    assert d.bytes_rate("b", 3.0, 2000) == 500.0


def test_prune_keeps_only_listed_pids():
    d = DiffEngine()
    d.cpu_pct("ps:h:1", 1.0, 10, 5)
    d.cpu_pct("ps:h:2", 1.0, 10, 5)
    d.cpu_pct("other:1", 1.0, 10, 5)
    d.prune("ps:h:", {1})
    assert "ps:h:1" in d._prev
    assert "ps:h:2" not in d._prev
    assert "other:1" in d._prev


def test_energy_watts():
    d = DiffEngine()
    assert d.energy_watts("r", 1.0, 1000.0, 2147483648) is None  # 首采无基线
    # Δ1_000_000 µJ / 5 s = 200_000 µW = 0.2 W
    assert d.energy_watts("r", 6.0, 1_001_000.0, 2147483648) == 0.2


def test_energy_watts_wraparound():
    """31 位计数器回绕：de<0 时按 max_energy_range_uj 补偿。"""
    d = DiffEngine()
    prev, new, wrap = 2_147_000_000.0, 200_000.0, 2_147_483_648
    d.energy_watts("r", 1.0, prev, wrap)
    w = d.energy_watts("r", 6.0, new, wrap)
    # 原始差 new-prev 为负 → 触发回绕补偿
    de = (new - prev) + wrap  # 补偿后的真实增量
    assert de > 0
    assert abs(w - de / 5.0 / 1e6) < 1e-12


def test_energy_watts_negative_without_wrap():
    d = DiffEngine()
    d.energy_watts("r", 1.0, 500.0, None)
    assert d.energy_watts("r", 5.0, 400.0, None) is None  # 无回绕信息，负差值视为无效
