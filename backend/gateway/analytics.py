"""网关分析快照（分析页数据源）。

数据流：在线 gateway.db + 全部归档库的 gateway_requests
   → 按（小时, 用户, key, 模型, host）聚合进独立 analytics.db 的 agg 表。
overview 只读 agg，不碰在线库。归档库不可变、扫一遍即完结；
在线库按 ts 水位增量扫。定位为统计护栏，不是计费账本：
水位边界接受微秒级同值误差，宁可少一策不堵在线。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("llmlens.gateway.analytics")

AGG_SCHEMA = """
CREATE TABLE IF NOT EXISTS agg (
  ts_hour    INTEGER NOT NULL,
  username   TEXT NOT NULL DEFAULT '',
  api_key_id TEXT NOT NULL DEFAULT '',
  model      TEXT NOT NULL DEFAULT '',
  host       TEXT NOT NULL DEFAULT '',
  reqs       INTEGER NOT NULL DEFAULT 0,
  ok         INTEGER NOT NULL DEFAULT 0,
  err        INTEGER NOT NULL DEFAULT 0,
  ptok       INTEGER NOT NULL DEFAULT 0,
  ctok       INTEGER NOT NULL DEFAULT 0,
  cost       REAL NOT NULL DEFAULT 0,
  ttft_sum   REAL NOT NULL DEFAULT 0,
  ttft_n     INTEGER NOT NULL DEFAULT 0,
  total_sum  REAL NOT NULL DEFAULT 0,
  total_n    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (ts_hour, username, api_key_id, model, host)
);
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
"""

# 全进程同一时刻只允许一个扫描者；懒刷新触发，绝不进请求热路径
_scan_lock = threading.Lock()

_REFRESH_MIN_INTERVAL = 30.0

_COLS = ("id", "api_key_id", "ts", "req_model", "target_host", "status",
         "prompt_tokens", "completion_tokens", "cost", "ttft_ms", "total_ms")


def _ro(path: str) -> sqlite3.Connection:
    c = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def _open_analytics(path: str) -> sqlite3.Connection:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(AGG_SCHEMA)
    c.commit()
    return c


def _meta_get(conn, k, default=None):
    r = conn.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
    if r is None:
        return default
    try:
        return json.loads(r["v"])
    except ValueError:
        return default


def _meta_set(conn, k, v) -> None:
    conn.execute("INSERT INTO meta(k, v) VALUES(?, ?) "
                 "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                 (k, json.dumps(v)))


def _accumulate(conn, db_path: str, since: float = 0.0,
                default_owner: str = "") -> int:
    """把一个来源库 ts > since 的请求行并入 agg。返回处理行数。

    key 归属：api_key 的 owner_user_id；legacy 空归属或 key 已删（孤儿 id）
    兜底到 default_owner（最早 admin——user 体系上线前是单管理员面板，
    所有 key 均其所建）。无 key 的请求保持空归属。"""
    try:
        src = _ro(db_path)
    except sqlite3.Error:
        log.warning("分析扫描打开来源失败，跳过: %s", db_path)
        return 0
    try:
        owners = {}
        try:
            for r in src.execute("SELECT id, owner_user_id FROM api_keys"):
                owners[r["id"]] = r["owner_user_id"] or ""
        except sqlite3.Error:
            pass
        n = 0
        buf = {}
        for r in src.execute(
                "SELECT %s FROM gateway_requests WHERE ts > ?" % ",".join(_COLS),
                (since,)):
            status = r["status"] or 0
            hour = int(r["ts"] - r["ts"] % 3600)
            kid = r["api_key_id"] or ""
            user = (owners.get(kid) or default_owner) if kid else ""
            k = (hour, user, kid, r["req_model"] or "",
                 r["target_host"] or "")
            d = buf.get(k)
            if d is None:
                d = buf[k] = [0, 0, 0, 0, 0, 0.0, 0.0, 0, 0.0, 0]
            d[0] += 1
            if 200 <= status < 400:
                d[1] += 1
            elif status >= 400:
                d[2] += 1
            d[3] += r["prompt_tokens"] or 0
            d[4] += r["completion_tokens"] or 0
            d[5] += r["cost"] or 0.0
            if r["ttft_ms"] is not None:
                d[6] += r["ttft_ms"]
                d[7] += 1
            if r["total_ms"] is not None:
                d[8] += r["total_ms"]
                d[9] += 1
            n += 1
        conn.executemany(
            "INSERT INTO agg(ts_hour, username, api_key_id, model, host,"
            " reqs, ok, err, ptok, ctok, cost, ttft_sum, ttft_n, total_sum, total_n)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(ts_hour, username, api_key_id, model, host) DO UPDATE SET"
            " reqs = reqs + excluded.reqs, ok = ok + excluded.ok,"
            " err = err + excluded.err, ptok = ptok + excluded.ptok,"
            " ctok = ctok + excluded.ctok, cost = cost + excluded.cost,"
            " ttft_sum = ttft_sum + excluded.ttft_sum, ttft_n = ttft_n + excluded.ttft_n,"
            " total_sum = total_sum + excluded.total_sum, total_n = total_n + excluded.total_n",
            [(h, u, kid, m, ho, d[0], d[1], d[2], d[3], d[4], d[5], d[6], d[7], d[8], d[9])
             for (h, u, kid, m, ho), d in buf.items()])
        conn.commit()
        return n
    finally:
        src.close()


def refresh(store, analytics_path: str, force: bool = False,
            default_owner: str = "") -> dict:
    """增量并入在线库 + 未扫归档。30s 节流（force 跳过）。
    default_owner：legacy/孤儿 key 的兜底归属（见 _accumulate）。"""
    if not _scan_lock.acquire(blocking=False):
        return {"skipped": "busy"}
    try:
        conn = _open_analytics(analytics_path)
        try:
            last = _meta_get(conn, "last_refresh", 0)
            if not force and time.time() - float(last) < _REFRESH_MIN_INTERVAL:
                return {"skipped": "throttled"}
            done = set(_meta_get(conn, "arch_done", []))
            n_arch = 0
            for a in store.list_archives():
                if a["id"] in done or not a.get("file_exists"):
                    continue
                n_arch += _accumulate(conn, a["path"],
                                      default_owner=default_owner)
                done.add(a["id"])
                _meta_set(conn, "arch_done", sorted(done))
            wm = float(_meta_get(conn, "online_wm", 0))
            n_online = 0
            try:
                src = _ro(store.db_path)
                try:
                    row = src.execute(
                        "SELECT COUNT(*) c, MAX(ts) mx FROM gateway_requests "
                        "WHERE ts > ?", (wm,)).fetchone()
                    if row["c"]:
                        # 水位先推进再增量并表：崩溃重启至多丢同一水位行的
                        # 一次计数，统计口径可承受，换的是绝不重复计数
                        _meta_set(conn, "online_wm", row["mx"])
                        conn.commit()
                        n_online = _accumulate(conn, store.db_path, wm,
                                               default_owner=default_owner)
                finally:
                    src.close()
            except sqlite3.Error:
                log.warning("分析扫描在线库失败", exc_info=False)
            _meta_set(conn, "last_refresh", time.time())
            conn.commit()
            return {"online": n_online, "archives": n_arch}
        finally:
            conn.close()
    finally:
        _scan_lock.release()


def overview(analytics_path: str, start: float = None, end: float = None) -> dict:
    """读 agg 出分析页数据：时序 / sankey / topN / 热力。窗口 [start,end) epoch 秒，
    缺省近 30 天——参数形态与观测 stats 同口径。"""
    if not os.path.exists(analytics_path):
        return {"series": [], "sankey": {"nodes": [], "links": []},
                "top": {"models": [], "keys": [], "users": []},
                "heatmap": [], "totals": {}}
    e = float(end or time.time())
    st = float(start or (e - 30 * 86400))
    if st >= e:
        st = e - 3600
    since = int(st - st % 3600)
    until = int(e - e % 3600 + 3600)
    win = "ts_hour >= ? AND ts_hour < ?"
    conn = sqlite3.connect("file:%s?mode=ro" % analytics_path, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        totals = dict(conn.execute(
            "SELECT COALESCE(SUM(reqs),0) reqs, COALESCE(SUM(ok),0) ok,"
            " COALESCE(SUM(err),0) err, COALESCE(SUM(ptok),0) ptok,"
            " COALESCE(SUM(ctok),0) ctok, COALESCE(SUM(cost),0) cost,"
            " COALESCE(SUM(ttft_sum),0) ttft_sum, COALESCE(SUM(ttft_n),0) ttft_n,"
            " COALESCE(SUM(total_sum),0) total_sum, COALESCE(SUM(total_n),0) total_n"
            " FROM agg WHERE %s" % win, (since, until)).fetchone())
        series = []
        for r in conn.execute(
                "SELECT date(ts_hour, 'unixepoch', 'localtime') d,"
                " SUM(reqs) reqs, SUM(ok) ok, SUM(err) err,"
                " SUM(ptok + ctok) tokens, SUM(cost) cost"
                " FROM agg WHERE %s GROUP BY d ORDER BY d" % win, (since, until)):
            series.append(dict(r))
        # sankey：user -> key -> model -> host（限量，取头部链路）
        flows = conn.execute(
            "SELECT username, api_key_id, model, host, SUM(reqs) reqs"
            " FROM agg WHERE %s AND reqs > 0" % win +
            " GROUP BY username, api_key_id, model, host"
            " ORDER BY reqs DESC LIMIT 400", (since, until)).fetchall()
        nodes, links, seen = [], [], set()

        def node(name):
            if name not in seen:
                seen.add(name)
                nodes.append({"name": name})
        for r in flows:
            u = "用户:" + (r["username"] or "(未归属)")
            kid = r["api_key_id"] or "(无key)"
            k = "Key:" + kid[:10]
            m = "模型:" + (r["model"] or "(未知)")
            h = "Host:" + (r["host"] or "(未定)")
            for a, b in ((u, k), (k, m), (m, h)):
                node(a)
                node(b)
                links.append({"source": a, "target": b, "value": r["reqs"]})
        top = {}
        for dim, label in (("model", "models"), ("api_key_id", "keys"),
                           ("username", "users")):
            rows = conn.execute(
                "SELECT %s g, SUM(reqs) reqs, SUM(ptok + ctok) tokens,"
                " SUM(cost) cost FROM agg WHERE %s" % (dim, win) +
                " GROUP BY g ORDER BY reqs DESC LIMIT 10", (since, until)).fetchall()
            top[label] = [dict(r) for r in rows]
        heatmap = []
        for r in conn.execute(
                "SELECT CAST(strftime('%w', ts_hour, 'unixepoch', 'localtime') AS INT) w,"
                " CAST(strftime('%H', ts_hour, 'unixepoch', 'localtime') AS INT) h,"
                " SUM(reqs) reqs FROM agg WHERE ts_hour >= ? AND ts_hour < ?"
                " GROUP BY w, h", (since, until)):
            heatmap.append([r["h"], r["w"], r["reqs"]])
        return {"series": series, "sankey": {"nodes": nodes, "links": links},
                "top": top, "heatmap": heatmap, "totals": totals}
    finally:
        conn.close()
