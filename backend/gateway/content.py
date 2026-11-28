"""网关内容分析快照（分析页「内容分析」数据源）。

数据流：在线 gateway.db + 全部归档库的 gateway_requests 报文体
   → 解析出对话文本（请求=user 消息；响应=SSE/JSON 的 assistant 文本）
   → jieba 分词清洗 → content.db 的 toks 表（每请求一行，词频词列）。
查询侧按 用户/Key/时间/side 过滤 toks，聚合出词频 TopN 与共现关系对。
定位是内容概览：system/developer/tool 消息不计入（系统提示词非用户内容）；
每侧报文截前 16KB（全量报文单行可达 MB，词频统计不需要尾部）。
扫描沿用分析快照的水位模式：在线 ts 水位增量、归档扫一遍完结、每轮行数预算。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import Counter

log = logging.getLogger("llmlens.gateway.content")

CONTENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS toks (
  req_id      TEXT PRIMARY KEY,
  ts          REAL NOT NULL,
  api_key_id  TEXT NOT NULL DEFAULT '',
  req_terms   TEXT NOT NULL DEFAULT '',
  resp_terms  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS toks_ts ON toks(ts);
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
"""

_scan_lock = threading.Lock()
_REFRESH_MIN_INTERVAL = 30.0
_SIDE_CHAR_LIMIT = 16384          # 每侧报文参与分词的字符上限
_TERMS_KEEP = 400                 # 每请求每侧保留的高频词数（截断尾部）

# 中英通用停用词：功能词进词频榜只会挤掉真话题
_STOP = frozenset("""
的 了 和 是 在 我 有 就 不 人 都 一 一个 上 也 很 到 说 要 去 你 会 着 没有 看 好 自己 这 那
我们 你们 他们 如果 但是 因为 所以 还有 可以 什么 怎么 如何 这个 那个 这些 那些 与 及 或 等
把 被 让 给 对 从 向 为 以 之 其 并 很 再 又 才 已 已经 正在 可能 应该 需要 进行 通过 使用
方面 一下 现在 时候 问题 情况 认为 感觉 觉得 知道 想 帮 请 谢谢 你好 嗨 呃 嗯 啊 吧 呢 吗 呀
a an the and or to of in is are was were be been being for with on at by as it this that you i
he she they we it my your their our his her not no yes do does did have has had will would can
could should may might must about into over under than then so if but because while that what
how all any some such than too very just also here there please
""".split())

_token_re = re.compile(r"[A-Za-z0-9_\-\.]+|[\u4e00-\u9fff]+")
_pure_num_re = re.compile(r"^[0-9_\-\.]+$")


def _ro(path: str) -> sqlite3.Connection:
    c = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def _open_content(path: str) -> sqlite3.Connection:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(CONTENT_SCHEMA)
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


# ---- 报文解析：只取对话内容，不取系统提示词 ----

def _req_user_text(payload: str) -> str:
    """OpenAI 请求 JSON → user 消息文本（system/developer/tool 不计入）。
    content 可为字符串或 parts 数组。解析失败退回空（宁可缺一条不污染统计）。"""
    try:
        d = json.loads(payload)
    except (ValueError, TypeError):
        # 新口径 req_preview 本身就是本轮用户消息纯文本 → 直接就是 user 文本
        return payload[:_SIDE_CHAR_LIMIT]
    msgs = d.get("messages")
    if not isinstance(msgs, list):
        return ""
    out = []
    for m in msgs:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    out.append(p["text"])
    return "\n".join(out)[:_SIDE_CHAR_LIMIT]


