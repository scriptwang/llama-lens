"""Engine 适配器基类：屏蔽推理引擎（llama.cpp / SGLang / 未来 vLLM）差异。

HostMonitor 只消费这里的统一接口：
- start()/stop()：采集生命周期（start 为长驻协程，由 HostMonitor 以 task 方式运行）
- online：引擎是否在线
- speeds() → (gen_tps, prompt_tps, source)
- build_block(host_metrics, gen, prompt, source) → 快照 engine/llama 块（统一 dict）
- ring_extras() → 引擎专属时序项，如 {"accept_length": 3.5}
- portal_extra(block) → 门户卡片附加字段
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
        """快照中的引擎块。llama_cpp 引擎返回的 dict 与旧 snap["llama"] 完全同形；
        其他引擎额外携带引擎专属字段，snap["llama"] 由 HostMonitor 生成兼容副本。"""
        raise NotImplementedError

    def portal_extra(self, block: Dict[str, Any]) -> Dict[str, Any]:
        """门户摘要（portal_summary）的附加字段。"""
        return {}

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
        return block
