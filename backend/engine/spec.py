"""引擎规格注册表：把散落在 config/hostsync/alerts/hosts 里的引擎知识收敛到一处。

新增引擎 = 在 SPECS 注册一条 + 写一个 EngineAdapter 子类。
上层禁止比较引擎名字符串，一律 get_spec(etype) / adapter.has_cap()。

接口面依据（2026-10-09 实查官方文档，非推测）：
- llama.cpp llama-server：/slots /props /v1/models；日志进 journal
- SGLang：/v1/loads /get_server_info /get_model_info /v1/models
- NInfer（Neroued/ninfer）：GET /health {"status":"ok"}、GET /metrics（Prometheus，ninfer_* 指标族）、
  GET /v1/models；进程 ninfer-serve；默认端口 8080；制品 .ninfer；Chat 响应带 llama.cpp 兼容 timings
- vLLM：/v1/models、/metrics（vllm:* 指标族）
- Strata（Niko1221/Strata）：默认端口 8080、/v1 + /v1/messages + /v1/responses、日志 strata-<model>.log；
  2026-11-09 2080ai 实抓：/health 免 key（含 service 自证）、/metrics 是 JSON（engine/live/requests/totals）、
  /slots /props /v1/models 需 Bearer key、进程 strata-host
- Basalt（jesdga95/basalt，fork 自 Strata）：同一 serve 层（源码 handler.py/service.py 与 Strata 同形），
  /health 的 service=basalt；需 Blackwell(sm_120)，本仓库未实机验证
兼容 Python 3.9。
"""
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Optional, Tuple

from .caps import (
    CAP_CACHE_HIT, CAP_CHAT_PROXY, CAP_CONTEXT, CAP_METRICS_SCRAPE, CAP_MODEL_INFO, CAP_MODEL_INVENTORY,
    CAP_ONLINE, CAP_QUEUE, CAP_SLOTS, CAP_SPEED, CAP_SPECULATIVE, CAP_TASK_LOG, validate_caps,
    CTX_KIND_CTX, CTX_KIND_KV,
)

# 指标来源形态（决定适配器怎么写）
SRC_JSON = "json"              # 引擎专属 JSON 端点（llama /slots、sglang /v1/loads）
SRC_PROMETHEUS = "prometheus"  # GET /metrics 计数器/仪表
SRC_LOG = "log"                # 日志解析（journal 或文件）
SRC_RESPONSE = "response"      # 响应内 timings 扩展（ninfer/llama.cpp）
SRC_UNKNOWN = "unknown"        # 未探明（新接入引擎的初始状态，探测后改 SRC_JSON 等）


@dataclass(frozen=True)
class Probe:
    """探活与连通性测试规格：上层不再 if 引擎决定路径。"""
    path: str
    ok_status: int = 200
    # 可选：JSON 字段判据（如 ninfer /health 返回 {"status":"ok"}，503 表示不可用）
    json_field: Optional[str] = None
    json_equals: Optional[str] = None
    # 可选：探活成功后顺带取版本（连通性测试展示用）
    version_field: Optional[str] = None


@dataclass(frozen=True)
class ProcessSpec:
    """进程识别：comm 精确名（内核截断到 15 字符）或 cmdline 固定串。"""
    comm: str = ""
    cmdline: str = ""


@dataclass(frozen=True)
class EngineSpec:
    type: str
    display: str
    default_port: int
    probe: Probe                          # 在线判据（poller 用）
    process: ProcessSpec
    unit_hint: str                      # systemd unit 建议名（用户可覆盖）
    metrics_source: str                 # SRC_* 之一
    capabilities: FrozenSet[str]
    info: Optional[Probe] = None          # 连通性测试/版本探测（可与在线判据不同）
    ctx_kind: str = CTX_KIND_CTX          # 上下文语义：ctx 占用 / kv 池占用（前端标题与告警口径）
    model_globs: Tuple[str, ...] = ()   # 模型清单扫描 glob（空=不支持文件扫描）
    model_switchable: bool = False      # 清单是否支持一键切换（改启动参数）
    model_arg_flags: Tuple[str, ...] = ()   # 切换时改写的参数（llama: ("-m","--mmproj")）
    log_glob: str = ""                  # 引擎自带日志文件 glob（非 journal 场景）
    notes: str = ""

    def __post_init__(self):
        object.__setattr__(self, "capabilities", validate_caps(self.capabilities))


