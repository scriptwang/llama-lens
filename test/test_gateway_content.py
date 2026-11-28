"""P5 内容分析：报文解析、分词清洗、词频/共现、用户/Key/时间/side 过滤。"""
import json
import os
import time

from backend.gateway import content as ct
from backend.gateway.store import GatewayStore


def _store(tmp):
    return GatewayStore(os.path.join(tmp, "gateway.db"),
                        archive_dir=os.path.join(tmp, "archive"))


def _req_payload(text):
    return json.dumps({
        "model": "m1",
        "messages": [
            {"role": "system", "content": "系统提示词不应计入统计 苹果苹果苹果"},
            {"role": "user", "content": text},
        ]}, ensure_ascii=False)


def _resp_sse(chunks):
    lines = [": ping", ""]
    for c in chunks:
        lines.append("data: " + json.dumps(
            {"choices": [{"delta": {"content": c}}]}, ensure_ascii=False))
    lines.append("data: [DONE]")
    return "\n".join(lines)


def _row(i, ts, key_id, req, resp):
    return (f"req{i}", key_id, ts, "/v1/chat/completions", "m1", "h1", "h1",
            0, 200, 10, 5, 100.0, 500.0, 0, 0.01, None, req, resp)


def test_content_words_pairs_and_filters(tmp_path):
    st = _store(str(tmp_path))
    st.upsert_key(("ka", "ll-a", "A", 1, 0, 0, 0, 0, "", None, "2026-01-01", "alice"))
    st.upsert_key(("kb", "ll-b", "B", 1, 0, 0, 0, 0, "", None, "2026-01-01", "bob"))
    now = time.time()
    # alice：中文「显卡 温度」共现 + 英文词
    st.write_request(_row(1, now - 300, "ka",
                          _req_payload("显卡 温度 显卡 很高，请看看 显卡 温度"),
                          _resp_sse(["显卡", "温度", "正常"])) )
    # bob：另一话题
    st.write_request(_row(2, now - 200, "kb",
                          _req_payload("部署 deployment 部署 kubernetes"),
                          _resp_sse(["kubernetes 服务"])) )
    # 拒绝行：无报文 → 空词不影响
    st.write_request(_row(3, now - 100, "", "", ""))
    cp = os.path.join(str(tmp_path), "content.db")
    r = ct.refresh(st, cp, force=True)
    assert r["online"] == 3
    q = ct.query(cp, st, start=now - 86400, end=now + 10)
    words = {w["w"]: w["n"] for w in q["words"]}
    assert words["显卡"] == 4 and words["温度"] == 3      # req(3/2)+resp(1/1)
    assert "苹果" not in words                            # system 消息不计入
    assert "的" not in words and "请" not in words        # 停用词滤除
    assert words["kubernetes"] == 2 and words["部署"] == 2
    pairs = {(p["a"], p["b"]): p["n"] for p in q["pairs"]}
    assert ("显卡", "温度") in pairs or ("温度", "显卡") in pairs
    # 跨请求词不构成共现（显卡×kubernetes 从未同请求）
    assert ("kubernetes", "显卡") not in pairs and ("显卡", "kubernetes") not in pairs
    assert q["docs"] == 3
    # 用户维度：alice 只见自己的内容
    qa = ct.query(cp, st, user="alice", start=now - 86400, end=now + 10)
    wa = {w["w"] for w in qa["words"]}
    assert "显卡" in wa and "kubernetes" not in wa
    # Key 维度 + side 维度
    qk = ct.query(cp, st, api_key_id="kb", start=now - 86400, end=now + 10)
    assert {w["w"] for w in qk["words"]} >= {"kubernetes", "部署"}
    qr = ct.query(cp, st, side="req", start=now - 86400, end=now + 10)
    assert all(w["w"] != "正常" for w in qr["words"])     # resp 词不在 req 侧
    # 时间窗：窗口外清零
    qt = ct.query(cp, st, start=now + 100, end=now + 200)
    assert qt["words"] == [] and qt["docs"] == 0


def test_content_watermark_incremental(tmp_path):
    st = _store(str(tmp_path))
    now = time.time()
    st.write_request(_row(1, now - 50, "k1", _req_payload("水位 增量"), ""))
    cp = os.path.join(str(tmp_path), "content.db")
    assert ct.refresh(st, cp, force=True)["online"] == 1
    assert ct.refresh(st, cp, force=True)["online"] == 0     # 水位不重复扫
    st.write_request(_row(2, now + 5, "k1", _req_payload("水位 增量 新增"), ""))
    assert ct.refresh(st, cp, force=True)["online"] == 1
    q = ct.query(cp, st, start=now - 86400, end=now + 100)
    assert q["docs"] == 2
