"""Engine 适配层工厂：HostConfig.engine.type → 对应 EngineAdapter。

适配器采用**惰性导入**：本模块被 backend/config.py 间接引用（engine.spec），
若在包导入期就 import 适配器，适配器里的 `from ..config import ...` 会形成循环导入。

新增引擎（如 vLLM）只需：实现 EngineAdapter 子类 + 在 _ADAPTERS 注册一行。
兼容 Python 3.9。
"""
from typing import Dict, Type

from .base import EngineAdapter
from .spec import SPECS, get_spec, known_types

# type → "module:ClassName"（惰性解析）
_ADAPTERS: Dict[str, str] = {
    "llama_cpp": ".llama_cpp:LlamaCppEngine",
    "sglang": ".sglang:SglangEngine",
    "ninfer": ".ninfer:NinferEngine",
    "vllm": ".vllm:VllmEngine",
    "strata": ".strata:StrataEngine",
    "basalt": ".strata:BasaltEngine",   # fork 自 Strata，HTTP 面同源 → 共用实现
}

_loaded: Dict[str, Type[EngineAdapter]] = {}


def _resolve(ref: str) -> Type[EngineAdapter]:
    mod_name, cls_name = ref.split(":", 1)
    from importlib import import_module
    mod = import_module(mod_name, package=__name__)
    return getattr(mod, cls_name)


def register_engine(type_name: str, ref: str) -> None:
    """第三方/后续引擎注册入口：_ADAPTERS 与 SPECS 同时登记。"""
    _ADAPTERS[type_name] = ref
    _loaded.pop(type_name, None)


def create_engine(cfg, events, ssh, ring) -> EngineAdapter:
    etype = cfg.engine.type
    spec = get_spec(etype)              # 未知引擎在这里直接报错（单一真相：SPECS）
    ref = _ADAPTERS.get(spec.type)
    if ref is None:
        raise ValueError("引擎 %s 已在规格表登记但缺少适配器实现（%s）" % (spec.type, ", ".join(sorted(_ADAPTERS))))
    cls = _loaded.get(spec.type)
    if cls is None:
        cls = _resolve(ref)
        _loaded[spec.type] = cls
    return cls(cfg, events, ssh, ring)


__all__ = ["EngineAdapter", "SPECS", "create_engine", "get_spec", "known_types", "register_engine"]
