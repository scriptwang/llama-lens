"""P5b：历史库表名迁移（ts_llama → ts_engine）。

RENAME 只改元数据不复制行；迁移必须发生在 executescript(SCHEMA) 之前，
否则 SCHEMA 先建出空的新表，旧数据会被留在旧表里（静默丢历史）。
"""
import sqlite3
import time

from backend.history import HistoryStore, HistoryWriter


def _tables(store):
    return {r[0] for r in store._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _make_old_db(path):
    """构造改名前的历史库（无 accept_length / accept_avg 列）。"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ts_llama (host_id TEXT NOT NULL, ts INTEGER NOT NULL, "
                 "gen_speed REAL, prompt_speed REAL, ctx_used REAL, mtp_acceptance REAL, "
                 "PRIMARY KEY (host_id, ts))")
    conn.execute("INSERT INTO ts_llama VALUES ('h1', 1000, 40.0, 120.0, 500.0, 0.85)")
    conn.execute("CREATE TABLE ts_llama_1m (host_id TEXT NOT NULL, ts INTEGER NOT NULL, "
                 "gen_avg REAL, gen_max REAL, prompt_avg REAL, ctx_max REAL, mtp_avg REAL, "
                 "PRIMARY KEY (host_id, ts))")
    conn.execute("INSERT INTO ts_llama_1m VALUES ('h1', 960, 40.0, 44.0, 120.0, 500.0, 0.85)")
    conn.commit()
    conn.close()


def test_old_tables_renamed_with_data(tmp_path):
    db = str(tmp_path / "old.db")
    _make_old_db(db)
    store = HistoryStore(db)
    names = _tables(store)
    assert "ts_engine" in names and "ts_engine_1m" in names
    assert "ts_llama" not in names and "ts_llama_1m" not in names
    rows = store.query_engine("h1", 0, 2000)
    assert len(rows) == 1 and rows[0][1] == 40.0          # 数据未丢
    assert store.query_engine_1m("h1", 0, 2000)[0][1] == 40.0
    store.close()


def test_renamed_db_still_gets_new_columns(tmp_path):
    """改名与旧列迁移共存：改名后仍应 ALTER 追加 accept_length / accept_avg。"""
    db = str(tmp_path / "old2.db")
    _make_old_db(db)
    store = HistoryStore(db)
    cols = [r[1] for r in store._conn.execute("PRAGMA table_info(ts_engine)")]
    assert "accept_length" in cols
    cols1m = [r[1] for r in store._conn.execute("PRAGMA table_info(ts_engine_1m)")]
    assert "accept_avg" in cols1m
    store.close()


def test_reopen_is_idempotent(tmp_path):
    db = str(tmp_path / "new.db")
    HistoryStore(db).close()
    store = HistoryStore(db)
    names = _tables(store)
    assert "ts_engine" in names and "ts_llama" not in names
    store.close()


def test_writer_flush_targets_engine_table(tmp_path):
    """writer 刷盘必须写进改名后的 ts_engine。

    时间戳必须用当前时间：_flush() 末尾会跑保留期清理，raw_days 之前的行会被删除。
    原先用 1000.4（1970 年）也能"通过"，是因为 _flush 里一处 NameError 在 insert 之后、
    _cleanup_due 之前中断了执行 —— 修复 NameError 后清理正常执行，假时间戳行被按策略清掉。
    """
    store = HistoryStore(str(tmp_path / "w.db"))
    w = HistoryWriter(store, flush_interval=1.0, raw_days=7, agg_days=90, events_days=30)
    now = time.time()
    w.enqueue_engine("h1", now, "gen_speed", 42.0)
    w.close()                                            # stop + join + 最终刷盘
    rows = store.query_engine("h1", int(now) - 5, int(now) + 5)
    assert len(rows) == 1 and rows[0][1] == 42.0
    store.close()
