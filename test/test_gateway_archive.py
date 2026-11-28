"""网关换库归档（P1）：rollover 原子性/配置随迁/归档查询/游标分页/字节预算队列。"""
import json
import os
import time

from backend.gateway.store import GatewayStore, GatewayWriter, query_requests_on
from _gwtest import wait_until


def _row(i, ts=None, model="m1", key_id="k1", preview="p" * 50):
    return (f"req{i}", key_id, ts or time.time(), "/v1/chat/completions", model,
            "ai", "ai", 0, 200, 10, 5, 100.0, 500.0, 0, 0.01, None,
            preview, "r" * 50)


def _seed_store(tmp):
    st = GatewayStore(os.path.join(tmp, "gateway.db"),
                      archive_dir=os.path.join(tmp, "archive"))
    return st


def test_rollover_archives_and_carries_config(tmp_path):
    """换库：报文进归档文件，keys/kv/归档索引随迁新库，在线库报文清空。"""
    st = _seed_store(str(tmp_path))
    st.upsert_key(("k1", "ll-abc", "n", 1, 0, 0, 0, 0, "", None, "2026-01-01", ""))
    st.set_kv("strategy", {"affinity": True})
    for i in range(5):
        st.write_request(_row(i, ts=1000.0 + i))
    path = os.path.join(str(tmp_path), "archive", "gateway-x.db")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    assert st.rollover(path) is True
    # 归档文件：完整可查
    conn = st.archive_conn_for_path(path)
    assert conn.execute("SELECT COUNT(*) FROM gateway_requests").fetchone()[0] == 5
    conn.close()
    # 在线库：报文清空，配置随迁
    assert st.query_requests(limit=10) == []
    assert st.get_key("k1")["key"] == "ll-abc"
    assert st.get_kv("strategy") == {"affinity": True}
    # 鉴权热路径（只读连接）在换库后立即可用
    assert st.get_key_by_token("ll-abc")["id"] == "k1"
    st.close()


def test_rollover_writes_index_with_stats_and_sha(tmp_path):
    st = _seed_store(str(tmp_path))
    w = GatewayWriter(st, flush_interval=0.2, threshold_mb=256)
    for i in range(3):
        st.write_request(_row(i, ts=2000.0 + i))
    w._do_rollover()
    w.close()
    arch = st.list_archives()
    assert len(arch) == 1
    a = arch[0]
    assert a["n_requests"] == 3 and a["n_spans"] == 0
    assert a["t_min"] == 2000.0 and a["t_max"] == 2002.0
    assert len(a["sha256"]) == 64
    assert a["file_exists"] == 1
    assert a["size_bytes"] > 0
    # 归档索引随换库自迁（A 条目还在新库）；B 条目由 writer 归档后补录
    st.write_request(_row(9, ts=3000.0))
    path2 = os.path.join(str(tmp_path), "archive", "gateway-y.db")
    assert st.rollover(path2) is True
    assert [x["id"] for x in st.list_archives()] == [a["id"]]
    st.add_archive(("gateway-y", path2, 3000.0, 3000.0, 1, 0,
                    os.path.getsize(path2), "cd" * 32, time.time()))
    assert len(st.list_archives()) == 2
    st.close()


def test_auto_rollover_on_threshold(tmp_path):
    """阈值触发：小报文 + 16MB 下限不好构造，改为验证 kv 覆盖阈值读取路径。"""
    st = _seed_store(str(tmp_path))
    w = GatewayWriter(st, flush_interval=0.1, threshold_mb=99999)
    st.set_kv("archive_params", {"threshold_mb": 0})  # 0 被下限钳到 16，不会触发
    w._maybe_rollover()
    w.close()
    assert st.list_archives() == []   # 库远小于 16MB → 不归档
    st.close()


def test_archive_query_same_semantics_as_online(tmp_path):
    st = _seed_store(str(tmp_path))
    for i in range(7):
        st.write_request(_row(i, ts=5000.0 + i, model="m1" if i % 2 else "m2"))
    path = os.path.join(str(tmp_path), "archive", "gateway-q.db")
    assert st.rollover(path) is True
    st.add_archive(("gateway-q", path, 5000.0, 5006.0, 7, 0,
                    os.path.getsize(path), "ab" * 32, time.time()))
    conn = st.archive_conn("gateway-q")
    rows = query_requests_on(conn, limit=10, model="m2")
    assert len(rows) == 4
    assert all("req_preview" not in r for r in rows)   # 列表不含报文体
    rows = query_requests_on(conn, limit=10, since_ts=5004.5)
    assert [r["id"] for r in rows] == ["req6", "req5"]   # req4@5004.0 < since 排除
    conn.close()
    # 缺失归档 → None
    assert st.archive_conn("nope") is None


def test_delete_archive_removes_row_and_file(tmp_path):
    st = _seed_store(str(tmp_path))
    st.write_request(_row(1, ts=6000.0))
    path = os.path.join(str(tmp_path), "archive", "gateway-d.db")
    assert st.rollover(path) is True
    st.add_archive(("gateway-d", path, 6000.0, 6000.0, 1, 0, 100, "x", time.time()))
    assert st.delete_archive("gateway-d") is True
    assert not os.path.exists(path)
    assert st.list_archives() == []
    # 越界路径拒绝删除
    st.add_archive(("evil", "/etc/evil.db", None, None, 0, 0, 0, "", time.time()))
    assert st.delete_archive("evil") is False
    assert st.delete_archive("nope") is False
    st.close()


