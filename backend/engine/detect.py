"""按端口识别推理引擎（engine_type=auto 的实现）。

动机（2026-11-10 用户裁决）：同一台主机的 8080 端口今天跑 Strata、明天可能换 ninfer，
靠人在表单里选类型必然对不上；而**一个端口只可能跑一个引擎**，能力强的机器要在
8080 跑 ninfer、8081 跑 strata，就多登记一条主机。所以判定维度是 **(地址, 端口)**，
类型由探测得出，不由人猜。

判据强度（先强后弱，只用引擎自报的东西，绝不外推）：

1. `GET /health` 的 `service` 字段 —— Strata / Basalt 会直接自报
   （2026-11-09 2080ai、2026-11-10 tvai 实抓，免鉴权）。这是唯一不会误判的判据，排第一。
2. `GET /metrics` 的指标族前缀 —— `vllm:` → vLLM、`ninfer_` → NInfer、`sglang:` → SGLang
   （依 2026-10-09 官方文档面；本机没有 vLLM / NInfer 实例，这两条未实机复验，
   命中时证据串会写明是前缀判定，便于事后核对）。
3. SGLang 专属端点 —— `/get_server_info`、`/v1/loads`（文档面）。
4. llama.cpp —— `/props` 有 total_slots / model_alias / default_generation_settings
   且 `/slots` 是数组。Strata/Basalt 也模仿了 /props+/slots，但它们在第 1 步就被认走，
   不会走到这里。
5. 只命中 `/v1/models`（OpenAI 兼容层，各家都有）→ **判不出，返回 None**。
   把未知当 llama.cpp 是这套面板早年最大的错误来源，宁可显示「未识别」。

兼容 Python 3.9。
"""
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .httpbase import EngineHttp
from .spec import SPECS

log = logging.getLogger("llmlens.engine.detect")

# /health 的 service 自证 → 类型（与 strata.py 的 SERVICE_OF_TYPE 同一事实源）
SERVICE_TYPES = {"strata": "strata", "basalt": "basalt"}

# Prometheus 指标族前缀 → 类型（顺序无关，取第一个命中的前缀）
PROM_PREFIXES = (("vllm:", "vllm"), ("ninfer_", "ninfer"), ("sglang:", "sglang"))

# SGLang 独有端点（文档面：/get_server_info /get_model_info /v1/loads）
SGLANG_ONLY_PATHS = ("/get_server_info", "/v1/loads")


@dataclass(frozen=True)
class Detection:
    """一次成功识别：类型 + 怎么认出来的（证据要能给人看，别只给结论）。"""
    type: str
    evidence: str
    # 探测过程访问过的端点与结果，排障用（哪个端点 404、哪个 401 一目了然）
    trace: Tuple[str, ...] = ()


def _looks_like_sglang(data: Any) -> bool:
    """SGLang 的 server_info / loads 有它自己的键，不与 llama 家族重合。"""
    if not isinstance(data, dict):
        return False
    keys = ("schedule_policy", "page_size", "max_running_requests", "scheduling_policy",
            "internal_states", "load")
    return any(k in data for k in keys)


def _looks_like_llama_props(data: Any) -> bool:
    """llama-server 的 /props 形状（Strata/Basalt 也照抄了这份，见模块 docstring 第 4 条）。"""
    if not isinstance(data, dict):
        return False
    return ("total_slots" in data or "model_alias" in data) and "default_generation_settings" in data


def _prom_type(text: str) -> Tuple[Optional[str], Optional[str]]:
    """在 Prometheus 文本里找引擎指标族前缀。"""
    for prefix, etype in PROM_PREFIXES:
        if prefix in text:
            return etype, "指标族前缀 %s" % prefix
    return None, None


async def detect_engine(http: EngineHttp) -> Optional[Detection]:
    """探测 (host, port) 上跑的是哪种引擎；判不出返回 None（不猜）。

    只用免鉴权或一次请求就能定性的端点，顺序按判据强度排；每步都记 trace。
    """
    trace: List[str] = []

    # 1) /health 自报 service（最强，且 Strata/Basalt 免 key）
    ok, status, data = await http.get("/health")
    if ok and isinstance(data, dict):
        svc = str(data.get("service") or "").strip().lower()
        trace.append("/health→%s(service=%s)" % (status, svc or "无"))
        if svc in SERVICE_TYPES:
            etype = SERVICE_TYPES[svc]
            return Detection(etype, "/health 自报 service=%s" % svc, tuple(trace))
    else:
        trace.append("/health→%s" % status)
        if status is None:
            # status=None 是传输层失败（连不上 / 没人监听），不是 404。
            # 端口上没人应答就没必要再问五个端点：表单【检测】按钮等 6 次连接超时
            # （实测 18s）除了让人怀疑面板坏了没有任何用处。
            log.info("端口无响应，跳过后续探测：%s", " ".join(trace))
            return None

    # 2) /metrics 前缀（vLLM / NInfer / SGLang 都在 Prometheus 里自报家门）
    ok_t, text = await http.get_text("/metrics")
    if ok_t and text:
        etype, why = _prom_type(text)
        trace.append("/metrics→文本 %d 字节" % len(text))
        if etype:
            return Detection(etype, "/metrics %s（未实机复验的文档面判据）" % why, tuple(trace))
    else:
        trace.append("/metrics→无")

    # 3) SGLang 独有端点
    for path in SGLANG_ONLY_PATHS:
        ok2, st2, d2 = await http.get(path)
        trace.append("%s→%s" % (path, st2))
        if ok2 and _looks_like_sglang(d2):
            return Detection("sglang", "%s 返回 SGLang 专属键" % path, tuple(trace))

    # 4) llama.cpp：/props 形状 + /slots 数组
    ok_p, st_p, props = await http.get("/props")
    trace.append("/props→%s" % st_p)
    if ok_p and _looks_like_llama_props(props):
        ok_s, st_s, slots = await http.get("/slots")
        trace.append("/slots→%s" % st_s)
        if ok_s and isinstance(slots, list):
            return Detection("llama_cpp",
                             "/props(total_slots/model_alias) + /slots 数组",
                             tuple(trace))

    # 5) 只剩 OpenAI 兼容层 → 判不出
    ok_m, st_m, models = await http.get("/v1/models")
    trace.append("/v1/models→%s" % st_m)
    if ok_m and isinstance(models, dict) and models.get("data"):
        log.info("端口有 OpenAI 兼容层但认不出引擎类型，trace=%s", " ".join(trace))
        return None
    return None


async def detect_endpoint(host: str, port: int, api_key: Optional[str] = None,
                          timeout: float = 3.0) -> Optional[Detection]:
    """给表单/接口用：对指定 (host, port) 单独探测一次。"""
    http = EngineHttp(host, port, timeout=timeout, api_key=api_key)
    try:
        return await detect_engine(http)
    finally:
        await http.close()


def display_of(etype: str) -> str:
    spec = SPECS.get(etype)
    return spec.display if spec else etype


__all__ = ["Detection", "detect_engine", "detect_endpoint", "SERVICE_TYPES", "display_of"]
