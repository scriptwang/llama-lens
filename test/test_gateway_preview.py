"""网关存储口径（2026-11-28 定稿）：只存「本轮发的那条」与「最终回复」。

- req_preview = 本轮最后一条 user 消息文本（历史 messages 是旧内容重发，不重复存；
  多模态图片存 [image: mime size sha256] 元数据；非 chat 形态兜底脱基 JSON 原文）
- resp_preview = {"stream","content","finish","chunks"[,"bad_frames"]}——思考/工具调用即弃
- 全量不截断：上界由字节预算队列 + 换库归档兜底。
"""
import json
import tempfile
import time

from fastapi.testclient import TestClient

import backend.gateway.router as gwr
from backend.ctl import config as ctl_config
from backend.gateway import keys as keys_mod
from _gwtest import wait_request
from backend.main import create_app


# ---------- 单元：全量提取 ----------

def test_req_preview_only_last_user_msg():
    body = json.dumps({"model": "m", "messages": [
        {"role": "system", "content": "you are helpful"},
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "本轮新问题"},
    ]}).encode()
    p = gwr._req_preview(body)
    assert p == "本轮新问题"                    # 只存本轮发的这条
    assert "旧问题" not in p and "旧回答" not in p   # 历史不落库


def test_req_preview_skips_dsh_runtime_inject():
    """DSH 把运行时上下文作为独立 user 条目追加在真话之后——跳过取前一条。
    prod 2026-11-28 实锤：req_preview 存成 259 字符注入块，用户话丢失。"""
    inject = ("Time sampled while preparing turn 50, step 1: 2026-11-28T21:13:46+08:00"
              "[Asia/Shanghai]\nBrowser time zone for this request: Asia/Shanghai. "
              "Interpret otherwise-unqualified dates and times in this zone.\n"
              "Elapsed since the preceding model-visible message: 22m 53s.")
    body = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "介绍下自己"},
        {"role": "user", "content": inject},
    ]}).encode()
    p = gwr._req_preview(body)
    assert p == "介绍下自己"                     # 注入块不算本轮用户消息
    assert "Time sampled" not in p


def test_req_preview_skips_codex_env_context():
    """Codex 协议标签注入条目（<environment_context> 等）同样跳过——换客户端
    的已知协议预置；新格式出现按真实行加标记（漏判=多存注入块，安全）。"""
    body = json.dumps({"model": "m", "input": [
        {"role": "user", "content": "帮我改代码"},
        {"role": "user", "content": "<environment_context>\n  <cwd>/repo</cwd>\n</environment_context>"},
    ]}).encode()
    assert gwr._req_preview(body) == "帮我改代码"


def test_req_preview_all_inject_never_falls_back_to_full_json():
    """尾随只有确认注入（已知签名）：存驱动语句（最近真人 user 文本）——
    模型答案与它回答的那句提问配对；绝不落脱基 JSON 洪水。"""
    body = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧答"},
        {"role": "user", "content": "Time sampled while preparing turn 7, step 9: x"},
    ]}).encode()
    p = gwr._req_preview(body)
    assert p == "旧问题"                          # 驱动语句：agent 正替这句跑工具
    assert "messages" not in p                    # 不落全量 JSON


def test_req_preview_agent_tool_round_pairs_question():
    """prod 21:42 实锤复现：轮1 用户提问→模型 finish=tool_calls；轮2 DSH 自动
    续发（尾随注入块）→ req 存驱动语句（那句提问），答案与之配对。"""
    gwr._seen_user_hashes.clear()
    kr = {"id": "k-agent"}
    inj = ("Time sampled while preparing turn 58, step 1: 2026-11-28T21:42:39+08:00"
            "[Asia/Shanghai]\nBrowser time zone for this request: Asia/Shanghai.\n"
            "Elapsed since the preceding model-visible message: 2m 0s.")
    t1 = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "现在堆里面还有几个任务"},
    ]}).encode()
    assert gwr._req_preview(t1, kr) == "现在堆里面还有几个任务"
    t2 = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "现在堆里面还有几个任务"},
        {"role": "assistant", "content": "call tool"},
        {"role": "tool", "content": "queue dump"},
        {"role": "user", "content": inj},
    ]}).encode()
    p = gwr._req_preview(t2, kr)
    assert p == "现在堆里面还有几个任务"           # 不再是注入块
    assert "Time sampled" not in p


