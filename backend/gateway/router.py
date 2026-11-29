"""网关数据面：/v1/* 端点（API key 鉴权）。

- POST /v1/responses：规范化（修 Codex 500）+ SSE 透传 + 重试
- POST /v1/chat/completions：SSE 透传 + 重试
- GET  /v1/models：聚合所有在线后端模型清单（id 带主机前缀）
审计/链路/用量走 GatewayWriter 异步落库（不阻塞事件循环）。

流式透传注意：不能在 `async with client.stream()` 块内 return StreamingResponse
（会提前关闭 stream）。这里手动 __aenter__/__aexit__，让 stream 生命周期覆盖
整个响应发送期（gen 的 finally 里关闭）。
"""
import asyncio
import base64
import collections
import hashlib
import json
import logging
import re
import random
import threading
import time
import uuid
from typing import Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..engine.httpbase import auth_headers
from ..monitor import engine_of
from . import keys as keys_mod
from .normalize import normalize_responses
from .routing import route as do_route, upstream_url

log = logging.getLogger("llmlens.gateway")

router = APIRouter(tags=["gateway-data"])

CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 1800.0
RETRY_DELAY_CAP = 30.0
MAX_RETRIES = 5

# 不透传给上游的头（含 authorization：避免把面板 API key 泄露给 llama-server）
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
    "authorization",
}


def _gw(request: Request):
    return getattr(request.app.state, "gateway", None)


def _err(status: int, msg: str):
    return JSONResponse(status_code=status,
                        content={"error": {"code": status, "message": msg}})


def _backoff(attempt: int, base: float = 1.0) -> float:
    return min(RETRY_DELAY_CAP, base * (2 ** attempt)) + random.uniform(0, 0.5)