SPECS: Dict[str, EngineSpec] = {
    "llama_cpp": EngineSpec(
        type="llama_cpp",
        display="llama.cpp",
        default_port=8080,
        # /slots 单独即可判在线（模型未加载 503 / 宕机连接失败），无需再发 /health
        probe=Probe(path="/slots"),
        process=ProcessSpec(comm="llama-server"),
        unit_hint="llama-server.service",
        metrics_source=SRC_JSON,
        capabilities=frozenset({
            CAP_ONLINE, CAP_MODEL_INFO, CAP_SPEED, CAP_CONTEXT, CAP_SLOTS,
            CAP_SPECULATIVE, CAP_TASK_LOG, CAP_MODEL_INVENTORY, CAP_CHAT_PROXY,
        }),
        info=Probe(path="/health"),
        model_globs=(".gguf",),
        model_switchable=True,
        model_arg_flags=("-m", "--mmproj"),
    ),
    "sglang": EngineSpec(
        type="sglang",
        display="SGLang",
        default_port=30000,
        probe=Probe(path="/v1/loads", version_field="version"),
        info=Probe(path="/v1/loads", version_field="version"),
        ctx_kind=CTX_KIND_KV,
        process=ProcessSpec(cmdline="sglang serve"),
        unit_hint="sglang.service",
        metrics_source=SRC_JSON,
        capabilities=frozenset({
            CAP_ONLINE, CAP_MODEL_INFO, CAP_SPEED, CAP_CONTEXT, CAP_QUEUE,
            CAP_SPECULATIVE, CAP_CHAT_PROXY, CAP_CACHE_HIT,
        }),
    ),
    "ninfer": EngineSpec(
        type="ninfer",
        display="NInfer",
        default_port=8080,
        probe=Probe(path="/health", json_field="status", json_equals="ok", version_field="version"),
        info=Probe(path="/health", version_field="version"),
        ctx_kind=CTX_KIND_CTX,   # 会话口径取 /slots 逐槽 n_prompt_tokens（2026-11-13 实测）；
                                 # kv gauge 是池分配量（准入即整池划拨），只进 kv 块
        process=ProcessSpec(comm="ninfer-serve", cmdline="ninfer-serve"),
        unit_hint="ninfer.service",
        metrics_source=SRC_PROMETHEUS,
        capabilities=frozenset({
            CAP_ONLINE, CAP_MODEL_INFO, CAP_SPEED, CAP_CONTEXT, CAP_QUEUE, CAP_SLOTS,
            CAP_SPECULATIVE, CAP_CHAT_PROXY, CAP_METRICS_SCRAPE, CAP_MODEL_INVENTORY,
        }),
        model_globs=(".ninfer",),
        model_switchable=False,   # 制品在启动时固定 GPU 驻留，切换=重启进程，不做
        log_glob="*.log",
        notes="单卡单模型 1-8 执行道；/metrics 为冒号命名空间 Prometheus"
              "（llamacpp: 兼容族 + ninfer: 自有族，2026-10-09 tvai 实测；"
              "2026-11-13 复测 /metrics 已需 key；kv_cache_* = 池分配量非会话占用，"
              "会话占用走 /slots n_prompt_tokens）",
    ),
    "vllm": EngineSpec(
        type="vllm",
        display="vLLM",
        default_port=8000,
        probe=Probe(path="/v1/models"),
        info=Probe(path="/v1/models", version_field="version"),
        ctx_kind=CTX_KIND_KV,
        process=ProcessSpec(cmdline="vllm serve"),
        unit_hint="vllm.service",
        metrics_source=SRC_PROMETHEUS,
        capabilities=frozenset({
            CAP_ONLINE, CAP_MODEL_INFO, CAP_SPEED, CAP_CONTEXT, CAP_QUEUE,
            CAP_SPECULATIVE, CAP_CHAT_PROXY, CAP_METRICS_SCRAPE, CAP_CACHE_HIT,
        }),
        notes="vllm:* 指标族（num_requests_running/waiting、gpu_cache_usage_perc、spec_decode_*）",
    ),
    "strata": EngineSpec(
        type="strata",
        display="Strata",
        default_port=8080,
        # 2026-11-09 2080ai.lan:8080（Strata 0.1.58）实抓：/health 免 key 返回
        # {"status":"ok",…,"service":"strata"}；/v1/models /slots /props /metrics 均需 Bearer key
        probe=Probe(path="/health", json_field="status", json_equals="ok"),
        info=Probe(path="/v1/models"),
        ctx_kind=CTX_KIND_CTX,
        process=ProcessSpec(comm="strata-host", cmdline="strata"),
        unit_hint="strata.service",
        metrics_source=SRC_JSON,
        capabilities=frozenset({
            CAP_ONLINE, CAP_MODEL_INFO, CAP_SPEED, CAP_CONTEXT, CAP_SLOTS, CAP_QUEUE,
            CAP_SPECULATIVE, CAP_CHAT_PROXY, CAP_CACHE_HIT,
        }),
        # 模型是「pack 目录 + GGUF 分片」，没有可改写 -m 的单文件（切换 = 改 Strata config）
        model_globs=(),
        model_switchable=False,
        log_glob="strata-*.log",
        notes="实机验证（2026-11-09 2080ai，unit strata-iq3-2p，--parallel 2）：/metrics 是 JSON"
              "（engine/live/requests/totals），非 Prometheus；任务级日志是 [server] key=value 行，"
              "无对应解析器 → 不声明 task_log",
    ),
    "basalt": EngineSpec(
        type="basalt",
        display="Basalt",
        default_port=8080,
        # 依据 jesdga95/basalt@main 源码（README 明说 fork 自 Strata）：serve/handler.py 路由 =
        # /health /api/health /metrics /slots /props /status /v1/models /models /v1/status；
        # /health 的 service=basalt 为免凭据自证。
        # 注意：路由同源 ≠ 返回同形。2026-11-10 11:07 实抓 tvai（Basalt 0.3.0）：
        # /metrics 没有 totals / conversation_cache，live.slots 是 {total,active,queue_depth}
        # 汇总而非逐槽数组，但 /slots 比 Strata 多 ctx_used / state / drafts_*。
        # 逐键差异见 strata.py 模块 docstring，适配器按「谁给了用谁」取数。
        probe=Probe(path="/health", json_field="status", json_equals="ok"),
        info=Probe(path="/v1/models"),
        ctx_kind=CTX_KIND_CTX,
        process=ProcessSpec(comm="basalt-host", cmdline="basalt serve"),
        unit_hint="basalt.service",
        metrics_source=SRC_JSON,
        capabilities=frozenset({
            CAP_ONLINE, CAP_MODEL_INFO, CAP_SPEED, CAP_CONTEXT, CAP_SLOTS, CAP_QUEUE,
            CAP_SPECULATIVE, CAP_CHAT_PROXY, CAP_CACHE_HIT,
        }),
        model_globs=(".basalt",),
        model_switchable=False,
        log_glob="basalt*.log",
        notes="fork 自 Strata，HTTP 面同源（2026-11-09 读源码 serve/handler.py + service.py）；"
              "需 Blackwell(sm_120)+CUDA13，本仓库未实机验证 → 字段缺失一律按 None 处理（不猜）",
    ),
}