def _resp_text(body: str) -> str:
    """响应报文 → assistant 文本。SSE（data: chunk）与非流 JSON 两种形态。"""
    if not body:
        return ""
    if body.lstrip().startswith(":") or "\ndata: " in body[:200] or body.startswith("data: "):
        out = []
        for line in body.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                d = json.loads(data)
            except ValueError:
                continue
            for ch in d.get("choices") or []:
                m = ch.get("delta") or ch.get("message") or {}
                c = m.get("content")
                if isinstance(c, str):
                    out.append(c)
        return "".join(out)[:_SIDE_CHAR_LIMIT]
    try:
        d = json.loads(body)
        # 网关重组后的内容形态（{"content":…}）优先；旧行仍是完整报文
        if isinstance(d, dict) and isinstance(d.get("content"), str) and d["content"]:
            return d["content"][:_SIDE_CHAR_LIMIT]
        c = ((d.get("choices") or [{}])[0].get("message") or {}).get("content")
        return (c if isinstance(c, str) else "")[:_SIDE_CHAR_LIMIT]
    except (ValueError, TypeError, IndexError):
        return ""


def _tokenize(text: str) -> Counter:
    """jieba 分词 + 清洗：英文小写、去 1 字词/纯数字/停用词。"""
    if not text:
        return Counter()
    import jieba
    cnt = Counter()
    for tok in jieba.cut(text, cut_all=False):
        t = tok.strip().lower()
        if len(t) < 2 or _pure_num_re.match(t) or t in _STOP:
            continue
        cnt[t] += 1
    return cnt


def _terms_blob(cnt: Counter) -> str:
    """词频表 → 保留高频前 N（词与次数编码成 w:count，控表体积）。"""
    return " ".join("%s:%d" % (w, n) for w, n in cnt.most_common(_TERMS_KEEP))


def _parse_blob(blob: str):
    """w:count 串 → (频次 Counter, 词集)。"""
    cnt = {}
    for piece in blob.split():
        w, _, n = piece.rpartition(":")
        if w:
            try:
                cnt[w] = int(n)
            except ValueError:
                continue
    return cnt


def _accumulate_content(conn, db_path: str, since: float = 0.0, budget: int = 0) -> int:
    """扫一个来源库 ts > since 的报文行，分词入 toks。budget=每轮行数上限（0 不限）。"""
    try:
        src = _ro(db_path)
    except sqlite3.Error:
        log.warning("内容扫描打开来源失败，跳过: %s", db_path)
        return 0
    n = 0
    try:
        sql = ("SELECT id, ts, api_key_id, req_preview, resp_preview "
               "FROM gateway_requests WHERE ts > ? ORDER BY ts")
        if budget:
            sql += " LIMIT ?"
            args = (since, budget)
        else:
            args = (since,)
        for r in src.execute(sql, args):
            rq = _tokenize(_req_user_text(r["req_preview"] or ""))
            rp = _tokenize(_resp_text(r["resp_preview"] or ""))
            if not rq and not rp:
                # 无对话内容（401/429 拒绝行等）也落空行：水位认账，避免反复空扫
                rq = rp = Counter()
            conn.execute(
                "INSERT OR REPLACE INTO toks(req_id, ts, api_key_id, req_terms, resp_terms)"
                " VALUES(?,?,?,?,?)",
                (r["id"], r["ts"], r["api_key_id"] or "", _terms_blob(rq), _terms_blob(rp)))
            n += 1
        conn.commit()
        return n
    finally:
        src.close()


