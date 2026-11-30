"""夜间功耗报告生成（1m 数据现算 est/energy + 口径说明）。"""
from datetime import datetime

from backend.power.estimator import normalize_cfg
from backend.power.report import _host_row_stats, build_report, report_window
from backend.power.store import PowerStore


class FakeHistory:
    def __init__(self, rows_1m=None, events=None):
        self.rows_1m = rows_1m or {}
        self.events = events or {}

    def query_host_1m(self, mid, t0, t1, stride=1):
        return [r for r in self.rows_1m.get(mid, []) if t0 <= r[0] <= t1]

    def query_events_range(self, mid, t0, t1, limit=500):
        return [e for e in self.events.get(mid, []) if t0 <= e["ts"] <= t1]


def _cfg3():
    """三值填齐：主板 40 + 单路 CPU 45 + 单卡 GPU 20 → 待机线 105，判定线 131.2。"""
    return normalize_cfg({"gpu_idle_w": 20, "cpu_idle_w": 45, "mobo_idle_w": 40})


def _minute_rows(date_str, minutes, cpu=2.0, gpu_power=20.0):
    """窗口起点开始连续 minutes 个 1m 行。"""
    w0, _ = report_window(date_str)
    rows = []
    for i in range(minutes):
        ts = w0 + i * 60
        gpu = ('{"0": {"util_avg": 2.0, "power_avg": %s}}' % gpu_power) if gpu_power is not None else None
        rows.append((ts, cpu, None, None, None, None, None, gpu))
    return rows


def test_report_window():
    w0, w1 = report_window("2026-11-04")
    s, e = datetime.fromtimestamp(w0), datetime.fromtimestamp(w1)
    assert (s.year, s.month, s.day, s.hour, s.minute) == (2026, 11, 3, 21, 0)
    assert (e.year, e.month, e.day, e.hour, e.minute) == (2026, 11, 4, 9, 30)
    assert w1 - w0 == 12.5 * 3600


def test_host_row_stats_energy_and_idle():
    cfg = _cfg3()
    rows = _minute_rows("2026-11-04", 60, cpu=0.0)  # GPU 实测 20W = 单卡空闲值
    st = _host_row_stats(rows, cfg, report_window("2026-11-04")[0])
    assert st["online_sec"] == 3600
    assert st["idle_sec"] == 3600          # est 105 < 判定线 131.2
    assert st["busy_sec"] == 0
    # est = 主板 40 + CPU 45 + GPU 实测 20 = 105W；60 分钟（1h）→ 105 Wh
    assert st["energy_wh"] == 105.0
    assert st["w_avg"] == 105.0
    assert st["w_max"] == 105.0
    # 第一个桶（21 点）：60 分钟全部落桶 → 105 Wh
    assert st["hourly_n"][0] == 60
    assert st["hourly"][0] == 105.0


def test_host_row_stats_busy():
    cfg = _cfg3()
    rows = _minute_rows("2026-11-04", 30, cpu=50.0, gpu_power=200.0)
    st = _host_row_stats(rows, cfg, report_window("2026-11-04")[0])
    assert st["idle_sec"] == 0            # est 285 ≥ 判定线 131.2
    assert st["busy_sec"] == 1800
    # est = 40 + 45 + 200(GPU 实测) = 285W × 0.5h = 142.5Wh（CPU% 不进估算）
    assert st["energy_wh"] == 285 * 0.5


def test_host_row_stats_no_gpu_and_bad_json():
    cfg = _cfg3()
    w0, _ = report_window("2026-11-04")
    rows = [
        (w0, 2.0, None, None, None, None, None, None),            # 无 GPU
        (w0 + 60, 2.0, None, None, None, None, None, "not-json"),  # 脏 JSON 跳过
    ]
    st = _host_row_stats(rows, cfg, w0)
    assert st["online_sec"] == 120
    # 报告口径只看数字：无 GPU 读数时 est 少一项（估算=85 < 131.2 判空闲）。
    # （实时判定不同：idle.py 要求 GPU 读数存在，读不到 = busy）
    assert st["idle_sec"] == 120
    # est = 40 + 45 + 0 = 85W；2 分钟
    assert st["energy_wh"] == round(85 * 2 * 60 / 3600, 1)


def test_build_report_markdown_and_total(tmp_path):
    pstore = PowerStore(str(tmp_path / "power.db"))
    pstore.set_policy({"enabled": 1, "window_start": "00:00", "window_end": "09:00",
                       "idle_minutes": 180, "action": "log", "check_sessions": 1,
                       "report_at": "09:05"})
    hist = FakeHistory(
        rows_1m={"ai": _minute_rows("2026-11-04", 60, cpu=0.0)},
        events={"ai": [
            {"ts": report_window("2026-11-04")[0] + 100, "level": "info",
             "type": "power_idle_start", "msg": "空闲开始"},
            {"ts": report_window("2026-11-04")[0] + 200, "level": "info",
             "type": "engine_down", "msg": "不应出现在报告"},
        ]},
    )
    content, stats = build_report(hist, pstore,
                                  [{"mid": "ai", "name": "AI主机",
                                    "cfg": _cfg3()}], "2026-11-04")
    assert stats["date"] == "2026-11-04"
    assert stats["total_wh"] == 105.0  # 60 分钟 × (40+45+20) W
    assert "夜间功耗报告 2026-11-04" in content
    assert "AI主机" in content
    assert "power_idle_start" in content
    assert "engine_down" not in content
    assert "口径说明" in content
    assert "总估算能耗" in content
    # 汇总表格行
    assert "| AI主机 |" in content


def test_build_report_empty_host(tmp_path):
    pstore = PowerStore(str(tmp_path / "power.db"))
    hist = FakeHistory()
    content, stats = build_report(hist, pstore,
                                  [{"mid": "gone", "name": "离线主机",
                                    "cfg": normalize_cfg(None)}], "2026-11-04")
    assert stats["total_wh"] == 0.0
    assert "离线主机" in content
    assert "0.0 Wh" in content