def test_req_preview_only_inject_entries_stores_inject_text():
    """无任何非注入 user 条目（纯机器轮）→ 存注入原文，不谎称有真话、不落全量。"""
    body = json.dumps({"model": "m", "messages": [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "旧答"},
        {"role": "user", "content": "Time sampled while preparing turn 7, step 9: x"},
    ]}).encode()
    p = gwr._req_preview(body)
    assert p == "Time sampled while preparing turn 7, step 9: x"
    assert "messages" not in p and "sys" not in p


def test_req_preview_concat_form_keeps_user_text_lead():
    """正文在前、注入尾随的同条目拼接形态：行首不命中 → 整条保留（话在头部）。"""
    body = json.dumps({"messages": [
        {"role": "user", "content": "你好\n\nCurrent runtime context (check whether"
                                    " this is a continuation or the first turn of a task):"},
    ]}).encode()
    assert gwr._req_preview(body).startswith("你好")


def test_req_preview_inject_with_image_falls_to_prior():
    """注入条目是 parts 形态且无图 → 跳过；真话+图在更早条目。"""
    body = json.dumps({"messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "看这张"},
            {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
        ]},
        {"role": "user", "content": [
            {"type": "text", "text": "Elapsed since the preceding model-visible message: 5s."},
        ]},
    ]}).encode()
    p = gwr._req_preview(body)
    assert p.startswith("看这张") and "[image: url]" in p


def test_req_preview_diff_by_key_two_turns():
    """差分判据（换客户端通用）：同 key 两轮，第二轮重发的历史必命中旧哈希
    不存，只存本轮新增。判据是「新增与否」，不依赖任何文本特征。"""
    gwr._seen_user_hashes.clear()
    kr = {"id": "k-diff"}
    t1 = json.dumps({"model": "m", "messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "问题甲"},
    ]}).encode()
    assert gwr._req_preview(t1, kr) == "问题甲"
    t2 = json.dumps({"model": "m", "messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "问题甲"},
        {"role": "assistant", "content": "答甲"},
        {"role": "user", "content": "问题乙"},
    ]}).encode()
    p = gwr._req_preview(t2, kr)
    assert p == "问题乙"                            # 只存本轮新增
    assert "问题甲" not in p and "答甲" not in p   # 重发历史不重存


def test_req_preview_signature_misfire_never_loses_real_words():
    """用户真话恰以注入签名开头：picked 被剔空 → 回退存增量 → 真话不丢。"""
    gwr._seen_user_hashes.clear()
    kr = {"id": "k-misfire"}
    body = json.dumps({"model": "m", "messages": [
        {"role": "assistant", "content": "旧答"},
        {"role": "user", "content": "Time sampled 是什么意思？给我解释"},
    ]}).encode()
    p = gwr._req_preview(body, kr)
    assert p == "Time sampled 是什么意思？给我解释"   # 关键词误判有兜底，真话必存


def test_req_preview_unknown_client_inject_stored_with_words():
    """未知客户端注入（签名不认）：随本轮增量存——真话必在，最多多块垃圾。"""
    gwr._seen_user_hashes.clear()
    kr = {"id": "k-unknown"}
    body = json.dumps({"model": "m", "messages": [
        {"role": "assistant", "content": "旧答"},
        {"role": "user", "content": "真正的问题"},
        {"role": "user", "content": "[SYSTEM-CONTEXT v9] some future client block"},
    ]}).encode()
    p = gwr._req_preview(body, kr)
    assert "真正的问题" in p                        # 真话永不丢


