"""引擎 HTTP 采集骨架：fast/slow 双循环 + 退避重连 + 单周期异常隔离 + 鉴权。

现有 llama_api.LlamaPoller 与 engine/sglang.py 各写了一套同样的骨架；新引擎（ninfer/vllm）
先用本骨架，sglang 在 P2/P5 迁移进来，避免"每加一个引擎重写一套循环"。

设计约束（沿用已验证行为）：
- 单周期异常（畸形 JSON、超时）不能杀死采集任务；
- 连续失败指数退避（上限 30s，覆盖引擎重启 ~31s 窗口）；
- 停止限时，不阻塞事件循环。
兼容 Python 3.9。
"""
import asyncio
import logging
from typing import Any, Dict, Optional, Tuple

import httpx

log = logging.getLogger("llmlens.engine.http")

MAX_BACKOFF_S = 30.0
AUTH_RETRY_S = 60.0  # 401/403 的复查间隔（用户在 UI 补 key 后无需重启面板即可恢复）


def backoff_delay(interval: float, fails: int, cap: Optional[float] = None) -> float:
    """连续失败后的下一轮等待：interval, 2×, 4×, 8×…（上限 cap，默认 30s）。

    保证结果永不低于 interval（慢循环 interval 可能大于 cap，退避不能把节奏加快）。

    引擎宕机时按固定 interval 猛重试毫无收益，只有代价：2026-11-08 实测 ai 的
    SGLang 端口拒连，单进程 1s 一轮连撞 4.4 万次（4.4 万条 WARNING + 4.4 万次
    无效 TCP 连接）。fast 循环上限 30s 与引擎重启的 ~31s 窗口兼容，恢复仍属秒级。
    """
    base = float(interval)
    if fails <= 0:
        return base
    limit = max(base, MAX_BACKOFF_S if cap is None else float(cap))
    return min(limit, base * (2 ** min(int(fails), 5)))


def is_permanent_status(status: Optional[int]) -> bool:
    """永久性 HTTP 错误：重试不会变好，只有用户改配置才会（401/403 缺/错 API Key）。

    与"连接被拒/超时"这类瞬态错误必须分开：前者需要慢复查 + 只报一次并给出
    可执行原因，后者需要退避重试。2026-11-08 实测 2080ai 缺 key 刷了 3.8 万条 401。
    """
    return status in (401, 403)


def base_url(host: str, port: int) -> str:
    h = (host or "").strip()
    if ":" in h and not h.startswith("["):      # IPv6 字面量
        h = "[%s]" % h
    return "http://%s:%d" % (h, int(port))


def auth_headers(api_key: Optional[str], style: str = "bearer") -> Dict[str, str]:
    """style: bearer（SGLang/NInfer）| x-api-key（Anthropic 风格）"""
    if not api_key:
        return {}
    if style == "x-api-key":
        return {"x-api-key": api_key}
    return {"Authorization": "Bearer %s" % api_key}


class EngineHttp:
    """一个引擎实例的 HTTP 客户端（连接复用 + 鉴权 + 超时）。"""

    def __init__(self, host: str, port: int, timeout: float = 3.0,
                 api_key: Optional[str] = None, auth_style: str = "bearer"):
        self._client: Optional[httpx.AsyncClient] = None
        self._client = httpx.AsyncClient(
            base_url=base_url(host, port),
            timeout=timeout,
            headers=auth_headers(api_key, auth_style),
        )

    async def get(self, path: str) -> Tuple[bool, Optional[int], Optional[Any]]:
        """返回 (ok, status, json_or_None)。任何异常都吞成 ok=False（由调用方计失败）。"""
        if self._client is None:
            return False, None, None
        try:
            resp = await self._client.get(path)
        except httpx.HTTPError as e:
            log.debug("GET %s 失败: %s", path, e)
            return False, None, None
        if resp.status_code >= 400:
            return False, resp.status_code, None
        try:
            return True, resp.status_code, resp.json()
        except ValueError:
            log.debug("GET %s 返回非 JSON", path)
            return False, resp.status_code, None

    async def get_text(self, path: str) -> Tuple[bool, Optional[str]]:
        """Prometheus /metrics 用（文本）。"""
        if self._client is None:
            return False, None
        try:
            resp = await self._client.get(path)
        except httpx.HTTPError as e:
            log.debug("GET %s 失败: %s", path, e)
            return False, None
        if resp.status_code >= 400:
            return False, None
        return True, resp.text

    async def close(self) -> None:
        if self._client is not None:
            try:
                await asyncio.wait_for(self._client.aclose(), timeout=2.0)
            except (asyncio.TimeoutError, httpx.HTTPError):
                pass
            self._client = None


class PollRunner:
    """fast/slow 双循环调度器。子类/调用方提供两个 async 回调，本类只管节奏与退避。

    失败有两种报法：抛异常（旧约定），或回调返回 False（引擎不可达属预期，
    不该用异常当控制流）。两者都计退避；两循环各自计数，否则慢循环每 30s 的
    成功会把快循环累积的退避清零（2026-11-08 复查发现并修）。
    """

    def __init__(self, fast, slow, fast_interval: float = 1.0, slow_interval: float = 30.0,
                 label: str = ""):
        self._fast = fast
        self._slow = slow
        self._fast_interval = float(fast_interval)
        self._slow_interval = float(slow_interval)
        self._label = label
        self._tasks: list = []
        # Python 3.9：asyncio.Event() 在构造期绑定当前 loop，故延迟到 start() 创建，
        # 避免在非运行 loop 中构造后跨 loop 使用（测试里会多次 asyncio.run）。
        self._stop: Optional[asyncio.Event] = None
        self._fails = 0
        self._fails_slow = 0

    def backoff(self, fails: Optional[int] = None) -> float:
        """连续失败指数退避：1,2,4,8,16,30,30…（上限 MAX_BACKOFF_S）。"""
        return backoff_delay(self._fast_interval, self._fails if fails is None else fails)

    async def _loop(self, fn, interval_attr: str, slow: bool = False) -> None:
        attr = "_fails_slow" if slow else "_fails"
        interval = getattr(self, interval_attr)
        while not self._stop.is_set():
            fails = getattr(self, attr)
            try:
                res = await fn()
                if res is False:                    # 回调报告「本周期失败」（不抛异常）
                    fails += 1
                else:
                    fails = 0
            except asyncio.CancelledError:
                raise
            except Exception:                      # 单周期异常不杀任务（已验证的必要行为）
                fails += 1
                log.warning("[%s] 采集周期异常（连续 %d 次）", self._label, fails, exc_info=True)
            setattr(self, attr, fails)
            delay = backoff_delay(interval, fails) if fails else interval
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def start(self) -> None:
        self._stop = asyncio.Event()
        self._tasks = [
            asyncio.create_task(self._loop(self._fast, "_fast_interval")),
            asyncio.create_task(self._loop(self._slow, "_slow_interval", slow=True)),
        ]

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*self._tasks, return_exceptions=True), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        self._tasks = []