def _extract_api_key(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return request.headers.get("X-API-Key", "").strip()


def _body_model(body: bytes):
    if body:
        try:
            data = json.loads(body)
            if isinstance(data, dict):
                return data.get("model")
        except Exception:
            pass
    return None


def _auth(request: Request, body: bytes = None):
    """返回 (key_row, error_response, error_status)。error_response 非 None 时端点直接 return。

    body 非空时解析 model 做白名单校验（allowed_models）。
    配额用尽 → 429（docs/07 §5.1），其余鉴权失败 → 401。
    """
    gw = _gw(request)
    if gw is None:
        return None, _err(503, "gateway not initialized"), 503
    if not gw.get("enabled", True):
        return None, _err(503, "gateway disabled"), 503
    model = _body_model(body)
    try:
        row, err = keys_mod.validate(gw["store"], _extract_api_key(request), model)
    except Exception:
        log.exception("API key 校验失败（存储异常）")
        return None, _err(503, "gateway key store unavailable"), 503
    if err:
        code = 429 if err == keys_mod.ERR_QUOTA else 401
        return None, _err(code, err), code
    # P3 限额：先速率（内存 token bucket），后月度（gateway_monthly 60s 缓存）
    lim_err = _limit_check(gw, row)
    if lim_err:
        return row, _err(429, lim_err), 429
    return row, None, 0


ERR_RATE = "请求速率超出限制（rate limited）"
ERR_MONTHLY = "本月额度已用尽（monthly limit）"


class _Buckets:
    """每 key 内存 token bucket：rps<=0 不限。进程级近似，重启清零——
    限流是护栏不是账本，月度硬额度走 gateway_monthly 落库。"""

    def __init__(self):
        self._b = {}
        self._lock = threading.Lock()

    def allow(self, key_id, rps: float, burst: float, now: Optional[float] = None) -> bool:
        """now 可注入固定时钟——仅供测试消除调度抖动（生产调用不传，行为不变）。"""
        if rps <= 0:
            return True
        now = time.time() if now is None else now
        with self._lock:
            if len(self._b) > 4096:   # 惰性清理闲置桶
                self._b = {k: v for k, v in self._b.items() if now - v[1] < 300}
            cap = max(1.0, float(burst or rps))
            tokens, last = self._b.get(key_id, (cap, now))
            tokens = min(cap, tokens + (now - last) * rps)
            if tokens < 1.0:
                self._b[key_id] = (tokens, now)
                return False
            self._b[key_id] = (tokens - 1.0, now)
            return True


def _limit_check(gw, key_row) -> str:
    """返回拒绝原因或 None。配置在 gateway_kv：rate_limit / monthly_limits。"""
    cfg = gw.get("rate_limit") or {}
    rps = float(cfg.get("rps", 0) or 0)
    per = cfg.get("per_key") or {}
    kid = key_row.get("id")
    if kid in per:
        rps = float(per[kid] or 0)
    if rps > 0 and not gw.setdefault("buckets", _Buckets()).allow(kid, rps, cfg.get("burst", 0)):
        return ERR_RATE
    owner = (key_row.get("owner_user_id") or "").strip()
    if not owner:
        return None
    limits = gw.get("monthly_limits") or {}
    lim = (limits.get("users") or {}).get(owner) or limits.get("default") or {}
    max_cost = float(lim.get("cost", 0) or 0)
    max_tokens = int(lim.get("tokens", 0) or 0)
    if max_cost <= 0 and max_tokens <= 0:
        return None
    now = time.time()
    cache = gw.get("monthly")
    if cache is None or now - gw.get("monthly_ts", 0.0) > 60:
        cache = gw["store"].monthly_usage(time.strftime("%Y-%m"))
        gw["monthly"], gw["monthly_ts"] = cache, now
    used = cache.get(owner) or {}
    if max_cost > 0 and float(used.get("cost") or 0) >= max_cost:
        return ERR_MONTHLY
    if max_tokens > 0 and int(used.get("tokens") or 0) >= max_tokens:
        return ERR_MONTHLY
    return None


def _reject(request: Request, request_id: str, key_row, body: bytes, err_resp, status: int):
    """被拒绝请求（401/429/503）也进审计 + 链路（received/auth span）。

    旁路失败绝不影响拒绝响应本身（故障隔离）。"""
    try:
        gw = _gw(request)
        writer = gw.get("writer") if gw else None
        if writer is None:
            return
        try:
            raw = getattr(err_resp, "body", b"")
            if callable(raw):
                raw = raw()
            err_msg = json.loads(raw)["error"]["message"]
        except Exception:
            err_msg = "rejected"
        model = _body_model(body)
        t0 = time.time()
        err_resp.headers["X-Request-Id"] = request_id
        spans = [
            (request_id, t0, "received", 0.0, 0.0, json.dumps(
                {"path": request.url.path, "model": model,
                 "ip": request.client.host if request.client else ""}, ensure_ascii=False)),
            (request_id, t0, "auth", 0.0, 0.0, json.dumps({"error": err_msg}, ensure_ascii=False)),
        ]
        _safe_record(gw, writer, request_id, key_row, request, model, "", "", 0,
                     status, 0, 0, None, 0.0, 0, err_msg, spans,
                     req_preview=_req_preview(body, key_row))
    except Exception:
        log.warning("旁路审计（reject）失败，不影响代理", exc_info=True)


class _SseUsage:
    """边转发边解析 SSE：提取 usage + 拼回最终回复文本（透传本身不动一个字节）。

    存储口径（2026-11-28 定稿）：审计只存**最终回复**——reasoning/tool_calls
    解析出即弃（省内存），思考与工具链不进库。delta 按帧 list append、落库一次
    join（无 O(n²)）。形态不认识（非 chat/responses 流、解析全失败、dead 流）
    → 退回存原始报文。"""
    __slots__ = ("buf", "prompt", "completion", "parts", "dead",
                 "contents", "finish", "chunks", "bad", "recognized")

    def __init__(self):
        self.buf = b""
        self.prompt = 0
        self.completion = 0
        self.parts = []
        self.dead = False
        self.contents = []
        self.finish = ""
        self.chunks = 0
        self.bad = 0
        self.recognized = False

    def feed(self, chunk: bytes):
        self.parts.append(chunk)
        if self.dead:
            return
        self.buf += chunk
        # 护栏：正常 SSE 行百字节级，buf 只残留未完结的半行；残留超 2MB =
        # 无换行的病态流——停行解析（防 O(n²) 拷贝吃事件循环拖慢透传），
        # 原始报文照存不丢（unknown 形态的兜底就是它）。
        if len(self.buf) > 2_000_000:
            self.dead = True
            self.buf = b""
            self.recognized = False
            return
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                self.bad += 1
                continue
            if not isinstance(obj, dict):
                self.bad += 1
                continue
            self.chunks += 1
            usage = obj.get("usage")
            if isinstance(usage, dict):
                if usage.get("prompt_tokens") is not None:
                    self.prompt = int(usage["prompt_tokens"])
                if usage.get("completion_tokens") is not None:
                    self.completion = int(usage["completion_tokens"])
            # chat.completion.chunk：choices[0].delta
            ch = obj.get("choices")
            if isinstance(ch, list) and ch and isinstance(ch[0], dict):
                self.recognized = True
                if ch[0].get("finish_reason"):
                    self.finish = str(ch[0]["finish_reason"])
                dl = ch[0].get("delta")
                if not isinstance(dl, dict):
                    continue
                if isinstance(dl.get("content"), str):
                    self.contents.append(dl["content"])
                # reasoning_content / tool_calls：解析到即弃，不进审计存储
                continue
            # responses API 流：response.output_text.delta / response.completed
            t = obj.get("type")
            if t == "response.output_text.delta":
                self.recognized = True
                if isinstance(obj.get("delta"), str):
                    self.contents.append(obj["delta"])
            elif t == "response.completed":
                self.recognized = True
                u = ((obj.get("response") or {}).get("usage")) or {}
                if u.get("input_tokens") is not None:
                    self.prompt = int(u["input_tokens"])
                if u.get("output_tokens") is not None:
                    self.completion = int(u["output_tokens"])

    def raw_text(self) -> str:
        return b"".join(self.parts).decode("utf-8", "replace")

    def stored_text(self) -> str:
        """落库形态：只存**最终回复文本**（思考/工具调用不存，2026-11-28 定稿）；
        不可识别形态兜底存原始报文。"""
        if self.recognized and self.chunks:
            out = {"stream": 1}
            content = "".join(self.contents)
            if content:
                out["content"] = content
            if self.finish:
                out["finish"] = self.finish
            out["chunks"] = self.chunks
            if self.bad:
                out["bad_frames"] = self.bad
            return json.dumps(out, ensure_ascii=False)
        return self.raw_text()


def _resp_headers(resp):
    out = {}
    for k, v in resp.headers.items():
        if k.lower() in HOP_BY_HOP:
            continue
        out[k] = v
    return out


def _price_pair(p):
    """单价值 → (输入价, 输出价)：{in,out} 新格式；数字 = 旧格式（输入输出同价）。"""
    if isinstance(p, dict):
        try:
            return (float(p.get("in", 0) or 0), float(p.get("out", 0) or 0))
        except (TypeError, ValueError):
            return 0.0, 0.0
    try:
        v = float(p)
    except (TypeError, ValueError):
        return 0.0, 0.0
    return v, v


def _prices_for(gw, owner: str) -> dict:
    """全局单价 + 该用户的覆盖（按模型名整条覆盖）。"""
    base = gw.get("model_prices") or {}
    ov = (gw.get("model_prices_user") or {}).get(owner or "")
    if not ov:
        return base
    merged = dict(base)
    merged.update(ov)
    return merged


def _calc_cost(model: str, prompt_tokens: int, completion_tokens: int, prices: dict) -> float:
    """token 单价口径（model_prices: {model: price_per_1k}，输入/输出分价或同价）。

    按模型名匹配（basename 相等或包含，忽略大小写）；未配置价格记 0。
    """
    if not prices or not model:
        return 0.0
    base = model.rsplit("/", 1)[-1].strip().lower()
    pair = None
    for name, p in prices.items():
        n = str(name).rsplit("/", 1)[-1].strip().lower()
        if not n:
            continue
        if base == n or n in base or base in n:
            pair = _price_pair(p)
            break
    if pair is None or (pair[0] <= 0 and pair[1] <= 0):
        return 0.0
    return round((int(prompt_tokens or 0) / 1000.0 * pair[0]
                  + int(completion_tokens or 0) / 1000.0 * pair[1]), 6)


def _json_usage(raw: bytes):
    """非流式 JSON 响应里的 usage（chat: prompt/completion_tokens；responses: input/output_tokens）。"""
    try:
        obj = json.loads(raw)
    except Exception:
        return 0, 0
    if not isinstance(obj, dict):
        return 0, 0
    u = obj.get("usage")
    if not isinstance(u, dict):
        return 0, 0
    p = u.get("prompt_tokens", u.get("input_tokens")) or 0
    c = u.get("completion_tokens", u.get("output_tokens")) or 0
    try:
        return int(p), int(c)
    except (TypeError, ValueError):
        return 0, 0


def _decode_data_uri(uri: str):
    """data:;base64 URI → (mime, 解码字节) | None。"""
    head, _, rest = uri.partition(",")
    spec = head[5:] if head.startswith("data:") else head
    mime = spec.split(";", 1)[0] if ";" in spec else spec
    if "base64" not in spec:
        return None
    try:
        raw = base64.b64decode(rest, validate=False)
    except Exception:
        return None
    return (mime or "?", raw)


def _media_meta(uri: str) -> str:
    """data: URI → 占位元数据：类型/字节量/sha256（**解码字节的 sha**，与
    gateway_images.db 主键一致——前端凭 sha 取压缩重编码图，不存原图字节）。"""
    dec = _decode_data_uri(uri)
    if dec:
        mime, raw = dec
        size = ("%.1fMB" % (len(raw) / 1e6)) if len(raw) >= 1_000_000 else "%dKB" % max(1, len(raw) // 1024)
        sha = hashlib.sha256(raw).hexdigest()[:16]
    else:
        head, _, rest = uri.partition(",")
        spec = head[5:] if head.startswith("data:") else head
        mime = spec.split(";", 1)[0] if ";" in spec else spec
        raw_est = len(rest) * 3 // 4
        size = "%.1fMB" % (raw_est / 1e6) if raw_est >= 1_000_000 else "%dKB" % max(1, raw_est // 1024)
        sha = hashlib.sha256(uri.encode("utf-8", "ignore")).hexdigest()[:16]
    kind = ("image" if mime.startswith("image/") else
            "audio" if mime.startswith("audio/") else "media")
    return "[%s: %s %s sha256:%s]" % (kind, mime or "?", size, sha)


def _collect_images(obj, limit: int = 20):
    """请求 JSON（任意 role 的 parts）→ [(sha256hex, mime, 解码字节)]，去重限量。
    原图不入审计正文，交 ImageStore 重编码压缩后按 sha 去重存独立库。"""
    out, seen = [], set()
    items = []
    if isinstance(obj, dict):
        for key in ("messages", "input"):
            if isinstance(obj.get(key), list):
                items = obj[key]
                break
    for m in items:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        cands = c if isinstance(c, list) else []
        if isinstance(c, dict) and c.get("type") in ("image_url", "input_image"):
            cands = [c]
        for p in cands:
            if not isinstance(p, dict) or p.get("type") not in ("image_url", "input_image"):
                continue
            iu = p.get("image_url") if isinstance(p.get("image_url"), dict) else p.get("image_url")
            u = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else None)
            if not (isinstance(u, str) and _is_big_data_uri(u)):
                continue
            dec = _decode_data_uri(u)
            if not dec:
                continue
            mime, raw = dec
            if not mime.startswith("image/") or not raw:
                continue
            sha = hashlib.sha256(raw).hexdigest()
            if sha in seen:
                continue
            seen.add(sha)
            out.append((sha, mime, raw))
            if len(out) >= limit:
                return out
    return out


def _is_big_data_uri(s: str) -> bool:
    # 只脱大内联媒体（>512B 的 base64 data URI）；短串/普通文本不误伤
    return (len(s) > 512 and s.startswith("data:")
            and ";base64," in s[:120])


def _scrub_media(obj):
    if isinstance(obj, str):
        return _media_meta(obj) if _is_big_data_uri(obj) else obj
    if isinstance(obj, dict):
        return {k: _scrub_media(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_media(v) for v in obj]
    return obj


# ── 本轮用户消息判定（2026-11-28 定稿，差分版）───────────────────────────
# 判据 = **本轮新增**，不是「文本长得像不像机器话」：客户端每轮重发全量
# 历史，网关按 api key 记住上一轮全部 user 文本哈希，尾随连续 user 组里
# 哈希未出现过的才是本轮增量——重发的历史必然命中旧哈希，永不重存；
# 换任何客户端此判据都成立（OpenAI 协议 messages/role/content 是标准）。
# 注入签名只做展示整理（已知客户端如 DSH/Codex 把机器条目从增量里剔掉，
# 页面干净）：签名漏判 → 注入块随本轮存（多块垃圾，可见可修）；签名误判
# （用户真以 Time sampled 开头）→ 剔空后回退存增量，真话永不丢。
_INJECT_HEAD = re.compile(
    r"^\s*(Time sampled while preparing|Current runtime context"
    r"|Browser time zone for this request|Elapsed since the preceding"
    r"|<(environment_context|user_instructions|permissions)[ >])"
)

_seen_user_hashes: "collections.OrderedDict[str, set]" = collections.OrderedDict()
_SEEN_KEYS_MAX = 2000
_seen_lock = threading.Lock()


def _sha1(t: str) -> str:
    return hashlib.sha1(t.strip().encode("utf-8", "replace")).hexdigest()


def _user_msg_text(msg):
    """单条 user 消息 → 文本（多模态带 [image:…] 元数据）。空返回 None。"""
    c = msg.get("content")
    if isinstance(c, str):
        return c if c.strip() else None
    if isinstance(c, list):
        parts = []
        for p in c:
            if not isinstance(p, dict):
                continue
            t = p.get("type") or ""
            if t in ("text", "input_text") and isinstance(p.get("text"), str):
                parts.append(p["text"])
            elif t in ("image_url", "input_image"):
                u = (p.get("image_url") or {}).get("url") if isinstance(p.get("image_url"), dict) else p.get("image_url")
                if isinstance(u, str):
                    parts.append(_media_meta(u) if _is_big_data_uri(u) else "[image: url]")
        joined = "\n".join(parts)
        return joined if joined.strip() else None
    return None


def _last_user_text(obj, key_id=None):
    """chat messages / responses input → 本轮新增的 user 文本（组内按时间序）。
    找不到返回 None（调用方兜底）。"""
    items = None
    if isinstance(obj.get("messages"), list):
        items = obj["messages"]
    elif isinstance(obj.get("input"), list):
        items = obj["input"]
    if not items:
        return None
    # 更新并取本 key 上一轮的全部 user 哈希（history 重发必命中）——机器轮也要更新
    now_hashes = set()
    for msg in items:
        if isinstance(msg, dict) and msg.get("role") == "user":
            t = _user_msg_text(msg)
            if t:
                now_hashes.add(_sha1(t))
    if key_id:
        with _seen_lock:
            known = _seen_user_hashes.get(key_id, set())
            _seen_user_hashes[key_id] = now_hashes
            _seen_user_hashes.move_to_end(key_id)
            while len(_seen_user_hashes) > _SEEN_KEYS_MAX:
                _seen_user_hashes.popitem(last=False)
    else:
        known = set()
    # 尾随连续 user 组（从最后往前，遇非 user 即止）——本轮的新话都在这里面
    group = []
    for msg in reversed(items):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            break
        t = _user_msg_text(msg)
        if t:
            group.append(t)
    if not group:
        # 机器轮（尾随 assistant/tool，无新 user）：存最近非注入 user=驱动语句
        return _find_driver(items)
    incr = [t for t in group if _sha1(t) not in known]   # 本轮增量（尾→头序）
    picked = [t for t in incr if not _INJECT_HEAD.match(t)]
    if picked:
        result = picked
    elif incr:
        # 增量全是已知签名的注入 = 确认的机器轮（agent 替你续跑工具）：存驱动
        # 语句（最近真人 user 文本）——模型答案与它回答的那句提问配对（11-28 实锤）
        driver = _find_driver(items)
        result = [driver] if driver else incr
    else:
        result = [group[0]]     # 全是重发旧内容：存尾条（重复提问也是本轮事实）
    return "\n".join(reversed(result))


def _find_driver(items):
    """反向找最近一条**非注入** user 文本 = 本轮 agent 循环的驱动语句。"""
    for msg in reversed(items):
        if isinstance(msg, dict) and msg.get("role") == "user":
            t = _user_msg_text(msg)
            if t and not _INJECT_HEAD.match(t):
                return t
    return None


def _req_preview(body: bytes, key_row=None) -> str:
    """审计只存**本轮新增的用户消息**（2026-11-28 定稿：按 key 差分，判据是
    新增与否而非文本特征；历史重发不存，图片存 [image: mime size sha256] 元数据）。
    非 chat 形态（models/embeddings/…）与解析失败 → 脱基 JSON 兜底。"""
    if not body:
        return ""
    text = body.decode("utf-8", "replace")
    try:
        obj = json.loads(text)
    except Exception:
        return text
    if isinstance(obj, dict):
        key_id = key_row.get("id") if isinstance(key_row, dict) else None
        ut = _last_user_text(obj, key_id)
        if ut is not None:
            return ut
    if not isinstance(obj, (dict, list)):
        return text
    return json.dumps(_scrub_media(obj), ensure_ascii=False, separators=(",", ":"))


def _resp_preview(raw: bytes) -> str:
    """非流式响应 → 重组内容 JSON（与流式同口径）；形态不认识退回原文照存。"""
    if not raw:
        return ""
    text = raw.decode("utf-8", "replace")
    try:
        obj = json.loads(text)
    except Exception:
        return text
    if not isinstance(obj, dict):
        return text
    out = {}
    ch = obj.get("choices")
    # 只存最终回复（思考/工具调用不进库，2026-11-28 定稿）
    if isinstance(ch, list) and ch and isinstance(ch[0], dict) \
            and isinstance(ch[0].get("message"), dict):
        msg = ch[0]["message"]
        if isinstance(msg.get("content"), str) and msg["content"]:
            out["content"] = msg["content"]
        if ch[0].get("finish_reason"):
            out["finish"] = str(ch[0]["finish_reason"])
    elif isinstance(obj.get("output"), list):
        # responses API：output[].content[].text 汇总
        texts = []
        for item in (obj.get("output") or []):
            if isinstance(item, dict):
                for c in (item.get("content") or []):
                    if isinstance(c, dict) and isinstance(c.get("text"), str):
                        texts.append(c["text"])
        if texts:
            out["content"] = "".join(texts)
        if obj.get("status"):
            out["finish"] = str(obj["status"])
    if not out:
        return text
    return json.dumps(out, ensure_ascii=False)


def _is_tool_round(resp_preview):
    """工具调用轮（finish=tool_calls）= agent 中间态，不进审计行/链路。
    2026-11-29 口径修正：开场白不改变轮次性质——模型常先说一句再调工具（DSH 实况），
    「正文为空才跳」形同虚设，中间态全数落行；以收尾判定：finish=tool_calls 即跳。
    旧格式行（无 finish）/错误行保留；最终答轮 finish=stop，不受影响。"""
    if not resp_preview or not resp_preview.startswith("{"):
        return False
    try:
        d = json.loads(resp_preview)
    except Exception:
        return False
    return d.get("finish") == "tool_calls"


def _record(gw, writer, request_id, key_row, request, model, target_host, served_by,
            degraded, status, prompt_tokens, completion_tokens, ttft_ms, total_s,
            retries, error, spans, req_preview=None, resp_preview=None):
    """审计 + 链路 + 用量累计（异步落库）。"""
    if writer is None:
        return
    key_id = key_row.get("id") if key_row else None
    owner = (key_row.get("owner_user_id") or "") if key_row else ""
    tokens = (prompt_tokens or 0) + (completion_tokens or 0)
    cost = _calc_cost(model, prompt_tokens, completion_tokens, _prices_for(gw, owner))
    writer.enqueue_usage(key_id, tokens, cost, owner)
    if owner:
        # 就地累计月度缓存：落库要等刷盘，缓存要当场对得上（护栏语义，允许极小竞差）
        m = gw.get("monthly")
        if m is not None:
            e = m.setdefault(owner, {"tokens": 0, "cost": 0.0})
            e["tokens"] += tokens
            e["cost"] += cost
    # 纯工具轮：用量照记（钱不少一分），但不出审计行、不出链路（见 _is_tool_round）
    if status == 200 and not error and _is_tool_round(resp_preview):
        return
    writer.enqueue_request((
        request_id, key_id, time.time(), request.url.path, model or "",
        target_host, served_by, int(degraded), int(status),
        int(prompt_tokens or 0), int(completion_tokens or 0),
        ttft_ms, (total_s * 1000.0) if total_s is not None else None,
        int(retries or 0), cost, error,
        req_preview, resp_preview,
    ))
    if spans:
        writer.enqueue_spans(spans)


def _safe_record(*args, **kwargs):
    """旁路审计入口：任何异常只记日志，绝不影响代理主链路（docs/07 故障隔离）。"""
    try:
        _record(*args, **kwargs)
    except Exception:
        log.warning("旁路审计落库失败，不影响代理", exc_info=True)


async def _proxy(request: Request, body: bytes, normalize: bool,
                 key_row, request_id: str):
    """路由 + （可选）规范化 + 带重试 SSE 透传 + 审计。返回 Response。"""
    gw = _gw(request)
    writer = gw.get("writer")
    registry = gw.get("registry")
    default_host = gw.get("default_host", "")
    t0 = time.time()
    spans = []

    def span(name, meta=None):
        now_ms = (time.time() - t0) * 1000.0
        try:
            meta_s = json.dumps(meta, ensure_ascii=False) if meta else None
        except Exception:
            meta_s = None  # 旁路序列化失败：丢 meta，不影响代理
        spans.append((request_id, t0, name, now_ms, now_ms, meta_s))

    # 解析 model（路由用）
    model, data = None, None
    if body:
        try:
            data = json.loads(body)
        except Exception:
            data = None
        if isinstance(data, dict):
            model = data.get("model")
    req_preview = _req_preview(body, key_row)

    # 图片旁路（2026-11-28 定稿）：审计正文只留元数据行；原图字节交 writer
    # 线程 JPG 高压缩重编码（原尺寸）后按 sha 去重存独立库——前端凭 sha 看图。
    try:
        if isinstance(data, dict) and writer is not None:
            for sha, mime, raw in _collect_images(data):
                writer.enqueue_image(sha, mime, raw, time.time())
    except Exception:
        log.warning("图片入队失败（不影响代理）", exc_info=True)

    span("received", {"path": request.url.path, "model": model,
                      "ip": request.client.host if request.client else ""})
    span("auth", {"api_key": key_row.get("id") if key_row else None, "ok": True})

    mon, new_model, explicit, degraded_reason = do_route(
        model, registry, default_host,
        excluded=gw.get("excluded"), strategy=gw.get("strategy"))
    if mon is None:
        span("route", {"error": "no available host", "model": model})
        _safe_record(gw, writer, request_id, key_row, request, model, "", "", 0,
                     503, 0, 0, None, time.time() - t0, 0, "no available host", spans,
                     req_preview=req_preview)
        resp = _err(503, "no available engine host for model %r"
                    "（模型亲和无匹配；跨模型降级默认关闭，见集群页路由策略）" % (model,))
        resp.headers["X-Request-Id"] = request_id
        return resp

    upstream = upstream_url(mon)
    host_id = mon.cfg.id
    if isinstance(data, dict) and new_model != model:
        data["model"] = new_model
    if normalize and isinstance(data, dict):
        data, changes = normalize_responses(data)
        if changes:
            span("normalize", {"changes": changes})
    if data is not None and (new_model != model or normalize):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")

    span("route", {"host": host_id, "upstream": upstream, "explicit": explicit,
                   "model": model, "new_model": new_model,
                   "degraded": degraded_reason})

    headers = [(k, v) for k, v in request.headers.items()
               if k.lower() not in HOP_BY_HOP]
    # 上游鉴权来自【主机配置】里的 engine.api_key，不是客户端带来的网关 key
    # （网关 key 已被 HOP_BY_HOP 拦掉，绝不外泄给引擎）。缺这一步，带鉴权的
    # NInfer/SGLang 会直接 401 invalid_api_key。
    headers += list(auth_headers(mon.cfg.engine.api_key).items())
    path = request.url.path
    attempt = 0
    retries = 0
    while True:
        client = httpx.AsyncClient(timeout=httpx.Timeout(CONNECT_TIMEOUT, read=READ_TIMEOUT))
        cm = client.stream(request.method, upstream + path, content=body, headers=headers)
        try:
            resp = await cm.__aenter__()
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                httpx.RemoteProtocolError, httpx.PoolTimeout) as e:
            await client.aclose()
            if attempt < MAX_RETRIES:
                retries += 1
                delay = _backoff(attempt)
                span("retry", {"attempt": attempt + 1, "error": type(e).__name__,
                               "wait": round(delay, 1)})
                log.warning("upstream %s unreachable (%s); retry %d/%d in %.1fs",
                            upstream, type(e).__name__, attempt + 1, MAX_RETRIES, delay)
                await asyncio.sleep(delay)
                attempt += 1
                continue
            _safe_record(gw, writer, request_id, key_row, request, model, host_id, host_id,
                          0, 502, 0, 0, None, time.time() - t0, retries,
                          "upstream error: %s" % e, spans, req_preview=req_preview)
            return _err(502, "proxy upstream error: %s" % e)

        if resp.status_code >= 500 and attempt < MAX_RETRIES:
            await resp.aread()
            await cm.__aexit__(None, None, None)
            await client.aclose()
            retries += 1
            delay = _backoff(attempt)
            span("retry", {"attempt": attempt + 1, "status": resp.status_code,
                           "wait": round(delay, 1)})
            log.warning("upstream %s %d; retry %d/%d in %.1fs",
                        upstream, resp.status_code, attempt + 1, MAX_RETRIES, delay)
            await asyncio.sleep(delay)
            attempt += 1
            continue

        # 最终响应：透明标注 served_by / degraded（docs/07 §1.2 不静默降级）
        span("forward", {"upstream": upstream, "status": resp.status_code})
        resp_headers = _resp_headers(resp)
        resp_headers["X-Served-By"] = host_id
        resp_headers["X-Request-Id"] = request_id
        if degraded_reason:
            resp_headers["X-Degraded"] = "1"
            resp_headers["X-Degraded-Reason"] = degraded_reason
        degraded_flag = 1 if degraded_reason else 0
        ctype = (resp.headers.get("content-type") or "").lower()

        if "text/event-stream" not in ctype:
            # 非流式：整体读取；JSON 响应注入 served_by/degraded 字段
            raw = await resp.aread()
            await cm.__aexit__(None, None, None)
            await client.aclose()
            total = time.time() - t0
            prompt_t, completion_t = _json_usage(raw)
            if "application/json" in ctype and degraded_reason:
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        obj["served_by"] = host_id
                        obj["degraded"] = True
                        obj["degraded_reason"] = degraded_reason
                        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                except Exception:
                    pass
            span("done", {"status": resp.status_code,
                          "tokens": prompt_t + completion_t,
                          "ms": round(total * 1000, 1)})
            _safe_record(gw, writer, request_id, key_row, request, model,
                          host_id, host_id, degraded_flag, resp.status_code,
                          prompt_t, completion_t, total * 1000.0, total,
                          retries, None, spans, req_preview=req_preview,
                          resp_preview=_resp_preview(raw))
            return Response(raw, status_code=resp.status_code,
                            headers=resp_headers,
                            media_type=resp.headers.get("content-type") or "application/octet-stream")

        # 流式：原样透传（gen 负责迭代 + 关闭 stream + 记录审计）
        usage = _SseUsage()
        state = {"ttft": None, "first": True}

        async def gen():
            try:
                async for chunk in resp.aiter_bytes():
                    if state["first"]:
                        state["ttft"] = time.time() - t0
                        state["first"] = False
                        span("ttft", {"ms": round(state["ttft"] * 1000, 1)})
                    yield chunk
                    try:
                        usage.feed(chunk)
                    except Exception:
                        pass  # 旁路解析失败：只丢 usage/预览，不断流
            finally:
                try:
                    await cm.__aexit__(None, None, None)
                finally:
                    await client.aclose()
                    total = time.time() - t0
                    ttft_ms = (state["ttft"] * 1000.0) if state["ttft"] is not None else None
                    span("done", {"status": resp.status_code,
                                  "tokens": usage.prompt + usage.completion,
                                  "ms": round(total * 1000, 1)})
                    _safe_record(gw, writer, request_id, key_row, request, model,
                                   host_id, host_id, degraded_flag, resp.status_code,
                                   usage.prompt, usage.completion, ttft_ms, total,
                                   retries, None, spans, req_preview=req_preview,
                                   resp_preview=usage.stored_text() or None)

        return StreamingResponse(gen(), status_code=resp.status_code,
                                 headers=resp_headers)


@router.post("/v1/responses")
async def responses(request: Request):
    body = await request.body()
    request_id = uuid.uuid4().hex
    key_row, err, status = _auth(request, body)
    if err:
        _reject(request, request_id, key_row, body, err, status)
        return err
    return await _proxy(request, body, normalize=True,
                        key_row=key_row, request_id=request_id)


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.body()
    request_id = uuid.uuid4().hex
    key_row, err, status = _auth(request, body)
    if err:
        _reject(request, request_id, key_row, body, err, status)
        return err
    return await _proxy(request, body, normalize=False,
                        key_row=key_row, request_id=request_id)


@router.get("/v1/models")
async def models(request: Request):
    request_id = uuid.uuid4().hex
    key_row, err, status = _auth(request)
    if err:
        _reject(request, request_id, key_row, None, err, status)
        return err
    gw = _gw(request)
    registry = gw.get("registry")
    excluded = gw.get("excluded") or set()
    mons = [m for m in registry.monitors.values()
            if _online(m) and m.cfg.id not in excluded] if registry else []
    # 逻辑模型名（basename，跨主机去重）：选模型不预设主机，由路由策略（亲和/LB）决策。
    # 需要显式指定主机时，客户端仍可发送 host/model（显式前缀路由，见 docs/07 §4）。
    merged, seen, errors = [], set(), []
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, read=10.0)) as client:
        for mon in mons:
            host_id = mon.cfg.id
            try:
                r = await client.get(upstream_url(mon) + "/v1/models",
                                     headers=auth_headers(mon.cfg.engine.api_key))
                if r.status_code != 200:
                    errors.append("%s: HTTP %d" % (host_id, r.status_code))
                    continue
                for item in (r.json().get("data") or []):
                    mid = item.get("id") or item.get("model") or item.get("name")
                    if not mid:
                        continue
                    base = str(mid).rsplit("/", 1)[-1].strip()
                    if not base:
                        continue
                    key = base.lower()
                    if key in seen:
                        # 同名模型在多台主机：合并 hosts（LB 候选池）
                        for e in merged:
                            if e["id"].lower() == key:
                                if host_id not in e["hosts"]:
                                    e["hosts"].append(host_id)
                                break
                        continue
                    seen.add(key)
                    logical = dict(item)
                    for f in ("id", "model", "name"):
                        if isinstance(logical.get(f), str):
                            logical[f] = base
                    logical["hosts"] = [host_id]
                    merged.append(logical)
            except Exception as e:
                errors.append("%s: %s" % (host_id, e))
    if not merged:
        return _err(502, "all upstreams unavailable: " + "; ".join(errors))
    return JSONResponse({"object": "list", "data": merged})


@router.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def passthrough(request: Request, path: str):
    """其余 /v1/* 路径原样透传（docs/07 §3.4）：鉴权 + 路由 + 审计，不规范化。

    注意：本 router 无 prefix，必须显式 /v1/ 前缀，否则会吃掉 /api/* 等所有路由。
    """
    body = await request.body()
    request_id = uuid.uuid4().hex
    key_row, err, status = _auth(request, body)
    if err:
        _reject(request, request_id, key_row, body, err, status)
        return err
    return await _proxy(request, body, normalize=False,
                        key_row=key_row, request_id=request_id)


def _online(mon) -> bool:
    try:
        return bool(engine_of(mon.snapshot()).get("online"))
    except Exception:
        return False
