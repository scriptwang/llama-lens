"""Engine 适配器基类：屏蔽推理引擎（llama.cpp / SGLang / 未来 vLLM）差异。

HostMonitor 只消费这里的统一接口：
- start()/stop()：采集生命周期（start 为长驻协程，由 HostMonitor 以 task 方式运行）
- online：引擎是否在线
- speeds() → (gen_tps, prompt_tps, source)
- build_block(host_metrics, gen, prompt, source) → 快照 engine/llama 块（统一 dict）
- ring_extras() → 引擎专属时序项，如 {"accept_length": 3.5}
- portal_extra(block) → 门户卡片附加字段
- task_history() → (请求明细列表, 日志可用)；仅日志解析引擎有数据
- process_flags → 进程命令行解析结果（注入 host_metrics.process.flags）

兼容 Python 3.9。
"""
from typing import Any, Dict, Optional, Tuple

from .spec import EngineSpec, get_spec


class EngineAdapter:
    type_name = ""
    display_name = ""

    # 引擎专属字段 → 统一字段的映射（子类声明；归一化在 snapshot_block 内完成，
    # 上层因此不需要知道任何引擎专属键名）
    queue_key: str = ""                              # 例：sglang 的队列在 "requests" 下
    spec_accept_path: Tuple[str, ...] = ()           # 例：llama 接受率在 ("log","mtp","acceptance")

    def __init__(self, cfg, events, ssh, ring):
        self.cfg = cfg
        self.events = events
        self.ssh = ssh
        self.ring = ring

    @property
    def online(self) -> bool:
        return False

    async def start(self) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        raise NotImplementedError

    def speeds(self) -> Tuple[float, float, str]:
        """(gen_speed_tps, prompt_speed_tps, source)；source ∈ {"log", "api"}。"""
        return 0.0, 0.0, "api"

    def ring_extras(self) -> Optional[Dict[str, float]]:
        """本引擎写入 llama 环形缓冲的附加时序项（无则 None）。"""
        return None

    def build_block(self, host_metrics: Dict[str, Any], gen: float,
                    prompt: float, source: str) -> Dict[str, Any]:
        """快照中的引擎块（唯一出口 snap["engine"]）。
        引擎专属字段保留原名，统一字段由 snapshot_block() 补齐（display/capabilities/…）。"""
        raise NotImplementedError

    def portal_extra(self, block: Dict[str, Any]) -> Dict[str, Any]:
        """门户摘要（portal_summary）的附加字段。"""
        return {}

    def task_history(self) -> Tuple[list, bool]:
        """已完成请求明细（旧→新）+ 日志是否可用。

        只有解析引擎日志的适配器（llama.cpp）有明细；其余引擎返回 ([], False)。
        上层按能力判断，不看引擎名（API /hosts/{id}/tasks 走这里）。
        """
        return [], False

    @property
    def process_flags(self) -> Dict[str, Any]:
        return {}

    # ------------------------------------------------------------------
    # 快照块归一化（P2a）：适配器只写引擎专属形状，本方法补齐上层需要的统一字段：
    #   display / capabilities / queue / speculative.accept_rate
    # 上层（alerts/events/history/api/gateway/前端）只消费统一字段。
    # ------------------------------------------------------------------
    @property
    def spec(self) -> EngineSpec:
        return get_spec(self.type_name)

    def snapshot_block(self, host_metrics: Dict[str, Any], gen: float,
                       prompt: float, source: str) -> Dict[str, Any]:
        block = self.build_block(host_metrics, gen, prompt, source)
        sp = self.spec
        block.setdefault("type", sp.type)
        block["display"] = sp.display
        block["capabilities"] = sorted(sp.capabilities)

        # 统一队列块（无该能力的引擎不会写入 → 上层按存在性判断，不看引擎名）
        if not block.get("queue") and self.queue_key:
            q = block.get(self.queue_key)
            if isinstance(q, dict) and q:
                block["queue"] = dict(q)

        # 统一投机解码接受率（llama 从日志 mtp 取；sglang 自带 speculative 块）
        if self.spec_accept_path:
            cur: Any = block
            for key in self.spec_accept_path:
                cur = cur.get(key) if isinstance(cur, dict) else None
                if cur is None:
                    break
            if cur is not None:
                spec_blk = block.get("speculative")
                if not isinstance(spec_blk, dict):
                    spec_blk = {}
                    block["speculative"] = spec_blk
                spec_blk.setdefault("kind", "mtp")
                spec_blk.setdefault("accept_rate", float(cur))

        # 上下文语义：ctx 占用（llama 类）还是 kv 池占用（sglang/ninfer/vllm 类）。
        # 前端标题与口径按 kind 判断，不再 if 引擎名。
        ctx_blk = block.get("ctx")
        if isinstance(ctx_blk, dict):
            ctx_blk.setdefault("kind", sp.ctx_kind)

        # 投机解码形态：accept_rate（百分比，前端用仪表 + mtp 阈值）优先；
        # 只有 accept_length（tok/step）时用条形卡。两者都没有 → 按 mtp 口径占位。
        spec_blk = block.get("speculative")
        if isinstance(spec_blk, dict) and not spec_blk.get("kind"):
            if spec_blk.get("accept_rate") is not None:
                spec_blk["kind"] = "mtp"
            elif spec_blk.get("accept_length") is not None:
                spec_blk["kind"] = "accept_length"
            else:
                spec_blk["kind"] = "mtp"

        # 进程卡片标题与匹配方式取自该主机配置（process_cmdline / process_name），而非引擎名
        cfg = getattr(self, "cfg", None)
        cmdline = getattr(cfg, "process_cmdline", "") or ""
        comm = getattr(cfg, "process_name", "") or ""
        if cmdline or comm:
            block["process_match"] = cmdline or comm
            block["process_match_kind"] = "cmdline" if cmdline else "comm"
        return block