def test_req_preview_machine_turn_keeps_driver_msg():
    """机器轮（尾随 assistant/tool，无新 user）：存最近 user=本轮驱动语句，不落全量。"""
    gwr._seen_user_hashes.clear()
    kr = {"id": "k-machine"}
    t1 = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "跑个命令"},
        {"role": "assistant", "content": "call tool"},
        {"role": "tool", "content": "output" * 500},
    ]}).encode()
    p = gwr._req_preview(t1, kr)
    assert p == "跑个命令"
    assert "output" not in p and "messages" not in p


def test_req_preview_repeated_same_words_still_stored():
    """用户两轮说一样的话：增量判空 → 仍存组尾条（重复提问也是本轮事实）。"""
    gwr._seen_user_hashes.clear()
    kr = {"id": "k-repeat"}
    t = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "继续"},
    ]}).encode()
    assert gwr._req_preview(t, kr) == "继续"
    t2 = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "好"},
        {"role": "user", "content": "继续"},
    ]}).encode()
    assert gwr._req_preview(t2, kr) == "继续"


def test_req_preview_user_msg_with_image_meta():
    body = json.dumps({"messages": [
        {"role": "user", "content": "旧图"},
        {"role": "assistant", "content": "旧答"},
        {"role": "user", "content": [
            {"type": "text", "text": "看这张"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "QUJD" * 4000}},
        ]}]}, ensure_ascii=False).encode()
    p = gwr._req_preview(body)
    assert p.startswith("看这张") and "[image: image/png" in p and "sha256:" in p
    assert "QUJD" not in p                      # base64 零存储
    assert "旧图" not in p                       # 历史不存


def test_req_preview_responses_input_form():
    body = json.dumps({"input": [
        {"role": "user", "content": [{"type": "input_text", "text": "旧"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "新"},
                                     {"type": "input_image",
                                      "image_url": "data:image/jpeg;base64," + "Zg" * 2000}]},
    ]}, ensure_ascii=False).encode()
    p = gwr._req_preview(body)
    # 无 key 无差分基准：尾组（两条连续 user）整体保守存——真话必在，base64 必除
    assert "新" in p and "[image: image/jpeg" in p
    assert "Zg" * 2000 not in p
    kr = {"id": "k-resp"}
    gwr._req_preview(body, kr)                      # 第一轮建立差分基准
    p2 = gwr._req_preview(body, kr)                 # 第二轮全重发：增量只剩尾组新组合
    assert "旧" not in p2 or p2 == p                # 重发命中旧哈希 → 不再整组存


def test_req_preview_non_json_fallback():
    assert gwr._req_preview(b"raw text") == "raw text"
    assert gwr._req_preview(b"") == ""
    # 非 chat JSON（无 user 消息）→ 脱基 JSON 兜底
    p = gwr._req_preview(json.dumps({"model": "emb", "input": "hi"}).encode())
    assert json.loads(p) == {"model": "emb", "input": "hi"}


def test_req_preview_not_capped():
    body = json.dumps({"messages": [{"role": "user", "content": "x" * 200000}]}).encode()
    assert len(gwr._req_preview(body)) == 200000   # 本轮消息不截断


