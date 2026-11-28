"""网关测试共享等待工具。

writer 落库是异步的，但 _BudgetQueue.put 会 notify——实际延迟毫秒级。
过去用 sleep(2.5) 硬等是保守遗留：全量套件白等几十秒，且慢机器上仍会 flake。
统一改为短间隔轮询（默认 50ms），到点即走。"""
import time


def wait_until(fn, timeout=8.0, interval=0.05):
    """轮询 fn 直到真值；超时返回最后一次调用结果（让断言报出实际内容）。"""
    deadline = time.monotonic() + timeout
    while True:
        v = fn()
        if v or time.monotonic() >= deadline:
            return v
        time.sleep(interval)


def wait_requests(store, n=1, pred=None, timeout=8.0):
    """等待审计至少 n 行（可选 pred 过滤）落库，返回行列表。"""
    def q():
        rows = store.query_requests(limit=max(n, 20))
        if pred:
            rows = [r for r in rows if pred(r)]
        return rows if len(rows) >= n else None
    return wait_until(q, timeout) or store.query_requests(limit=max(n, 20))


def wait_request(store, rid, timeout=8.0):
    """等待指定请求 id 落库，返回行（超时返回 None 由断言报错）。"""
    return wait_until(lambda: store.get_request(rid), timeout)