def refresh(store, content_path: str, force: bool = False, budget: int = 2000) -> dict:
    """增量并入在线库 + 未扫归档（同分析快照的水位/完结语义）。"""
    if not _scan_lock.acquire(blocking=False):
        return {"skipped": "busy"}
    try:
        conn = _open_content(content_path)
        try:
            last = _meta_get(conn, "last_refresh", 0)
            if not force and time.time() - float(last) < _REFRESH_MIN_INTERVAL:
                return {"skipped": "throttled"}
            done = set(_meta_get(conn, "arch_done", []))
            n_arch = 0
            for a in store.list_archives():
                if a["id"] in done or not a.get("file_exists"):
                    continue
                n_arch += _accumulate_content(conn, a["path"])
                done.add(a["id"])
                _meta_set(conn, "arch_done", sorted(done))
            wm = float(_meta_get(conn, "tok_wm", 0))
            n_online = 0
            try:
                src = _ro(store.db_path)
                try:
                    row = src.execute(
                        "SELECT MAX(ts) mx FROM gateway_requests WHERE ts > ?",
                        (wm,)).fetchone()
                    if row["mx"] is not None:
                        # 水位先推进再入表（与分析快照同口径）：崩溃至多漏一轮，绝不重计
                        _meta_set(conn, "tok_wm", row["mx"])
                        conn.commit()
                        n_online = _accumulate_content(conn, store.db_path, wm, budget)
                finally:
                    src.close()
            except sqlite3.Error:
                log.warning("内容扫描在线库失败", exc_info=False)
            _meta_set(conn, "last_refresh", time.time())
            conn.commit()
            return {"online": n_online, "archives": n_arch}
        finally:
            conn.close()
    finally:
        _scan_lock.release()


def query(content_path: str, store, user: str = "", api_key_id: str = "",
          start: float = None, end: float = None, side: str = "both",
          top: int = 20, edges: int = 60) -> dict:
    """按 用户/Key/时间/side 过滤，出词频 TopN + 共现关系对。

    用户维度经 key→owner 映射（legacy 空归属/孤儿 key 归最早 admin 的口径
    由调用方传入 owner_default）。共现按「同一请求内共同出现」计数，
    只对词频 TopN 的词统计，规模固定。"""
    empty = {"words": [], "pairs": [], "docs": 0, "terms": 0, "pending": False}
    if not os.path.exists(content_path):
        return empty
    conn = _ro(content_path)
    try:
        cond = ["1=1"]
        args = []
        e = float(end or time.time())
        s = float(start if start is not None else e - 30 * 86400)
        cond.append("ts >= ? AND ts < ?")
        args += [s, e]
        if api_key_id:
            cond.append("api_key_id = ?")
            args.append(api_key_id)
        elif user:
            owners = {}
            try:
                sc = _ro(store.db_path)
                try:
                    for r in sc.execute("SELECT id, owner_user_id FROM api_keys"):
                        owners[r["id"]] = r["owner_user_id"] or ""
                finally:
                    sc.close()
            except sqlite3.Error:
                pass
            ukeys = sorted(k for k, o in owners.items() if o == user)
            if not ukeys:
                return dict(empty, user=user)
            cond.append("api_key_id IN (%s)" % ",".join("?" * len(ukeys)))
            args.extend(ukeys)
        cols = ("req_terms, resp_terms" if side == "both"
                else "req_terms, '' AS resp_terms" if side == "req"
                else "'' AS req_terms, resp_terms")
        freq = Counter()
        rows_terms = []      # 共现第二遍用（已在内存的第一遍产物）
        docs = 0
        for r in conn.execute(
                "SELECT %s FROM toks WHERE %s" % (cols, " AND ".join(cond)), args):
            docs += 1
            cnt = Counter()
            for blob in (r["req_terms"], r["resp_terms"]):
                if blob:
                    cnt += Counter({w: n for w, n in _parse_blob(blob).items()})
            if not cnt:
                continue
            freq += cnt
            rows_terms.append(set(cnt))
        top_words = [w for w, _n in freq.most_common(top)]
        top_set = set(top_words)
        pair_cnt = Counter()
        for s_words in rows_terms:
            hit = sorted(s_words & top_set)
            for i, a in enumerate(hit):
                for b in hit[i + 1:]:
                    pair_cnt[(a, b)] += 1
        return {
            "words": [{"w": w, "n": freq[w]} for w in top_words],
            "pairs": [{"a": a, "b": b, "n": n}
                      for (a, b), n in pair_cnt.most_common(edges)],
            "docs": docs,
            "terms": sum(freq.values()),
            "window": [s, e],
        }
    finally:
        conn.close()
