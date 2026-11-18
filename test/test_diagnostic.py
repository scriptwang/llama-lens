"""P2-1 一键体检：markdown 报告生成（纯函数）。"""
from backend.ctl.routers.diagnostic import _build_markdown, _build_data


def _row():
    return {
        "id": 4, "alias": "ai", "host": "10.0.0.28", "port": 22,
        "log_source": "journal", "log_unit": "llama-server", "log_path": None,
        "systemd_unit": "llama-server.service",
    }


def _snap():
    return {
        "engine": {"online": True, "type": "llama_cpp", "display": "llama.cpp",
                   "gen_speed_tps": 45.2,
                   "model": {"name": "Qwen3.8-27B-Q6_K.gguf"}},
        "host_metrics": {
            "reachable": True,
            "cpu": {"usage_pct": 12.5, "load": [0.5, 0.4, 0.3]},
            "mem": {"total_mb": 32000, "used_mb": 13000, "available_mb": 19000},
            "disk": {"mounts": [{"mount": "/", "size_gb": 476.0, "used_gb": 210.0,
                                 "avail_gb": 266.0, "use_pct": 44.0}]},
            "net": {"ifaces": [{"name": "eth0", "rx_mb_s": 1.2, "tx_mb_s": 0.3}]},
            "gpus": [{"index": 0, "name": "RTX 3080", "util_pct": 85.0,
                      "mem_used_mb": 18800, "mem_total_mb": 20480,
                      "temp_c": 72.0, "power_w": 280.0}],
        },
        "alerts": [{"level": "warn", "metric": "gpu_temp", "value": 72, "threshold": 70}],
    }


def test_engine_api_detected_flag():
    """auto 未识别主机：体检引擎卡不该报「失败（离线）」——detected=False 给前端转中性。"""
    d = _build_data(_row(), _snap(), [], [], [])
    assert d["engine_api"]["detected"] is True
    snap2 = _snap()
    snap2["engine"] = {"online": False, "type": "llama_cpp", "type_auto": True,
                       "detected_type": None, "display": "未识别"}
    d2 = _build_data(_row(), snap2, [], [], [])
    assert d2["engine_api"]["detected"] is False


def test_markdown_full():
    services = [{"name": "llama-server.service", "active_state": "active",
                 "sub_state": "running", "unit_file_state": "enabled"}]
    events = [{"ts": 1725600000, "level": "info", "type": "llama_up", "msg": "llama 上线"}]
    md = _build_markdown(_row(), _snap(), services, events, ["E some error"])
    for expected in ("# LLMLens 体检报告 — ai (10.0.0.28:22)",
                     "## 总体状态", "引擎：在线", "SSH：已连接",
                     "## 系统", "CPU：12%", "内存：12.7 GiB / 31.2 GiB",
                     "磁盘 /：44% 已用", "网络：rx 1.2 MB/s / tx 0.3 MB/s",
                     "## GPU", "RTX 3080", "85%", "72°C", "280 W",
                     "## 服务", "llama-server.service | active (running) | enabled",
                     "## 引擎 API", "Qwen3.8-27B-Q6_K.gguf", "45.2 tok/s",
                     "## 最近事件（1）", "llama 上线",
                     "## 最近错误日志（1）", "E some error"):
        assert expected in md, "缺少: %s" % expected


def test_markdown_no_snapshot():
    md = _build_markdown(_row(), None, [], [], [])
    assert "监控未启用" in md
    assert "无 GPU 数据" in md
    assert "未扫描到服务" in md
    assert "## 最近事件（0）" in md
    assert "## 最近错误日志（0）" in md


def test_markdown_alerts_listed():
    md = _build_markdown(_row(), _snap(), [], [], [])
    assert "[warn] gpu_temp：72 >= 70" in md


def test_markdown_flags_monitor_field_mismatch():
    """引擎不是 llama.cpp 却还沿用 llama-server 的日志/systemd 单元 → 体检点名并给改法。"""
    row = _row()
    row["engine_type"] = "strata"
    md = _build_markdown(row, _snap(), [], [], [])
    assert "## 配置一致性" in md
    assert "日志单元仍是 `llama-server`" in md
    assert "strata.service" in md          # 改法给出规格建议值
    assert "systemd 单元仍是 `llama-server.service`" in md

    row2 = _row()
    row2.update({"engine_type": "strata", "log_unit": "strata-iq3-2p",
                 "systemd_unit": "strata-iq3-2p.service"})
    assert "## 配置一致性" not in _build_markdown(row2, _snap(), [], [], [])