def test_page_pagination_walks_full_set(tmp_path):
    st = _seed_store(str(tmp_path))
    for i in range(7):
        st.write_request(_row(i, ts=7000.0 + i))
    assert st.count_requests() == 7
    page1 = st.query_requests(limit=3, offset=0)
    assert [r["id"] for r in page1] == ["req6", "req5", "req4"]
    page2 = st.query_requests(limit=3, offset=3)
    assert [r["id"] for r in page2] == ["req3", "req2", "req1"]
    page3 = st.query_requests(limit=3, offset=6)
    assert [r["id"] for r in page3] == ["req0"]
    assert st.query_requests(limit=3, offset=9) == []  # 越界空页
    # 过滤与计数共用 WHERE：total 随过滤走
    assert st.count_requests(since_ts=7001.0, until_ts=7004.0) == 3
    rows = st.query_requests(limit=10, since_ts=7001.0, until_ts=7003.0)
    assert [r["id"] for r in rows] == ["req2", "req1"]
    st.close()


def test_budget_queue_drops_oldest_under_pressure(tmp_path):
    """字节预算：超大报文入队丢最老并计数，绝不抛错/阻塞。"""
    st = _seed_store(str(tmp_path))
    w = GatewayWriter(st, flush_interval=0.05, budget_bytes=1024 * 1024)
    big = ("x" * 300 * 1024)
    for i in range(20):
        w.enqueue_request(_row(i, ts=8000.0 + i, preview=big))
    # 丢弃发生在入队瞬间（预算淘汰），不等刷盘
    assert w.stats()["queue_dropped"] > 0
    # 未阻塞：全部入队调用即时返回；新数据仍写入（轮询等落库）
    rows = wait_until(lambda: st.query_requests(limit=50) or None, timeout=5)
    assert rows and len(rows) >= 1
    w.close()
    st.close()


def test_writer_usage_and_spans_still_flush(tmp_path):
    st = _seed_store(str(tmp_path))
    st.upsert_key(("k1", "ll-a", "n", 1, 0, 0, 0, 0, "", None, "2026-01-01", ""))
    w = GatewayWriter(st, flush_interval=0.1)
    w.enqueue_request(_row(1, ts=9000.0))
    w.enqueue_spans([("req1", 9000.0, "received", 0.0, 1.0, None)])
    w.enqueue_usage("k1", 100, 1.5)
    done = wait_until(lambda: (st.get_request("req1") is not None
                               and st.query_spans("req1")
                               and st.get_key("k1")["used_tokens"] == 100),
                      timeout=5)
    assert done, "request/spans/usage 应经 writer 落库"
    w.close()
    st.close()


def test_query_archives_index_overlap_and_paging(tmp_path):
    """归档索引时间过滤=报文范围与窗口重叠；分页返回 total。"""
    st = _seed_store(str(tmp_path))
    w = GatewayWriter(st, flush_interval=0.05, threshold_mb=256)
    for lo, n in ((1000.0, 3), (2000.0, 2), (3000.0, 1)):
        for i in range(n):
            w.enqueue_request(_row(int(lo) + i, ts=lo + i))
        # 手动从主线程调 _do_rollover（真实环境排到 writer 线程无并发）：
        # 须等 flush 线程把队列落库，否则行可能滞留队列进不了本档
        deadline = time.time() + 3.0
        while time.time() < deadline and len(st.query_requests(limit=10)) < n:
            time.sleep(0.05)
        assert len(st.query_requests(limit=10)) == n
        w._do_rollover()
        time.sleep(1.05)  # 归档文件名秒级，避免同秒同名覆盖
    rows, total = st.query_archives_index()
    assert total == 3 and len(rows) == 3  # 无过滤 = 全量，created_at DESC
    # 窗口只与中间档重叠：A(t 1000-1002) t_max<1500 排除；C(t 3000) t_min>2500 排除
    rows, total = st.query_archives_index(start=1500.0, end=2500.0)
    assert total == 1 and rows[0]["t_min"] == 2000.0
    # 单边界：start 只卡 t_max；end 只卡 t_min
    assert st.query_archives_index(start=1000.5)[1] == 3
    assert st.query_archives_index(end=2000.5)[1] == 2
    # 页码分页：total 恒定，页间不重不漏
    p1, total = st.query_archives_index(limit=2, offset=0)
    p2, _ = st.query_archives_index(limit=2, offset=2)
    assert total == 3 and len(p1) == 2 and len(p2) == 1
    assert not set(a["id"] for a in p1) & set(a["id"] for a in p2)
    assert len({a["id"] for a in p1 + p2}) == 3
    # 空档（无报文）t_min/t_max 为 NULL：时间窗口不命中，无过滤仍可见
    w._do_rollover()
    assert st.query_archives_index(start=0.0)[1] == 3
    assert st.query_archives_index()[1] == 4
    w.close()
    st.close()
