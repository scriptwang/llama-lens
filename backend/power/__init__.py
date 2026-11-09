"""功耗模块：整机功耗估算 + 空闲判定 + 夜间策略调度 + WOL 唤醒 + 夜间报告。

能力迁移自 idlehub（家庭机房单机工具），寄生在 LLMLens 现有采集流上：
不重复 SSH 采集，直接读 SshPoller 共享输出。详见 docs/02。
"""
from .policy import PowerScheduler
from .api import router

__all__ = ["PowerScheduler", "router"]