# 未显式配置引擎时的默认类型（DB 列默认值与 Python 侧默认值的单一真相）
# 探测结论出来之前的**占位规格**（只决定探活路径与默认端口），不是引擎身份兜底：
# auto 主机先按 llama.cpp 这层最通用的面探活，探测出结论立刻由 _swap_engine 换掉。
# 2026-11-12 起从 DEFAULT_ENGINE_TYPE 改名——原名让人以为「认不出就当 llama.cpp」，
# 而那正是 ninfer 在 tvai 被认成 llama-cpp 时，占位与误判搅在一起的地方。
PLACEHOLDER_ENGINE_TYPE = "llama_cpp"

# 「不指定类型，按端口探测」的哨兵值（2026-11-10 用户裁决：一个端口只可能跑一个引擎，
# 类型不该由人手选，见 engine/detect.py）。它**不是** SPECS 的一条，因此 get_spec 会拒绝它：
# 所有拿规格的地方必须先由 monitor/接口把 auto 解析成具体类型，别把哨兵往下传。
AUTO_TYPE = "auto"


def is_auto(etype: str) -> bool:
    return (etype or "").strip().lower() == AUTO_TYPE


def get_spec(etype: str) -> EngineSpec:
    spec = SPECS.get((etype or "").strip().lower())
    if spec is None:
        if is_auto(etype):
            raise ValueError("engine.type=auto 必须先探测成具体类型再取规格（见 engine/detect.py）")
        raise ValueError("未知引擎类型: %s（支持: %s）" % (etype, ", ".join(sorted(SPECS))))
    return spec


def known_types() -> Tuple[str, ...]:
    """可手动指定的具体引擎类型（不含 auto）。"""
    return tuple(sorted(SPECS))


def type_choices() -> Tuple[str, ...]:
    """接口/表单接受的值：具体类型 + auto。"""
    return (AUTO_TYPE,) + known_types()


def default_port(etype: str, engine_port: int = 0) -> int:
    """该主机实际该用的引擎端口：显式端口优先，0 = 用规格默认端口。

    auto 也回答得了：探测还没跑，只能按占位规格（默认引擎）给一个端口，
    这也是采集器、【检测】按钮、网关拼 URL 时必须共用的同一规则——两边算法不一致
    就会出现「面板说在线、网关打过去 502」。
    """
    return int(engine_port or 0) or placeholder_spec_for(etype).default_port


def placeholder_spec_for(etype: str) -> EngineSpec:
    """把 auto 解析成"探测之前该用哪条规格"，其余类型原样取规格。

    auto 不是 SPECS 的一条，get_spec('auto') 会抛错（有意如此）：任何要拿端口/单位
    兜底值的地方都得先过这里，别把哨兵往下传。
    """
    return get_spec(PLACEHOLDER_ENGINE_TYPE) if is_auto(etype) else get_spec(etype)


def capabilities_of(etype: str) -> FrozenSet[str]:
    return get_spec(etype).capabilities