def test_resp_preview_assembled_from_chat_json():
    raw = json.dumps({"choices": [{"message": {"content": "the answer"},
                                   "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 1, "completion_tokens": 2}}).encode()
    d = json.loads(gwr._resp_preview(raw))
    assert d["content"] == "the answer" and d["finish"] == "stop"
    assert "choices" not in d                    # 报文外壳不留


def test_resp_preview_drops_reasoning_and_tools():
    raw = json.dumps({"choices": [{"message": {
        "content": "答", "reasoning_content": "想",
        "tool_calls": [{"function": {"name": "bash", "arguments": "{\"c\":\"ls\"}"}}]},
        "finish_reason": "tool_calls"}]}).encode()
    d = json.loads(gwr._resp_preview(raw))
    assert d["content"] == "答" and d["finish"] == "tool_calls"
    assert "reasoning" not in d and "tool_calls" not in d   # 即弃


def test_resp_preview_unknown_falls_back_raw():
    # 图像生成等非 chat 形态：兜底原文照存（可追溯优先）
    raw = json.dumps({"data": [{"b64_json": "QUJD"}]}).encode()
    assert gwr._resp_preview(raw) == raw.decode("utf-8")
    assert gwr._resp_preview(b"not json") == "not json"
    assert gwr._resp_preview(b"") == ""


def test_resp_preview_not_capped():
    raw = json.dumps({"choices": [{"message": {"content": "y" * 200000}}]}).encode()
    d = json.loads(gwr._resp_preview(raw))
    assert len(d["content"]) == 200000           # 内容不截断


# ---------- 单元：SSE 全量原文捕获 ----------

def _sse(obj):
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n"


def test_sse_stores_content_not_frames():
    u = gwr._SseUsage()
    u.feed(_sse({"choices": [{"delta": {"reasoning_content": "用户在问"}}]}))
    u.feed(_sse({"choices": [{"delta": {"content": "收到"}}]}))
    u.feed(_sse({"choices": [{"delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 5, "completion_tokens": 2}}))
    u.feed(b"data: [DONE]\n\n")
    d = json.loads(u.stored_text())
    assert d["content"] == "收到"                 # 最终回复
    assert "reasoning" not in d                   # 思考即弃
    assert "data:" not in u.stored_text()        # 报文外壳不落库
    assert d["finish"] == "stop" and d["chunks"] == 3
    assert u.prompt == 5 and u.completion == 2   # usage 照常提取（计费列）


def test_sse_usage_no_cap():
    u = gwr._SseUsage()
    for _ in range(20):
        u.feed(_sse({"choices": [{"delta": {"content": "z" * 1000}}]}))
    d = json.loads(u.stored_text())
    assert len(d["content"]) == 20000            # 2 万字符全存不截断


def test_sse_tool_calls_not_stored():
    """工具调用不进审计：只有帧计数留痕，args 即弃。"""
    u = gwr._SseUsage()
    u.feed(_sse({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"name": "bash", "arguments": "{\"comm"}}]}}]}))
    u.feed(_sse({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": "and\":\"ls\"}"}}]}, "finish_reason": "tool_calls"}]}))
    d = json.loads(u.stored_text())
    assert "tool_calls" not in d and "bash" not in u.stored_text()
    assert d.get("finish") == "tool_calls" and d["chunks"] == 2


def test_sse_responses_api_delta_stream():
    u = gwr._SseUsage()
    u.feed(_sse({"type": "response.output_text.delta", "delta": "你好"}))
    u.feed(_sse({"type": "response.output_text.delta", "delta": "世界"}))
    u.feed(_sse({"type": "response.completed",
                 "response": {"usage": {"input_tokens": 7, "output_tokens": 3}}}))
    d = json.loads(u.stored_text())
    assert d["content"] == "你好世界"
    assert (u.prompt, u.completion) == (7, 3)


def test_sse_unrecognized_falls_back_raw():
    """非 chat/responses 形态的流：兜底存原始报文，不装作重组成功。"""
    u = gwr._SseUsage()
    u.feed(b'data: {"event": "something_else"}\n\n')
    assert u.stored_text() == u.raw_text()
    # 坏帧计数但仍交付可解析部分
    u2 = gwr._SseUsage()
    u2.feed(_sse({"choices": [{"delta": {"content": "好"}}]}))
    u2.feed(b"data: {broken\n\n")
    d = json.loads(u2.stored_text())
    assert d["content"] == "好" and d["bad_frames"] == 1


# ---------- E2E：审计落库 + trace 接口 ----------

class _Llama:
    host, port = "127.0.0.1", 9999


class _Engine:
    host, port, api_key = "127.0.0.1", 9999, None


class _Cfg:
    def __init__(self, id):
        self.id, self.name, self.llama, self.engine = id, id, _Llama(), _Engine()


