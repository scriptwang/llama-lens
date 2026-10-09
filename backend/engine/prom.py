"""Prometheus 文本解析（纯标准库，不引第三方依赖）。

用途：NInfer /metrics（ninfer_* 指标族）与 vLLM /metrics（vllm:* 指标族）。
只覆盖面板需要的三类：counter / gauge / histogram（histogram 只取 _sum 与 _count）。

注意：counter 在引擎重启后归零，任何"速度"计算必须走 counter_delta()，
否则会得到负值或巨大假峰值（SGLang decode_moments 已踩过同类坑）。
兼容 Python 3.9。
"""
import math
import re
from typing import Dict, List, Optional, Tuple

# name{label="v",other="w"} 1.23 [exemplar...]
_LINE = re.compile(r'^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?P<labels>\{[^}]*\})?\s+(?P<value>[^\s]+)')
_LABEL = re.compile(r'(?P<k>[a-zA-Z_][a-zA-Z0-9_]*)="(?P<v>(?:[^"\\]|\\.)*)"')

# {name: [(labels, value), ...]}
Metrics = Dict[str, List[Tuple[Dict[str, str], float]]]


def parse(text: str) -> Metrics:
    """解析 Prometheus exposition 文本；无法解析的行静默跳过（上游格式变化不应炸采集）。"""
    out: Metrics = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        try:
            value = float(m.group("value"))
        except ValueError:
            continue
        if math.isnan(value):
            continue
        labels: Dict[str, str] = {}
        lab = m.group("labels")
        if lab:
            for lm in _LABEL.finditer(lab[1:-1]):
                labels[lm.group("k")] = lm.group("v").replace('\\"', '"').replace("\\n", "\n")
        out.setdefault(m.group("name"), []).append((labels, value))
    return out


def gauge(metrics: Metrics, name: str, **labels: str) -> Optional[float]:
    """取单个仪表/计数器值。多标签序列未指定标签时求和（多 rank / 多模型场景）。"""
    series = metrics.get(name)
    if not series:
        return None
    if labels:
        want = {str(k): str(v) for k, v in labels.items()}
        vals = [v for ls, v in series if all(ls.get(k) == w for k, w in want.items())]
    else:
        vals = [v for _, v in series]
    if not vals:
        return None
    return sum(vals) if len(vals) > 1 else vals[0]


def histogram_rate(metrics: Metrics, prefix: str) -> Optional[Tuple[Optional[float], Optional[float]]]:
    """histogram 的均值口径：(sum/count) 差值由调用方做；这里只返回当前 sum 与 count。"""
    s = gauge(metrics, prefix + "_sum")
    c = gauge(metrics, prefix + "_count")
    return s, c


def counter_delta(prev: Optional[float], cur: Optional[float]) -> Optional[float]:
    """计数器差分；检测到回退（引擎重启/进程重建）返回 None 表示基线失效，调用方应重置基线。"""
    if prev is None or cur is None:
        return None
    if cur < prev:
        return None
    return cur - prev


def rate(prev: Optional[float], cur: Optional[float], dt: float) -> Optional[float]:
    """计数器速率：(cur-prev)/dt；基线失效或 dt<=0 返回 None。"""
    if dt <= 0:
        return None
    d = counter_delta(prev, cur)
    return None if d is None else d / dt
