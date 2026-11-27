import json
import time

from backend.history import HistoryStore, HistoryWriter


def test_store_write_query(tmp_path):
    store = HistoryStore(str(tmp_path / "h.db"))
    store.write_engine([("h1", 1000, 10.0, 20.0, 100, None, None, 42.0, 1.0, 0.0, 0.25),
                       ("h1", 1001, 11.0, 21.0, 101, 0.9, 3.5, 72.5, 1.0, 2.0, 0.5)])
    # 写入按表物理列序（host_id,ts,...,load_15,gpu,bw_read,bw_write,cpu_temp，ALTER 追加列在尾）
    store.write_host([("h1", 1000, 50.0, 1000.0, 100.0, 5.0, 1.0, 2.0,
                       0.5, 0.4, 0.3, 0.2, json.dumps({"0": {"util": 90.0}}),
                       3.0, None, 41.0)])
    rows = store.query_engine("h1", 999, 1002)
    assert len(rows) == 2
    # 新序列（kv_pct/req_running/req_waiting/cache_hit）读回（ts=1000 行 idx 6/7/8/9）
    r0 = [r for r in rows if r[0] == 1000][0]
    assert r0[6] == 42.0 and r0[7] == 1.0 and r0[8] == 0.0
    assert r0[9] == 0.25
    hrows = store.query_host("h1", 999, 1002)
    assert len(hrows) == 1
    # raw 列序：ts,cpu,mem,buff,swap,rx,tx,proc,l1,l5,l15,bw_r,bw_w,temp,gpu（bw/temp 三列插入后 gpu=14）
    assert json.loads(hrows[0][14])["0"]["util"] == 90.0
    # stride 下推
    for ts in range(1000, 1100, 2):
        store.write_host([("h1", ts, 1.0, None, None, None, None, None,
                           None, None, None, None, None, None, None, None)])
    assert len(store.query_host("h1", 1000, 1100, 10)) <= 11
    store.close()


def test_store_events_and_cleanup(tmp_path):
    store = HistoryStore(str(tmp_path / "h.db"))
    store.write_event("h1", 1000.0, "info", "llama_up", "llama 上线")
    evs = store.query_events("h1")
    assert evs[0]["msg"] == "llama 上线"
    store.cleanup(raw_cutoff=2000, agg_cutoff=2000, events_cutoff=2000)
    assert store.query_events("h1") == []
    store.close()


def test_aggregate_minute(tmp_path):
    store = HistoryStore(str(tmp_path / "h.db"))
    m = 1800000000  # 分钟边界
    for i in range(60):
        store.write_engine([("h1", m + i, 10.0 + i, 20.0, 100 + i, None, 3.5 + i, 40.0, 2.0, 1.0, 0.4)])
        store.write_host([("h1", m + i, 50.0, 1000.0 + i, None, 1.0, 1.0,
                           2.0, None, None, None, None, None, 2.0, 4.0, 41.0)])
    store.aggregate_minute("h1", m)
    ll = store.query_engine_1m("h1", m, m + 60)
    assert len(ll) == 1
    # 列序: ts, gen_avg, gen_max, prompt_avg, ctx_max, mtp_avg
    assert abs(ll[0][1] - 39.5) < 0.01   # gen_avg = mean(10..69)
    assert ll[0][2] == 69.0              # gen_max
    assert abs(ll[0][10] - 0.4) < 1e-9     # cache_avg（1m 列序尾 idx 10）
    hh = store.query_host_1m("h1", m, m + 60)
    assert len(hh) == 1
    # 列序: ts, cpu_avg, mem_used_max, swap_used_max, net_rx_sum, net_tx_sum, proc_cpu_avg, gpu, bw_read_max, bw_write_max, cpu_temp_max
    assert hh[0][1] == 50.0              # cpu_avg
    assert hh[0][2] == 1059.0            # mem_used_max
    assert hh[0][3] == 1.0               # swap_used_max
    assert hh[0][4] == 60.0              # net_rx_sum = 60 × 1.0
    assert hh[0][8] == 2.0 and hh[0][9] == 4.0 and hh[0][10] == 41.0  # bw/temp 聚合列
    # 空分钟不产生行
    store.aggregate_minute("h1", m + 60)
    assert len(store.query_engine_1m("h1", m + 60, m + 120)) == 0
    store.close()