class _Mon:
    def __init__(self, id, model):
        self.cfg = _Cfg(id)
        self._model = model

    def snapshot(self):
        return {"llama": {"online": True, "model": {"name": self._model}}}


class _Reg:
    def __init__(self, mons):
        self.monitors = {m.cfg.id: m for m in mons}


class _StreamResp:
    status_code = 200
    headers = {"content-type": "text/event-stream"}

    async def aiter_bytes(self):
        yield b"data: " + json.dumps({"choices": [{"delta": {"content": "收到"}}]},
                                     ensure_ascii=False).encode() + b"\n\n"
        yield b"data: " + json.dumps({"choices": [{"delta": {}}],
                                      "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
                                     ensure_ascii=False).encode() + b"\n\n"
        yield b"data: [DONE]\n\n"

    async def aread(self):
        return b""


class _StreamCM:
    async def __aenter__(self):
        return _StreamResp()

    async def __aexit__(self, *a):
        return False


class FakeClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aclose(self):
        pass

    async def get(self, url):
        raise AssertionError("unexpected get")

    def stream(self, method, url, content=None, headers=None):
        return _StreamCM()


def _app(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(gwr.httpx, "AsyncClient", FakeClient)
    return create_app(tempfile.mkdtemp(prefix="gw-prev-"))


def test_stream_audit_has_previews_and_trace_returns_row(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        row = keys_mod.create_key(app.state.gateway["store"], "t")
        h = {"Authorization": "Bearer %s" % row["key"]}
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "只回复两个字：收到"}],
                              "stream": True},
                        headers=h)
        assert r.status_code == 200
        rid = r.headers["x-request-id"]
        req = wait_request(app.state.gateway["store"], rid)  # writer 异步落库，轮询
        assert req is not None
        # 请求：只存本轮 user 消息文本
        assert req["req_preview"] == "只回复两个字：收到"
        # 响应：重组内容（不存报文；DONE/usage 帧不在库里）
        d = json.loads(req["resp_preview"])
        assert d["content"] == "收到" and d["chunks"] >= 1
        assert req["prompt_tokens"] == 5 and req["completion_tokens"] == 2
        # trace 接口：请求行 + spans 一起返回
        d = client.get("/api/gateway/requests/%s/trace" % rid).json()["data"]
        assert d["request"]["id"] == rid
        assert json.loads(d["request"]["resp_preview"])["content"] == "收到"
        assert [s["name"] for s in d["spans"]]


def test_rejected_request_has_req_preview_and_id_header(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "no key"}]})
        assert r.status_code == 401
        rid = r.headers["x-request-id"]
        req = wait_request(app.state.gateway["store"], rid)
        assert req is not None
        assert req["req_preview"] == "no key"
        assert req["status"] == 401


class _JsonResp:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    async def aread(self):
        return self._raw


class _JsonCM:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return _JsonResp(self._payload)

    async def __aexit__(self, *a):
        return False


class FakeJsonClient:
    payload = {"choices": [{"message": {"content": "非流式回复"}}],
               "usage": {"prompt_tokens": 3, "completion_tokens": 4}}

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aclose(self):
        pass

    async def get(self, url):
        raise AssertionError("unexpected get")

    def stream(self, method, url, content=None, headers=None):
        return _JsonCM(FakeJsonClient.payload)


def test_nonstream_audit_has_resp_preview(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(gwr.httpx, "AsyncClient", FakeJsonClient)
    app = create_app(tempfile.mkdtemp(prefix="gw-prev-"))
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        row = keys_mod.create_key(app.state.gateway["store"], "t")
        h = {"Authorization": "Bearer %s" % row["key"]}
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "hi"}]},
                        headers=h)
        assert r.status_code == 200
        rid = r.headers["x-request-id"]
        req = wait_request(app.state.gateway["store"], rid)
        # 非流式：拆封存内容
        assert json.loads(req["resp_preview"])["content"] == "非流式回复"
        assert req["req_preview"] == "hi"          # 本轮一条，非整包 messages


