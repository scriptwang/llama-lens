"""网关数据持久化：SQLite（WAL）独立库 data/gateway.db。

- GatewayStore：SQLite 读写（api_keys + gateway_requests + gateway_spans）。
  单写者（GatewayWriter 线程）+ 读（API 线程，WAL 并发），与 HistoryStore 同模式。
- GatewayWriter：有界内存队列 + 后台线程批量刷盘，不阻塞事件循环。
  高频写（审计/链路/用量累计）走异步队列；管理写（key CRUD）同步。
- 独立库，不与 history.db 共库，避免两 writer 竞争同一写锁（详见 docs/07 §7.5）。
"""
import collections
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("llmlens.gateway.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
  id             TEXT PRIMARY KEY,
  key            TEXT NOT NULL UNIQUE,
  name           TEXT NOT NULL DEFAULT '',
  enabled        INTEGER NOT NULL DEFAULT 1,
  quota_tokens   INTEGER NOT NULL DEFAULT 0,
  quota_cost     REAL NOT NULL DEFAULT 0,
  used_tokens    INTEGER NOT NULL DEFAULT 0,
  used_cost      REAL NOT NULL DEFAULT 0,
  allowed_models TEXT NOT NULL DEFAULT '',
  expires_at     TEXT,
  created_at     TEXT NOT NULL,
  owner_user_id  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS gateway_requests (
  id                TEXT PRIMARY KEY,
  api_key_id        TEXT,
  ts                REAL NOT NULL,
  path              TEXT NOT NULL,
  req_model         TEXT NOT NULL DEFAULT '',
  target_host       TEXT NOT NULL DEFAULT '',
  served_by         TEXT NOT NULL DEFAULT '',
  degraded          INTEGER NOT NULL DEFAULT 0,
  status            INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  ttft_ms           REAL,
  total_ms          REAL,
  retries           INTEGER NOT NULL DEFAULT 0,
  cost              REAL NOT NULL DEFAULT 0,
  error             TEXT,
  req_preview       TEXT,
  resp_preview      TEXT
);
CREATE INDEX IF NOT EXISTS idx_gr_ts   ON gateway_requests(ts);
CREATE INDEX IF NOT EXISTS idx_gr_key  ON gateway_requests(api_key_id);
CREATE INDEX IF NOT EXISTS idx_gr_host ON gateway_requests(target_host);
CREATE TABLE IF NOT EXISTS gateway_spans (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT NOT NULL,
  ts         REAL NOT NULL,
  name       TEXT NOT NULL,
  start_ms   REAL NOT NULL,
  end_ms     REAL NOT NULL,
  meta       TEXT
);
CREATE INDEX IF NOT EXISTS idx_gs_req ON gateway_spans(request_id);
CREATE INDEX IF NOT EXISTS idx_gs_ts  ON gateway_spans(ts);
CREATE TABLE IF NOT EXISTS gateway_monthly (
  username TEXT NOT NULL,
  ym       TEXT NOT NULL,
  tokens   INTEGER NOT NULL DEFAULT 0,
  cost     REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (username, ym)
);
CREATE TABLE IF NOT EXISTS gateway_kv (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gateway_archives (
  id           TEXT PRIMARY KEY,
  path         TEXT NOT NULL,
  t_min        REAL,
  t_max        REAL,
  n_requests   INTEGER NOT NULL DEFAULT 0,
  n_spans      INTEGER NOT NULL DEFAULT 0,
  size_bytes   INTEGER NOT NULL DEFAULT 0,
  sha256       TEXT NOT NULL DEFAULT '',
  created_at   REAL NOT NULL
);
"""

# 列表查询不含报文体（全量后单行可达 MB，列表只回元数据，详情单独取）
_REQ_LIST_COLS = ("id, api_key_id, ts, path, req_model, target_host, served_by,"
                  " degraded, status, prompt_tokens, completion_tokens, ttft_ms,"
                  " total_ms, retries, cost, error")


class GatewayStore:
    """SQLite 网关存储（单写者：GatewayWriter 线程；读：API 线程，WAL 并发）。

    - 鉴权热路径走独立只读连接（_conn_ro，WAL 读者不与写者争 _lock），
      审计刷盘/换库再慢也不阻塞透传鉴权；换库换连接时以 _ro_lock 短暂串行。
    - 换库归档（rollover）：在线库达阈值 → checkpoint 落盘 → rename 成归档文件
      → 建新库并把 api_keys/gateway_kv/gateway_archives 配置态搬过去。
      报文与链路只增不删，归档文件即完整 SQLite（schema 一致、索引照旧）。
    """

    def __init__(self, db_path: str, archive_dir: str = ""):
        d = os.path.dirname(db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._db_path = db_path
        self._archive_dir = archive_dir
        self._conn = self._open_conn(db_path)
        # 只读连接：仅供鉴权热路径（事件循环线程）与归档查询按需另开
        self._ro_lock = threading.Lock()
        self._conn_ro = self._open_conn(db_path, ro=True)
        self._conn.executescript(SCHEMA)
        # 旧库迁移：补内容预览列
        cols = [r[1] for r in self._conn.execute("PRAGMA table_info(gateway_requests)")]
        for col in ("req_preview", "resp_preview"):
            if col not in cols:
                self._conn.execute("ALTER TABLE gateway_requests ADD COLUMN %s TEXT" % col)
        # 旧库迁移：key 归属（P2 用户体系；旧 key 归属空串 = 仅管理员可见）
        kcols = [r[1] for r in self._conn.execute("PRAGMA table_info(api_keys)")]
        if "owner_user_id" not in kcols:
            self._conn.execute("ALTER TABLE api_keys ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT ''")
        self._conn.commit()
        self._lock = threading.Lock()

    @staticmethod
    def _open_conn(path: str, ro: bool = False) -> sqlite3.Connection:
        if ro:
            conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True,
                                   check_same_thread=False)
        else:
            conn = sqlite3.connect(path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.row_factory = sqlite3.Row
        return conn

    def close(self) -> None:
        with self._lock:
            with self._ro_lock:
                try:
                    self._conn_ro.close()
                except Exception:
                    pass
            self._conn.close()

    # ---- KV 配置（路由策略等，DB 优先于 config.yaml）----
    def get_kv(self, key: str, default=None):
        with self._lock:
            row = self._conn.execute("SELECT value FROM gateway_kv WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return row["value"]

    def set_kv(self, key: str, value) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO gateway_kv (key, value) VALUES (?,?)",
                (key, json.dumps(value, ensure_ascii=False)))
            self._conn.commit()

    # ---- 写：管理（同步，低频）----
    def upsert_key(self, row: tuple) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO api_keys (id, key, name, enabled, quota_tokens, quota_cost,"
                " used_tokens, used_cost, allowed_models, expires_at, created_at, owner_user_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
            self._conn.commit()

    def delete_key(self, key_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
            self._conn.commit()

    # ---- 写：高频（由 GatewayWriter 线程调用，持锁）----
    def write_request(self, row: tuple) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO gateway_requests (id, api_key_id, ts, path, req_model,"
                " target_host, served_by, degraded, status, prompt_tokens, completion_tokens,"
                " ttft_ms, total_ms, retries, cost, error, req_preview, resp_preview)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row)
            self._conn.commit()

    def write_spans(self, spans: list) -> None:
        if not spans:
            return
        with self._lock:
            self._conn.executemany(
                "INSERT INTO gateway_spans (request_id, ts, name, start_ms, end_ms, meta)"
                " VALUES (?,?,?,?,?,?)", spans)
            self._conn.commit()

    def add_usage(self, key_id: str, tokens: int, cost: float) -> None:
        """原子自增用量（并发安全，避免读-改-写竞态）。"""
        if not key_id:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE api_keys SET used_tokens = used_tokens + ?, used_cost = used_cost + ?"
                " WHERE id = ?", (int(tokens or 0), float(cost or 0.0), key_id))
            self._conn.commit()

    def bump_monthly(self, username: str, ym: str, tokens: int, cost: float) -> None:
        """按用户月度用量累计（P3 月限额）。owner 为空的 legacy key 不计。"""
        if not username:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO gateway_monthly (username, ym, tokens, cost) VALUES (?,?,?,?)"
                " ON CONFLICT(username, ym) DO UPDATE SET tokens = tokens + ?, cost = cost + ?",
                (username, ym, int(tokens or 0), float(cost or 0.0),
                 int(tokens or 0), float(cost or 0.0)))
            self._conn.commit()

    def monthly_usage(self, ym: str) -> dict:
        """当前月各用户用量（只读连接，数据面 60s 缓存后走这里）。"""
        try:
            with self._ro_lock:
                rows = self._conn_ro.execute(
                    "SELECT username, tokens, cost FROM gateway_monthly WHERE ym = ?",
                    (ym,)).fetchall()
            return {r["username"]: {"tokens": int(r["tokens"] or 0),
                                    "cost": float(r["cost"] or 0.0)} for r in rows}
        except Exception:
            log.exception("月度用量读取失败（按无用量处理，宁松勿断）")
            return {}

    # ---- 读（API 线程，WAL 并发）----
    def get_key_by_token(self, token: str):
        # 鉴权热路径：独立只读连接 + 短锁（仅换库换连接瞬间串行），
        # 审计写/清理/换库持 _lock 再久也不波及透传鉴权。
        with self._ro_lock:
            row = self._conn_ro.execute("SELECT * FROM api_keys WHERE key = ?", (token,)).fetchone()
        return dict(row) if row else None

    def get_key(self, key_id: str):
        with self._lock:
            row = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return dict(row) if row else None

    def list_keys(self) -> list:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM api_keys ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def query_requests(self, limit: int = 50, offset: int = 0,
                       api_key_id: str = None,
                       target_host: str = None, degraded: int = None,
                       model: str = None, status: int = None,
                       since_ts: float = None, until_ts: float = None,
                       with_previews: bool = False, api_key_ids: list = None,
                       client_ip: str = None) -> list:
        with self._lock:
            return query_requests_on(
                self._conn, limit=limit, offset=offset, api_key_id=api_key_id,
                target_host=target_host,
                degraded=degraded, model=model, status=status, since_ts=since_ts,
                until_ts=until_ts,
                with_previews=with_previews, api_key_ids=api_key_ids,
                client_ip=client_ip)

    def count_requests(self, api_key_id: str = None,
                       target_host: str = None, degraded: int = None,
                       model: str = None, status: int = None,
                       since_ts: float = None, until_ts: float = None,
                       api_key_ids: list = None, client_ip: str = None) -> int:
        with self._lock:
            return count_requests_on(
                self._conn, api_key_id=api_key_id, target_host=target_host,
                degraded=degraded, model=model, status=status, since_ts=since_ts,
                until_ts=until_ts, api_key_ids=api_key_ids, client_ip=client_ip)


    def get_request(self, request_id: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM gateway_requests WHERE id = ?", (request_id,)).fetchone()
        return dict(row) if row else None

    def query_spans(self, request_id: str) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM gateway_spans WHERE request_id = ? ORDER BY start_ms",
                (request_id,)).fetchall()
        return [dict(r) for r in rows]

    def topology(self, start=None, end=None, api_key_ids=None) -> dict:
        """链路拓扑汇聚（网关总节点 + 上游主机 + 客户端 IP 节点）。
        主机/IP 取自 route/received span 的 meta（JSON1 抽取，join 走 idx_gs_req）；
        api_key_ids=None=管理员全量，[]=默拒。"""
        if api_key_ids is not None and not api_key_ids:
            return {"gw": {}, "clients": [], "hosts": []}
        rw, rargs = ["1=1"], []
        if start is not None:
            rw.append("ts >= ?")
            rargs.append(float(start))
        if end is not None:
            rw.append("ts < ?")
            rargs.append(float(end))
        keyph = ""
        if api_key_ids is not None:
            rw.append("api_key_id IN (%s)" % ",".join("?" * len(api_key_ids)))
            rargs.extend(api_key_ids)
            keyph = " AND r.api_key_id IN (%s)" % ",".join("?" * len(api_key_ids))
        t0 = float(start) if start is not None else 0.0
        t1 = float(end) if end is not None else 4e18
        base = [t0, t1] + (list(api_key_ids) if api_key_ids is not None else [])
        with self._lock:
            gw = self._conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(status >= 400), 0) AS err,"
                " AVG(total_ms) AS avg_ms, AVG(ttft_ms) AS avg_ttft"
                " FROM gateway_requests WHERE " + " AND ".join(rw), rargs).fetchone()
            q = ("SELECT json_extract(s.meta, ?) AS k, COUNT(*) AS n,"
                 " COALESCE(SUM(r.status >= 400), 0) AS err,"
                 " COALESCE(SUM(r.degraded), 0) AS deg, AVG(r.total_ms) AS avg_ms"
                 " FROM gateway_spans s JOIN gateway_requests r ON r.id = s.request_id"
                 " WHERE s.name = ? AND s.ts >= ? AND s.ts < ?" + keyph +
                 " GROUP BY k ORDER BY n DESC LIMIT 12")

            def agg(name, path):
                return [{"id": r["k"], "n": r["n"], "err": r["err"],
                         "deg": r["deg"], "avg_ms": r["avg_ms"]}
                        for r in self._conn.execute(q, [path, name] + base).fetchall()
                        if r["k"]]
            clients = agg("received", "$.ip")
            hosts = agg("route", "$.host")
        return {"gw": {"n": gw["n"], "err": gw["err"],
                       "avg_ms": gw["avg_ms"], "avg_ttft": gw["avg_ttft"]},
                "clients": clients, "hosts": hosts}

    def query_stats(self, group_by: str = "key", since_ts: float = None,
                    until_ts: float = None, api_key_id: str = None,
                    api_key_ids: list = None) -> list:
        """成本/用量聚合：按 key / model / day 分组（docs/07 §7.5 成本聚合）；
        since/until 给定则按 [since, until) 精确区间。"""
        if group_by == "key":
            gcol, glabel = "COALESCE(api_key_id, '')", "api_key_id"
        elif group_by == "model":
            gcol, glabel = "COALESCE(req_model, '')", "req_model"
        else:
            gcol, glabel = "CAST(ts / 86400 AS INTEGER)", "day"
        sql = (f"SELECT {gcol} AS g, COUNT(*) AS requests,"
               " SUM(prompt_tokens + completion_tokens) AS tokens,"
               " SUM(cost) AS cost,"
               " SUM(CASE WHEN degraded = 1 THEN 1 ELSE 0 END) AS degraded,"
               " SUM(CASE WHEN status >= 400 OR status = 0 THEN 1 ELSE 0 END) AS errors"
               " FROM gateway_requests")
        conds, args = [], []
        if since_ts is not None:
            conds.append("ts >= ?")
            args.append(float(since_ts))
        if until_ts is not None:
            conds.append("ts < ?")
            args.append(float(until_ts))
        if api_key_id:
            conds.append("api_key_id = ?")
            args.append(api_key_id)
        if api_key_ids is not None:
            if not api_key_ids:
                return []
            conds.append("api_key_id IN (%s)" % ",".join("?" * len(api_key_ids)))
            args.extend(api_key_ids)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += f" GROUP BY {gcol} ORDER BY cost DESC, requests DESC LIMIT 200"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            item = {
                "group": r["g"],
                "requests": r["requests"] or 0,
                "tokens": int(r["tokens"] or 0),
                "cost": float(r["cost"] or 0),
                "degraded": r["degraded"] or 0,
                "errors": r["errors"] or 0,
            }
            if group_by == "day":
                item["day"] = time.strftime("%Y-%m-%d", time.gmtime(r["g"] * 86400))
            out.append(item)
        return out

    def cleanup(self, req_cutoff: float, span_cutoff: float) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM gateway_requests WHERE ts < ?", (req_cutoff,))
            self._conn.execute("DELETE FROM gateway_spans WHERE ts < ?", (span_cutoff,))
            self._conn.commit()
            # SQLite 删除后文件不自动缩小：库较大时压缩（失败不影响主链路）
            try:
                if os.path.getsize(self._db_path) > 50 * 1024 * 1024:
                    self._conn.execute("VACUUM")
            except Exception:
                pass

    def db_size_mb(self) -> float:
        try:
            return round(os.path.getsize(self._db_path) / 1048576.0, 1)
        except OSError:
            return 0.0

    @property
    def db_path(self) -> str:
        return self._db_path

    @property
    def archive_dir(self) -> str:
        return self._archive_dir

    # ---- 换库归档（由 GatewayWriter 线程/手动触发，非请求路径）----
    def rollover(self, archive_path: str) -> bool:
        """整库换出：checkpoint 落盘 → 关连接 → rename → 建新库并搬配置态。

        rename 原子；api_keys/gateway_kv/gateway_archives 是配置态，必须随迁；
        报文与链路留在归档文件（完整 SQLite，索引照旧，只读查询）。
        全程持 _lock（阻塞管理 API 读写毫秒级）；鉴权走 _conn_ro，换连接瞬间串行。
        """
        with self._lock:
            old_path = self._db_path
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._conn.commit()
            except Exception:
                log.exception("rollover checkpoint 失败，放弃换库")
                return False
            with self._ro_lock:
                try:
                    self._conn_ro.close()
                except Exception:
                    pass
                self._conn.close()
                try:
                    os.makedirs(os.path.dirname(archive_path) or ".", exist_ok=True)
                    os.rename(old_path, archive_path)
                    # checkpoint(TRUNCATE)+干净关连接后 -wal/-shm 应已消失；
                    # 若残留（异常路径），随主文件一起改名进归档，不污染新库。
                    for suffix in ("-wal", "-shm"):
                        if os.path.exists(old_path + suffix):
                            os.rename(old_path + suffix, archive_path + suffix)
                except OSError:
                    log.exception("rollover rename 失败，尝试原地重开旧库")
                    self._conn = self._open_conn(old_path)
                    self._conn_ro = self._open_conn(old_path, ro=True)
                    return False
                self._db_path = old_path
                self._conn = self._open_conn(old_path)
                self._conn_ro = self._open_conn(old_path, ro=True)
            try:
                self._conn.executescript(SCHEMA)
                self._conn.commit()
                # 配置态随迁（从归档文件读，只读连接）
                src = sqlite3.connect("file:%s?mode=ro" % archive_path, uri=True)
                try:
                    for table in ("api_keys", "gateway_kv", "gateway_archives"):
                        rows = src.execute("SELECT * FROM %s" % table).fetchall()
                        if not rows:
                            continue
                        cols = [d[0] for d in src.execute("SELECT * FROM %s LIMIT 1" % table).description]
                        ph = ",".join("?" * len(cols))
                        self._conn.execute("DELETE FROM %s" % table)
                        self._conn.executemany(
                            "INSERT INTO %s (%s) VALUES (%s)" % (table, ",".join(cols), ph),
                            [tuple(r) for r in rows])
                    self._conn.commit()
                finally:
                    src.close()
                return True
            except Exception:
                log.exception("rollover 新库初始化/配置迁移失败（归档文件完好，重启可自愈）")
                return False

    def add_archive(self, row: tuple) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO gateway_archives (id, path, t_min, t_max,"
                " n_requests, n_spans, size_bytes, sha256, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)", row)
            self._conn.commit()

    def list_archives(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM gateway_archives ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["file_exists"] = int(os.path.exists(d["path"]))
            except OSError:
                d["file_exists"] = 0
            out.append(d)
        return out

    def query_archives_index(self, start=None, end=None, limit=50, offset=0):
        """归档索引分页查询。时间过滤=报文时间范围与 [start,end] 重叠
        （t_max>=start 且 t_min<=end）——查「10 月的报文」必须命中含 10 月的档，
        哪怕该档还含 11 月数据。返回 (rows, total)。"""
        cond, args = [], []
        if start is not None:
            cond.append("t_max >= ?")
            args.append(float(start))
        if end is not None:
            cond.append("t_min <= ?")
            args.append(float(end))
        w = (" WHERE " + " AND ".join(cond)) if cond else ""
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) FROM gateway_archives" + w, args).fetchone()[0]
            rows = self._conn.execute(
                "SELECT * FROM gateway_archives" + w +
                " ORDER BY created_at DESC LIMIT ? OFFSET ?",
                args + [int(limit), int(offset)]).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["file_exists"] = int(os.path.exists(d["path"]))
            except OSError:
                d["file_exists"] = 0
            out.append(d)
        return out, total

    def get_archive(self, archive_id: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM gateway_archives WHERE id = ?", (archive_id,)).fetchone()
        return dict(row) if row else None

    def delete_archive(self, archive_id: str) -> bool:
        """删档：仅限归档目录内路径（防索引被改成任意路径）。永久保留的删只能人给。"""
        row = self.get_archive(archive_id)
        if not row:
            return False
        path = row["path"]
        base = self._archive_dir or os.path.dirname(path)
        try:
            if os.path.commonpath([os.path.abspath(path), os.path.abspath(base)]) != os.path.abspath(base):
                log.warning("删档路径越出归档目录，拒绝: %s", path)
                return False
        except ValueError:
            return False
        with self._lock:
            self._conn.execute("DELETE FROM gateway_archives WHERE id = ?", (archive_id,))
            self._conn.commit()
        try:
            os.remove(path)
            for suffix in ("-wal", "-shm"):
                if os.path.exists(path + suffix):
                    os.remove(path + suffix)
        except OSError:
            log.exception("归档文件删除失败（索引已移除）: %s", path)
        return True

    @staticmethod
    def archive_conn_for_path(path: str):
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def archive_conn(self, archive_id: str):
        """归档只读连接（LRU 缓存 3 个，一次只查一档由 API 层保证）。"""
        row = self.get_archive(archive_id)
        if not row or not os.path.exists(row["path"]):
            return None
        conn = sqlite3.connect("file:%s?mode=ro" % row["path"], uri=True,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn


def _req_where(api_key_id: str = None, target_host: str = None,
               degraded: int = None, model: str = None, status: int = None,
               since_ts: float = None, until_ts: float = None,
               api_key_ids: list = None, client_ip: str = None):
    """审计过滤 WHERE 共用（在线/归档、列表/计数同一份）。
    返回 (条件列表, 参数, 可能有行)；api_key_ids=[] → 可能有行=False（默拒）。"""
    cond = ["1=1"]
    args = []
    if api_key_id:
        cond.append("api_key_id = ?")
        args.append(api_key_id)
    if api_key_ids is not None:
        # 普通用户只见自己 key 的审计；空列表 = 什么都看不见（默拒，不能省成不过滤）
        if not api_key_ids:
            return cond, args, False
        cond.append("api_key_id IN (%s)" % ",".join("?" * len(api_key_ids)))
        args.extend(api_key_ids)
    if target_host:
        cond.append("target_host = ?")
        args.append(target_host)
    if model:
        cond.append("req_model LIKE ?")
        args.append("%" + model + "%")
    if status is not None:
        s = int(status)
        if s == 200:
            cond.append("status >= 200 AND status < 300")
        elif s == 500:
            cond.append("status >= 500")
        else:
            cond.append("status = ?")
            args.append(s)
    if since_ts is not None:
        cond.append("ts >= ?")
        args.append(float(since_ts))
    if until_ts is not None:
        cond.append("ts < ?")
        args.append(float(until_ts))
    if degraded is not None:
        cond.append("degraded = ?")
        args.append(degraded)
    if client_ip:
        # 拓扑联动：按来源 IP 过滤。ip 存在 received span 的 meta（JSON1 抽取）；
        # 相关子查询走 idx_gs_req，作用于已按时间带收窄的行集，成本可控。
        cond.append("EXISTS (SELECT 1 FROM gateway_spans s"
                    " WHERE s.request_id = gateway_requests.id"
                    " AND s.name = 'received'"
                    " AND json_extract(s.meta, '$.ip') = ?)")
        args.append(client_ip)
    return cond, args, True


def query_requests_on(conn, limit: int = 50, offset: int = 0,
                      api_key_id: str = None,
                      target_host: str = None, degraded: int = None,
                      model: str = None, status: int = None,
                      since_ts: float = None, until_ts: float = None,
                      with_previews: bool = False, api_key_ids: list = None,
                      client_ip: str = None) -> list:
    """页码分页（LIMIT/OFFSET，ts,id 倒序），列表默认不含报文体；
    conn 可为在线库或归档只读连接——同一份过滤/分页语义。"""
    cond, args, any_rows = _req_where(
        api_key_id=api_key_id, target_host=target_host, degraded=degraded,
        model=model, status=status, since_ts=since_ts, until_ts=until_ts,
        api_key_ids=api_key_ids, client_ip=client_ip)
    if not any_rows:
        return []
    sql = "SELECT %s%s FROM gateway_requests WHERE %s" % (
        _REQ_LIST_COLS, ", req_preview, resp_preview" if with_previews else "",
        " AND ".join(cond))
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    sql += " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def count_requests_on(conn, api_key_id: str = None,
                      target_host: str = None, degraded: int = None,
                      model: str = None, status: int = None,
                      since_ts: float = None, until_ts: float = None,
                      api_key_ids: list = None, client_ip: str = None) -> int:
    cond, args, any_rows = _req_where(
        api_key_id=api_key_id, target_host=target_host, degraded=degraded,
        model=model, status=status, since_ts=since_ts, until_ts=until_ts,
        api_key_ids=api_key_ids, client_ip=client_ip)
    if not any_rows:
        return 0
    return conn.execute(
        "SELECT COUNT(*) FROM gateway_requests WHERE %s" % " AND ".join(cond),
        args).fetchone()[0]


def query_spans_on(conn, request_id: str) -> list:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM gateway_spans WHERE request_id = ? ORDER BY start_ms",
        (request_id,)).fetchall()]


def get_request_on(conn, request_id: str):
    row = conn.execute("SELECT * FROM gateway_requests WHERE id = ?",
                       (request_id,)).fetchone()
    return dict(row) if row else None



class _BudgetQueue:
    """按字节预算的有界队列：超预算丢最老条目并计数。

    全量报文后单条可到 MB 级，条数上限锁不住内存；
    预算锁死旁路上界，突发流量下丢审计、绝不阻塞透传。"""

    def __init__(self, budget_bytes: int):
        self._items = collections.deque()
        self._bytes = 0
        self._budget = max(1024 * 1024, int(budget_bytes))
        self._dropped = 0
        self._cond = threading.Condition()

    def put(self, item, nbytes: int) -> None:
        with self._cond:
            while self._items and self._bytes + nbytes > self._budget:
                _old, old_n = self._items.popleft()
                self._bytes -= old_n
                self._dropped += 1
            self._items.append((item, nbytes))
            self._bytes += nbytes
            self._cond.notify()

    def drain(self, timeout: float, max_items: int = 1000):
        """取一批（None 哨兵透传，由调用方识别停机）。"""
        with self._cond:
            if not self._items:
                self._cond.wait(timeout)
            batch = []
            while self._items and len(batch) < max_items:
                item, nbytes = self._items.popleft()
                self._bytes -= nbytes
                batch.append(item)
                if item is None:
                    break
            return batch

    @property
    def dropped(self) -> int:
        return self._dropped

    @property
    def pending(self) -> int:
        with self._cond:
            return len(self._items)


class GatewayWriter:
    """有界内存队列 + 后台线程批量刷盘（复用 HistoryWriter 模式），不阻塞事件循环。

    - 队列按字节预算（_BudgetQueue）：超预算丢最老审计条目并计数，状态页可见。
    - 换库归档：在线库达阈值（gateway_kv.archive_params 优先于 config）→
      本地换出归档文件 + 校验（sha256/统计）+ 写归档索引。全在 writer 线程。
    - 保留期清理默认关闭（audit/trace_days=0 永久保留）；>0 才启用。
    """

    def __init__(self, store: GatewayStore, flush_interval: float = 2.0,
                 budget_bytes: int = 64 * 1024 * 1024,
                 audit_days: int = 0, trace_days: int = 0,
                 threshold_mb: int = 256, images=None):
        self._store = store
        self._flush_interval = flush_interval
        self._q = _BudgetQueue(budget_bytes)
        self._stop = threading.Event()
        self._audit_days = int(audit_days or 0)
        self._trace_days = int(trace_days or 0)
        self._threshold_mb = max(16, int(threshold_mb or 256))
        self._last_cleanup = 0.0
        self._last_rollover = 0.0
        self._force_rollover = False
        self._images = images     # gateway.images.ImageStore | None：图片只存压缩缩略
        self._thread = threading.Thread(target=self._run, name="gateway-writer", daemon=True)
        self._thread.start()

    @staticmethod
    def _req_size(row) -> int:
        if not isinstance(row, tuple):
            return 64
        return sum(len(f) for f in row if isinstance(f, str)) + 64

    def enqueue_request(self, row: tuple) -> None:
        self._q.put(("request", row), self._req_size(row))

    def enqueue_spans(self, spans: list) -> None:
        if spans:
            self._q.put(("spans", spans),
                        sum(len(f) for s in spans for f in s
                            if isinstance(f, str)) + 64)

    def enqueue_usage(self, key_id: str, tokens: int, cost: float, owner: str = "") -> None:
        self._q.put(("usage", (key_id, tokens, cost, owner or "")), 96)

    def enqueue_image(self, sha: str, mime: str, raw: bytes, ts: float) -> None:
        """审计图片：原图字节入队（预算队列限总量），writer 线程压缩入库——
        绝不存原图，只存 ≤320px JPEG 缩略（sha 去重，重发不重存）。"""
        if self._images is None or not raw:
            return
        self._q.put(("image", (sha, mime, raw, ts)), len(raw) + 64)

    def force_rollover(self) -> None:
        """手动换库（API 触发）：下一轮循环立即检查阈值（跳过间隔限制）。"""
        self._force_rollover = True

    def stats(self) -> dict:
        return {"queue_pending": self._q.pending, "queue_dropped": self._q.dropped,
                "db_size_mb": self._store.db_size_mb()}

    def _maybe_cleanup(self) -> None:
        """保留期清理（默认关闭）：启动后首次 + 每 24h（docs/07 §7.4/§12）。"""
        now = time.time()
        if now - self._last_cleanup < 86400:
            return
        self._last_cleanup = now
        if self._audit_days > 0 or self._trace_days > 0:
            try:
                self._store.cleanup(
                    now - self._audit_days * 86400 if self._audit_days > 0 else 0,
                    now - self._trace_days * 86400 if self._trace_days > 0 else 0)
                log.info("网关保留期清理完成（审计 %dd / 链路 %dd）",
                         self._audit_days, self._trace_days)
            except Exception:
                log.exception("网关保留期清理失败")

    def _maybe_rollover(self) -> None:
        now = time.time()
        forced, self._force_rollover = self._force_rollover, False
        if not forced and now - self._last_rollover < 60:
            return
        threshold = self._threshold_mb
        try:
            kv = self._store.get_kv("archive_params")
            if isinstance(kv, dict) and kv.get("threshold_mb"):
                threshold = max(16, int(kv["threshold_mb"]))
        except Exception:
            pass
        if not forced and self._store.db_size_mb() < threshold:
            return
        self._last_rollover = now
        self._do_rollover()

    def _do_rollover(self) -> None:
        d = self._store.archive_dir
        if not d:
            log.warning("未配置归档目录，跳过换库")
            return
        try:
            os.makedirs(d, exist_ok=True)
            name = "gateway-%s.db" % time.strftime("%Y%m%d-%H%M%S")
            path = os.path.join(d, name)
            if not self._store.rollover(path):
                return
            # 校验与统计（sha 分块读，不整档进内存）
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for blk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                    h.update(blk)
            conn = self._store.archive_conn_for_path(path)
            try:
                n_req, t_min, t_max = conn.execute(
                    "SELECT COUNT(*), MIN(ts), MAX(ts) FROM gateway_requests").fetchone()
                n_span = conn.execute("SELECT COUNT(*) FROM gateway_spans").fetchone()[0]
            finally:
                conn.close()
            self._store.add_archive((
                name[:-3], path, t_min, t_max, int(n_req or 0), int(n_span or 0),
                os.path.getsize(path), h.hexdigest(), time.time()))
            log.info("换库归档完成: %s（请求 %d / 链路 %d / %.1fMB）",
                     name, n_req or 0, n_span or 0, os.path.getsize(path) / 1048576.0)
        except Exception:
            log.exception("换库归档失败")

    def _run(self) -> None:
        self._maybe_cleanup()
        while not self._stop.is_set():
            batch = self._q.drain(self._flush_interval)
            real = [b for b in batch if b is not None]
            if real:
                self._flush(real)
            self._maybe_cleanup()
            self._maybe_rollover()

    def _flush(self, batch: list) -> None:
        for kind, payload in batch:
            try:
                if kind == "request":
                    self._store.write_request(payload)
                elif kind == "spans":
                    self._store.write_spans(payload)
                elif kind == "usage":
                    key_id, tokens, cost, owner = payload
                    self._store.add_usage(key_id, tokens, cost)
                    if owner:
                        self._store.bump_monthly(owner, time.strftime("%Y-%m"),
                                                 tokens, cost)
                elif kind == "image":
                    sha, mime, raw, ts = payload
                    self._images.save_thumb(sha, mime, raw, ts)
            except Exception:
                log.exception("gateway writer 刷盘失败")

    def close(self) -> None:
        self._stop.set()
        self._q.put(None, 1)   # 哨兵唤醒阻塞中的 drain
        self._thread.join(timeout=5)