def test_1m_query_stride(tmp_path):
    store = HistoryStore(str(tmp_path / "h.db"))
    for i in range(120):
        store.write_host_1m([("h1", 1800000000 + i * 60, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0,
                              None, None, None, None)])
    assert len(store.query_host_1m("h1", 1800000000, 1800007200)) == 120
    assert len(store.query_host_1m("h1", 1800000000, 1800007200, 120)) == 60  # ts%120==0 → 偶数 i
    store.close()


def test_cleanup_cutoff_advances_after_long_uptime(tmp_path, monkeypatch):
    """长进程的保留期清理必须按「现在」重算 cutoff。

    曾经 cutoff 只在 HistoryWriter.__init__ 算一次：进程跑过保留期之后，cutoff
    永远停在「启动时刻 − raw_days」，之后写入的原始行再也删不掉——清理每小时
    执行却什么也不删，原始表只增不减。
    """
    day = 86400
    started = 1_800_000_000
    clock = {"t": float(started)}
    monkeypatch.setattr("backend.history.time.time", lambda: clock["t"])
    store = HistoryStore(str(tmp_path / "h.db"))
    w = HistoryWriter(store, flush_interval=1.0, raw_days=7, agg_days=90, events_days=30)

    clock["t"] = float(started + day)          # 启动后第 1 天写入的原始行
    store.write_engine([("h1", started + day, 1.0, 2.0, 3.0, None, None, None, None, None, None)])
    assert len(store.query_engine("h1", started, started + 2 * day)) == 1

    clock["t"] = float(started + 10 * day)     # 进程跑了 10 天后的例行清理（raw_days=7）
    w._cleanup_due()
    assert len(store.query_engine("h1", started, started + 11 * day)) == 0
    store.close()


def test_writer_flush_and_close(tmp_path):
    store = HistoryStore(str(tmp_path / "h.db"))
    w = HistoryWriter(store, flush_interval=1.0, raw_days=7, agg_days=90, events_days=30)
    now = time.time()
    w.enqueue_engine("h1", now, "gen_speed", 42.0)
    w.enqueue_host("h1", now, "cpu", 55.0)
    w.enqueue_host("h1", now, "gpu_util_0", 90.0)
    w.enqueue_event("h1", {"ts": now, "level": "info", "type": "t", "msg": "m"})
    w.close()  # join + 最终刷盘
    t0, t1 = int(now) - 5, int(now) + 5
    assert len(store.query_engine("h1", t0, t1)) == 1
    hrows = store.query_host("h1", t0, t1)
    assert len(hrows) == 1
    assert json.loads(hrows[0][14])["0"]["util"] == 90.0   # raw gpu 压尾=14
    assert len(store.query_events("h1")) == 1
    store.close()


def test_writer_flush_drives_aggregation(tmp_path):
    """回归：_flush() 必须把本批主机交给 1m 聚合。

    P5b 改名时漏改 _flush 里的局部变量 llama → NameError 被 _run 的 try/except 吞掉：
    插入照常成功（缓冲在 insert 前已 swap 清空，故不重复写），只有 _aggregate_due /
    _cleanup_due 停摆 —— ts_engine 在涨而 ts_engine_1m 恒不变，真机日志每 5s 一条 ERROR。
    因此必须直接调用 _flush()（不经线程），让异常暴露出来。
    """
    store = HistoryStore(str(tmp_path / "h.db"))
    w = HistoryWriter(store, flush_interval=1.0, raw_days=7, agg_days=90, events_days=30)
    seen = []
    w._aggregate_due = lambda hosts: seen.append(set(hosts))
    now = time.time()
    w.enqueue_engine("ha", now, "gen_speed", 10.0)
    w.enqueue_host("hb", now, "cpu", 20.0)
    w._flush()
    assert seen and seen[0] == {"ha", "hb"}
    w.close()
    store.close()