def test_detail_endpoint_returns_full_payloads(monkeypatch):
    """列表不含报文体；/requests/{id} 详情返回全量。"""
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(gwr.httpx, "AsyncClient", FakeJsonClient)
    app = create_app(tempfile.mkdtemp(prefix="gw-prev-"))
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        row = keys_mod.create_key(app.state.gateway["store"], "t")
        h = {"Authorization": "Bearer %s" % row["key"]}
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8",
                              "messages": [{"role": "user", "content": "hi detail"}]},
                        headers=h)
        rid = r.headers["x-request-id"]
        wait_request(app.state.gateway["store"], rid)
        lst = client.get("/api/gateway/requests").json()["data"]
        row0 = [x for x in lst["requests"] if x["id"] == rid][0]
        assert "req_preview" not in row0 and "resp_preview" not in row0
        d = client.get("/api/gateway/requests/%s" % rid).json()["data"]
        assert json.loads(d["request"]["resp_preview"])["content"] == "非流式回复"


def test_sse_usage_pathological_no_newline_guardrail():
    """无换行病态流：残留超 2MB 停行解析（防 O(n²) 拷贝吃事件循环拖慢
    用户侧 token 流），原始报文 parts 照收不丢（存储铁律不破）。"""
    u = gwr._SseUsage()
    for _ in range(120):
        u.feed(b"data:" + b"x" * 50000)  # 全程无换行
    assert u.dead is True
    assert len(u.parts) == 120
    assert len(u.raw_text()) == 120 * (5 + 50000)
    assert u.stored_text() == u.raw_text()      # dead 流兜底存原文
    # 正常流不受影响
    u2 = gwr._SseUsage()
    u2.feed(b'data: {"usage":{"prompt_tokens":3,"completion_tokens":5}}\n')
    assert (u2.prompt, u2.completion) == (3, 5) and u2.dead is False


def test_content_analysis_reads_assembled_form():
    """内容分析的 _resp_text：新内容形态直读；旧 SSE/旧 JSON 行仍兼容。"""
    from backend.gateway.content import _resp_text
    assert _resp_text('{"content":"组装好的回复","chunks":9}') == "组装好的回复"
    assert _resp_text('data: {"choices":[{"delta":{"content":"旧流式行"}}]}\n\n') == "旧流式行"
    assert _resp_text('{"choices":[{"message":{"content":"旧JSON行"}}]}') == "旧JSON行"


def test_content_analysis_reads_plain_req():
    """_req_user_text：新口径 req 是纯文本直通；旧 JSON 报文形态照旧提取。"""
    from backend.gateway.content import _req_user_text
    assert _req_user_text("本轮用户消息") == "本轮用户消息"
    assert _req_user_text('{"messages":[{"role":"user","content":"旧JSON行"}]}') == "旧JSON行"


def test_e2e_image_stored_compressed_and_served(monkeypatch):
    """真图 E2E：请求带图 → 正文只留元数据行；图交 writer 线程重编码入库
    （原尺寸 JPG 高压缩）；GET /api/gateway/images/{sha16} 出图。"""
    import base64, hashlib, io
    from PIL import Image
    app = _app(monkeypatch)
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        row = keys_mod.create_key(app.state.gateway["store"], "t-img")
        h = {"Authorization": "Bearer %s" % row["key"]}
        buf = io.BytesIO()
        Image.effect_noise((1200, 900), 60).convert("RGB").save(buf, "PNG")
        raw = buf.getvalue()
        sha = hashlib.sha256(raw).hexdigest()
        uri = "data:image/png;base64," + base64.b64encode(raw).decode()
        r = client.post("/v1/chat/completions",
                        json={"model": "qwen3.8", "stream": True,
                              "messages": [{"role": "user", "content": [
                                  {"type": "text", "text": "看图存图"},
                                  {"type": "image_url", "image_url": {"url": uri}}]}]},
                        headers=h)
        assert r.status_code == 200
        rid = r.headers["x-request-id"]
        req = wait_request(app.state.gateway["store"], rid)
        assert req["req_preview"].startswith("看图存图")
        assert "sha256:%s]" % sha[:16] in req["req_preview"]        # 元数据行
        assert "base64," not in req["req_preview"]                  # 原图字节零入库
        # writer 线程重编码入库（异步，轮询）
        store = app.state.gateway["images"]
        got = None
        for _ in range(80):
            got = store.get(sha)
            if got:
                break
            time.sleep(0.1)
        assert got is not None
        body, mime = got
        assert mime == "image/jpeg" and body[:2] == b"\xff\xd8"
        assert Image.open(io.BytesIO(body)).size == (1200, 900)     # 原尺寸，只压质量
        img = client.get("/api/gateway/images/" + sha[:16])         # 前端取图通道
        assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
        bad = client.get("/api/gateway/images/nope")                # 非法 sha：信封错误（img onerror 降级）
        assert bad.headers["content-type"] != "image/jpeg"


