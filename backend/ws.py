"""WebSocket 路由（架构文档 §6.2）。

- /ws/hosts/{id}：每 push_interval（默认 1s）推送快照；ping/pong 心跳；120s 无心跳断开
  （放宽到 120s 的原因见 PING_TIMEOUT 注释：后台标签页定时器会被浏览器节流）。
- /ws/portal：每 push_interval 推送 /api/hosts 数据；单生产者多消费者广播
  （每间隔只计算/序列化一次，扇出给所有客户端）。
"""
import asyncio
import json
import logging
import time
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .ctl import perm
from .ctl.config import settings as ctl_settings
from .ctl.security import decode_token

log = logging.getLogger("llmlens.ws")

router = APIRouter()

PING_TIMEOUT = 120.0
# 为什么是 120s：浏览器把后台标签页的定时器节流（Chrome 5 分钟后约 1 次/分钟），
# 30s 会把「页面开着但人在别的标签」的连接判成僵尸并反复断开重连（日志里每 30s 一次
# 「WS 心跳超时」+ 重连）。推送方向本身每 1s 一次，链路真断了 uvicorn 会立即感知，
# 所以放宽心跳只会推迟极少数僵尸连接的回收，换来的是后台标签不再反复掉线。


def _ws_auth(ws: WebSocket) -> Optional[str]:
    """WS 鉴权：返回用户名；auth 关闭返回 ""（本地等价管理员）；未认证返回 None。"""
    if not ctl_settings.auth_enabled:
        return ""
    token = ws.cookies.get("llmlens_session", "") or ws.query_params.get("token", "")
    if not token:
        return None
    try:
        return decode_token(token).get("sub") or None
    except Exception:
        return None


class _Fanout:
    """单生产者多消费者：每 interval 计算一次 payload，广播给全部客户端。"""

    def __init__(self, payload_fn, interval: float):
        self.payload_fn = payload_fn
        self.interval = interval
        # ws -> 过滤函数（None = 原样）。门户广播共享一次计算，普通用户按 host 授权逐连接过滤。
        self.clients = {}
        self._task: Optional[asyncio.Task] = None

    def add(self, ws: WebSocket, filt=None) -> None:
        self.clients[ws] = filt
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def remove(self, ws: WebSocket) -> None:
        self.clients.pop(ws, None)

    def close(self) -> None:
        """停止后台广播任务（主机移除时调用，避免任务持有已停监控导致泄漏）。"""
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _run(self) -> None:
        while True:
            if self.clients:
                try:
                    raw = self.payload_fn()
                except Exception:
                    log.exception("payload 生成失败")
                    raw = None
                if raw is not None:
                    shared = None
                    if all(f is None for f in self.clients.values()):
                        shared = json.dumps(raw)   # 全 admin：仍是每间隔一次序列化
                    dead = []
                    for ws, filt in list(self.clients.items()):
                        try:
                            await ws.send_text(shared if shared is not None
                                               else json.dumps(filt(raw)))
                        except Exception:
                            dead.append(ws)
                    for ws in dead:
                        self.clients.pop(ws, None)
            await asyncio.sleep(self.interval)


def _host_hub(monitor, interval: float) -> _Fanout:
    """每主机一个 fanout：每 interval 只序列化一次快照，广播给该主机全部客户端
    （多标签页/多用户看同一主机时避免逐客户端重复序列化）。挂在 monitor 上，
    主机移除（monitor.stop）时随 close() 一并取消。"""
    hub = getattr(monitor, "_ws_hub", None)
    if hub is None:
        hub = _Fanout(monitor.snapshot, interval)
        monitor._ws_hub = hub
    return hub


async def _recv_loop(ws: WebSocket) -> None:
    """处理客户端消息（ping）；心跳超时或断线时退出。"""
    last_ping = time.time()
    while True:
        try:
            msg = await asyncio.wait_for(ws.receive_text(), timeout=5.0)
        except RuntimeError:
            # 广播侧已把该连接判死（send 失败会把 starlette 的 application_state 置为
            # DISCONNECTED），此后 receive_* 一律抛 RuntimeError —— 与断线同义，安静退出，
            # 不要把它冒泡成 "Exception in ASGI application" 整屏 traceback
            return
        except asyncio.TimeoutError:
            if time.time() - last_ping > PING_TIMEOUT:
                log.info("WS 心跳超时（%.0fs 无 ping），断开", PING_TIMEOUT)
                return
            continue
        try:
            data = json.loads(msg)
        except (ValueError, TypeError):
            continue
        if data.get("type") == "ping":
            last_ping = time.time()
            try:
                await ws.send_json({"type": "pong"})
            except Exception:
                return


@router.websocket("/ws/hosts/{host_id}")
async def ws_host(ws: WebSocket, host_id: str):
    user = _ws_auth(ws)
    if user is None:
        await ws.close(code=4401)
        return
    if user and not perm.is_admin(user):
        # 普通用户：host 授权（默拒）
        if not perm.host_visible(user, host_id):
            await ws.close(code=4403)
            return
    registry = ws.app.state.registry
    monitor = registry.get(host_id)
    await ws.accept()
    if monitor is None:
        await ws.close(code=4004)
        return
    interval = registry.app_cfg.global_cfg.push_interval
    hub = _host_hub(monitor, interval)
    hub.add(ws)
    try:
        await _recv_loop(ws)
    except WebSocketDisconnect:
        pass
    finally:
        hub.remove(ws)
        try:
            # 对端已死时 close 握手会一直等（websockets close_timeout 默认 None），限时 5s
            await asyncio.wait_for(ws.close(), timeout=5.0)
        except Exception:
            pass


def _portal_payload(app) -> list:
    """门户快照 + 网关排除标注。

    registry.list() 只含监控字段，不含 gateway_excluded；集群页（总览「主机与模型」、
    接入链路图）据此显示「已排除」，与主机详情里的网关开关保持一致。
    """
    registry = app.state.registry
    hosts = registry.list()
    gw = getattr(app.state, "gateway", None)
    excluded = (gw or {}).get("excluded") or set()
    for h in hosts:
        h["gateway_excluded"] = h.get("id") in excluded
    return hosts


@router.websocket("/ws/portal")
async def ws_portal(ws: WebSocket):
    user = _ws_auth(ws)
    if user is None:
        await ws.close(code=4401)
        return
    app = ws.app
    registry = app.state.registry
    await ws.accept()
    hub = getattr(registry, "_portal_hub", None)
    if hub is None:
        hub = _Fanout(lambda: _portal_payload(app), registry.app_cfg.global_cfg.push_interval)
        registry._portal_hub = hub
    filt = None
    if user and not perm.is_admin(user):
        if not perm.can_page(user, "host"):
            await ws.close(code=4403)
            return
        filt = lambda rows, u=user: [h for h in rows if perm.host_visible(u, h.get("id"))]
    hub.add(ws, filt)
    try:
        await _recv_loop(ws)
    except WebSocketDisconnect:
        pass
    finally:
        hub.remove(ws)
        try:
            # 对端已死时 close 握手会一直等（websockets close_timeout 默认 None），限时 5s
            await asyncio.wait_for(ws.close(), timeout=5.0)
        except Exception:
            pass
