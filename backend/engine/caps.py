"""引擎能力常量：上层（告警/事件/历史/API/网关/试玩/前端）按能力决策，不按引擎名决策。

约定：
- 能力是「这个引擎实例能给出什么数据」的自描述声明，随快照下发（snap["engine"]["capabilities"]）。
- 上层禁止出现 `engine_type == "xxx"` 分支；需要差异时用 has_cap()。
- 缺能力 → 上层隐藏/置灰，绝不硬造数据。
兼容 Python 3.9。
"""
from typing import FrozenSet, Iterable

# --- 核心能力（所有引擎必须声明 CAP_ONLINE）---
CAP_ONLINE = "online"                # 引擎在线探活
CAP_MODEL_INFO = "model_info"        # 模型名/路径/参数量/量化/上下文上限
CAP_SPEED = "speed"                  # 生成速度 + 预填充速度（来源不限）
CAP_CONTEXT = "context"              # 上下文或 KV 占用（kind: ctx | kv）

# --- 引擎专属形态能力（有则展示，无则隐藏）---
CAP_SLOTS = "slots"                  # 并发槽位明细（llama.cpp /slots）
CAP_QUEUE = "queue"                  # 队列/执行道（sglang waiting、ninfer running/waiting/paused、vllm waiting）
CAP_SPECULATIVE = "speculative"      # 投机解码（llama MTP 接受率 / sglang accept_length / ninfer MTP·DFlash / vllm spec_decode）
CAP_TASK_LOG = "task_log"            # 任务级日志状态机（llama journal；ninfer JSONL 可选）
CAP_MODEL_INVENTORY = "model_inventory"   # 模型清单（可切换由 spec.model_switchable 决定）
CAP_CHAT_PROXY = "chat_proxy"        # OpenAI 兼容试玩/压测代理
CAP_METRICS_SCRAPE = "metrics_scrape"     # Prometheus /metrics 抓取
CAP_CACHE_HIT = "cache_hit"             # 上下文缓存命中率（vLLM prefix_cache 计数差分 / SGLang·Strata 自报 gauge）

ALL_CAPS = frozenset({
    CAP_ONLINE, CAP_MODEL_INFO, CAP_SPEED, CAP_CONTEXT, CAP_SLOTS, CAP_QUEUE,
    CAP_SPECULATIVE, CAP_TASK_LOG, CAP_MODEL_INVENTORY, CAP_CHAT_PROXY, CAP_METRICS_SCRAPE,
    CAP_CACHE_HIT,
})

# 快照 context 块的两种口径（前端文案与阈值语义不同，但都是"占用百分比"）
CTX_KIND_CTX = "ctx"     # llama.cpp：n_ctx 占用
CTX_KIND_KV = "kv"       # sglang / ninfer / vllm：KV 池占用


def validate_caps(caps: Iterable[str]) -> FrozenSet[str]:
    """能力集合合法性校验：未知能力直接报错（防止拼错导致能力静默失效）。"""
    s = frozenset(caps)
    unknown = s - ALL_CAPS
    if unknown:
        raise ValueError("未知引擎能力: %s（合法: %s）" % (", ".join(sorted(unknown)), ", ".join(sorted(ALL_CAPS))))
    if CAP_ONLINE not in s:
        raise ValueError("引擎能力必须包含 %s" % CAP_ONLINE)
    return s