# ---------- 纯工具轮不进审计（2026-11-28 定稿：只存用户话与最终答） ----------

def test_is_tool_round_predicate():
    assert gwr._is_tool_round('{"stream":1,"finish":"tool_calls","chunks":801}') is True
    assert gwr._is_tool_round('{"stream":1,"content":"答案","finish":"stop","chunks":5}') is False
    assert gwr._is_tool_round('{"finish":"stop","chunks":2}') is False        # 无 finish=tool_calls
    assert gwr._is_tool_round('data: raw…') is False                          # 兜底原文保留
    assert gwr._is_tool_round('') is False and gwr._is_tool_round(None) is False
    # 混轮（开场白+工具调用）同样跳：收尾是 tool_calls 就不是最终答（2026-11-29 口径修正）
    assert gwr._is_tool_round('{"content":"先说一句","finish":"tool_calls"}') is True


def test_record_skips_tool_round_row_but_counts_usage():
    from types import SimpleNamespace
    enq = {"req": 0, "usage": 0, "spans": 0}

    class _W:
        def enqueue_request(self, row): enq["req"] += 1
        def enqueue_usage(self, *a): enq["usage"] += 1
        def enqueue_spans(self, s): enq["spans"] += 1

    gw = {"monthly": None, "model_prices": {}, "model_prices_user": {}}
    req = SimpleNamespace(url=SimpleNamespace(path="/v1/chat/completions"),
                          client=SimpleNamespace(host="1.2.3.4"))
    args = (gw, _W(), "r1", {"id": "k", "owner_user_id": ""}, req, "m", "h", "h",
            0, 200, 100, 40, 10.0, 1.0, 0, None, [("r1", 0, "received", 0, 0, "{}")])
    gwr._record(*args, req_preview="问", resp_preview='{"stream":1,"finish":"tool_calls","chunks":801}')
    assert enq == {"req": 0, "usage": 1, "spans": 0}          # 行/链跳过，usage 照记
    gwr._record(*args, req_preview="问2", resp_preview='{"stream":1,"content":"答","finish":"stop"}')
    assert enq["req"] == 1 and enq["usage"] == 2              # 正常轮照常存
    # 带开场白的工具轮（DSH 实况）：行照跳，usage 照记
    gwr._record(*args, req_preview="问3",
                resp_preview='{"stream":1,"content":"查给你：","finish":"tool_calls","chunks":440}')
    assert enq["req"] == 1 and enq["usage"] == 3
    # 错误行绝不吞（status!=200 或有 error 保留）
    enq2 = {"req": 0}
    class _W2(_W):
        def enqueue_request(self, row): enq2["req"] += 1
    gwr._record(gw, _W2(), "r2", {}, req, "m", "h", "h", 0, 502, 0, 0, None, 1.0, 0,
                "upstream error", [], resp_preview='{"stream":1,"finish":"tool_calls"}')
    assert enq2["req"] == 1
