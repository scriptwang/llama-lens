"""网关控制面：/api/gateway/*（JWT 鉴权，供面板 UI 用）。

- GET    /api/gateway/status：网关状态 + 接入信息
- GET    /api/gateway/keys：API key 列表
- POST   /api/gateway/keys：创建 key
- PATCH  /api/gateway/keys/{id}：启用/禁用/改额度
- DELETE /api/gateway/keys/{id}：删除 key
- GET    /api/gateway/requests：审计列表
- GET    /api/gateway/requests/{id}/trace：链路
"""
from typing import List, Optional

import asyncio
import json
import logging
import os
import time

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from ..ctl import perm
from ..ctl.errors import ApiError, FORBIDDEN, INTERNAL, VALIDATION_FAILED, ok
from ..ctl.routers.auth import get_current_user
from ..engine.httpbase import auth_headers
from ..monitor import engine_of
from .routing import route as do_route, upstream_url
from .store import count_requests_on, query_requests_on, query_spans_on, get_request_on

router = APIRouter(prefix="/api/gateway", tags=["gateway-admin"])
log = logging.getLogger("llmlens.gateway.admin")


def _gw(request: Request):
    return getattr(request.app.state, "gateway", None)


def _store(request: Request):
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "gateway not initialized")
    return gw["store"]


# ---- P2 权限：admin 全量；普通用户只见/只管自己的 key 与它们的审计 ----

def _is_admin(user: str) -> bool:
    from ..ctl.config import settings as ctl_settings
    return (not ctl_settings.auth_enabled) or perm.is_admin(user)


def _require_admin(user: str) -> None:
    if not _is_admin(user):
        raise ApiError(FORBIDDEN, "需要管理员权限")


def _require_page(user: str, page: str) -> None:
    """页面点收口：guard 是第一道（前缀→点），这里是 handler 层第二道同名点，
    两处语义一致——授权矩阵只写一处真值（perm.PAGE_IDS）。"""
    from ..ctl.config import settings as ctl_settings
    if ctl_settings.auth_enabled and not perm.can_page(user, page):
        raise ApiError(FORBIDDEN, "无权使用该网关功能")


def _own_key_ids(store, user, full_page=None):
    """admin 返回 None（不过滤）；user 返回自己 key id 列表（默拒：legacy 空归属不可见）。
    full_page：全量报文级页面点（gateway/observe、gateway/archive）——授了该点的用户
    看的就是全量数据，不做 owner 过滤（否则「观测（全量报文）」名存实亡）。"""
    if _is_admin(user):
        return None
    if full_page is not None:
        from ..ctl.config import settings as ctl_settings
        if not ctl_settings.auth_enabled or perm.can_page(user, full_page):
            return None
    return [k["id"] for k in store.list_keys()
            if (k.get("owner_user_id") or "") == user]


def _key_owned(store, user, key_id) -> bool:
    if _is_admin(user):
        return True
    row = store.get_key(key_id)
    return row is not None and (row.get("owner_user_id") or "") == user


def _check_model_ceiling(user, allowed_models: str) -> None:
    """模型天花板在建 key/改 key 时收口（数据面热路径零权限查询）。
    allowed_models 空 = 不限模型，需要 '*' 级授权。"""
    if _is_admin(user):
        return
    am = (allowed_models or "").strip()
    if not am:
        if not perm.can_model(user, "*"):
            raise ApiError(FORBIDDEN, "未获模型授权，不能创建不限模型的 key")
        return
    for m in am.split(","):
        m = m.strip()
        if m and not perm.can_model(user, m):
            raise ApiError(FORBIDDEN, "模型超出授权范围：%s" % m)


def _online(mon) -> bool:
    try:
        return bool(engine_of(mon.snapshot()).get("online"))
    except Exception:
        return False


class KeyCreateReq(BaseModel):
    name: str = ""
    quota_tokens: int = 0
    quota_cost: float = 0.0
    allowed_models: str = ""
    expires_at: str = ""


class KeyUpdateReq(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None
    quota_tokens: Optional[int] = None
    quota_cost: Optional[float] = None
    allowed_models: Optional[str] = None
    expires_at: Optional[str] = None


@router.get("/status")
def status(request: Request, user: str = Depends(get_current_user)):
    gw = _gw(request)
    if gw is None:
        return ok({"enabled": False, "reason": "gateway not initialized"})
    registry = gw.get("registry")
    mons = list(registry.monitors.values()) if registry else []
    base = str(request.base_url).rstrip("/")
    v1 = base + "/v1"
    writer = gw.get("writer")
    store = gw.get("store")
    return ok({
        "enabled": gw.get("enabled", True),
        "base_url": v1,
        "hosts_total": len(mons),
        "hosts_online": sum(1 for m in mons if _online(m)),
        "default_host": gw.get("default_host", ""),
        "strategy": gw.get("strategy", {}),
        "model_prices": gw.get("model_prices") or {},
        "model_prices_user": gw.get("model_prices_user") or {},
        "monthly_limits": gw.get("monthly_limits") or {},
        "rate_limit": gw.get("rate_limit") or {},
        # 保留期 + 存储占用（前端据此对齐展示，避免提供超出保留期的选项）
        "audit_days": getattr(writer, "_audit_days", 0),
        "trace_days": getattr(writer, "_trace_days", 0),
        "db_size_mb": store.db_size_mb() if store else 0.0,
        "queue_pending": getattr(writer, "_q", None) and writer.stats()["queue_pending"],
        "queue_dropped": getattr(writer, "_q", None) and writer.stats()["queue_dropped"],
        "archive_params": (store.get_kv("archive_params") or {}) if store else {},
        "archives_count": len(store.list_archives()) if store else 0,
        "examples": {
            "curl": ('curl %s/chat/completions -H "Authorization: Bearer <API_KEY>" '
                     '-H "Content-Type: application/json" '
                     '-d \'{"model":"<model>","stream":true,'
                     '"messages":[{"role":"user","content":"hi"}]}\'') % v1,
        },
    })


@router.get("/keys")
def list_keys(request: Request, user: str = Depends(get_current_user)):
    keys = _store(request).list_keys()
    if not _is_admin(user):
        keys = [k for k in keys if (k.get("owner_user_id") or "") == user]
    return ok({"keys": keys})


@router.post("/keys")
def create_key(req: KeyCreateReq, request: Request, user: str = Depends(get_current_user)):
    from . import keys as keys_mod
    name = (req.name or "").strip()
    if not name:
        # 无名 key 在列表里不可辨认（曾实测落库 name=''）：必填在后端收口
        raise ApiError(VALIDATION_FAILED, "Key 名称必填")
    _check_model_ceiling(user, req.allowed_models)
    # key 归属创建者本人（admin 也不例外）：观测/分析/月额度的归属链以此为源
    row = keys_mod.create_key(_store(request), name, req.quota_tokens,
                              req.quota_cost, req.allowed_models, req.expires_at,
                              owner=user)
    return ok({"key": row})


@router.patch("/keys/{key_id}")
def update_key(key_id: str, req: KeyUpdateReq, request: Request,
               user: str = Depends(get_current_user)):
    store = _store(request)
    if not _key_owned(store, user, key_id):
        raise ApiError(FORBIDDEN, "API key 不存在或不属于你")
    row = store.get_key(key_id)
    if row is None:
        raise ApiError(VALIDATION_FAILED, "API key 不存在")
    if req.allowed_models is not None:
        _check_model_ceiling(user, req.allowed_models)
    if req.name is not None:
        if not str(req.name).strip():
            raise ApiError(VALIDATION_FAILED, "Key 名称不能清空")
        row["name"] = str(req.name).strip()
    if req.enabled is not None:
        row["enabled"] = 1 if req.enabled else 0
    if req.quota_tokens is not None:
        row["quota_tokens"] = int(req.quota_tokens)
    if req.quota_cost is not None:
        row["quota_cost"] = float(req.quota_cost)
    if req.allowed_models is not None:
        row["allowed_models"] = req.allowed_models
    if req.expires_at is not None:
        row["expires_at"] = req.expires_at or None
    store.upsert_key((row["id"], row["key"], row["name"], row["enabled"],
                      row["quota_tokens"], row["quota_cost"], row["used_tokens"],
                      row["used_cost"], row["allowed_models"], row["expires_at"],
                      row["created_at"], row.get("owner_user_id") or ""))
    return ok({"key": store.get_key(key_id)})


@router.delete("/keys/{key_id}")
def delete_key(key_id: str, request: Request, user: str = Depends(get_current_user)):
    store = _store(request)
    if not _key_owned(store, user, key_id):
        raise ApiError(FORBIDDEN, "API key 不存在或不属于你")
    store.delete_key(key_id)
    return ok({"deleted": key_id})


class StrategyReq(BaseModel):
    affinity: Optional[bool] = None
    same_model_lb: Optional[bool] = None
    cross_model_fallback: Optional[bool] = None
    fallback_rules: Optional[list] = None


@router.patch("/strategy")
def set_strategy(req: StrategyReq, request: Request, user: str = Depends(get_current_user)):
    """路由策略动态开关：更新内存（立即生效）+ 持久化 gateway.db（重启保留）。"""
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    strategy = dict(gw.get("strategy") or {})
    changed = []
    for field in ("affinity", "same_model_lb", "cross_model_fallback"):
        v = getattr(req, field)
        if v is not None:
            strategy[field] = bool(v)
            changed.append(field)
    if req.fallback_rules is not None:
        for rule in req.fallback_rules:
            if not isinstance(rule, dict) or not rule.get("model") or not rule.get("fallback"):
                raise ApiError(VALIDATION_FAILED, "fallback_rules 需为 [{model, fallback: []}]")
        strategy["fallback_rules"] = req.fallback_rules
        changed.append("fallback_rules")
    if not changed:
        raise ApiError(VALIDATION_FAILED, "无变更字段")
    gw["strategy"] = strategy
    gw["store"].set_kv("strategy", strategy)
    log.info("网关路由策略变更: %s (user=%s)", strategy, user)
    return ok({"strategy": strategy})


class PricesReq(BaseModel):
    model_prices: dict
    # 每用户覆盖：{username: {model: 单价}}，单价同全局格式（数字或 {in,out}）
    user_overrides: dict = None


def _norm_price(p, label):
    """单价：数字（输入输出同价）或 {in: x, out: y} 分价。返回规范化值。"""
    if isinstance(p, dict):
        out = {}
        for side in ("in", "out"):
            v = p.get(side, 0)
            try:
                vf = float(v or 0)
            except (TypeError, ValueError):
                raise ApiError(VALIDATION_FAILED, "单价需为数字：%s.%s" % (label, side))
            if vf < 0:
                raise ApiError(VALIDATION_FAILED, "单价不能为负：%s.%s" % (label, side))
            out[side] = vf
        return out
    try:
        pf = float(p)
    except (TypeError, ValueError):
        raise ApiError(VALIDATION_FAILED, "单价需为数字：%s" % label)
    if pf < 0:
        raise ApiError(VALIDATION_FAILED, "单价不能为负：%s" % label)
    return pf


@router.patch("/prices")
def set_prices(req: PricesReq, request: Request, user: str = Depends(get_current_user)):
    """模型单价（元/1k tokens，可输入/输出分价）+ 每用户覆盖：
    更新内存（立即生效）+ 持久化 gateway.db（重启保留）。

    配置后请求费用才会计费，API Key 的「费用额度」与月限额才会生效。"""
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    prices = {}
    for name, p in (req.model_prices or {}).items():
        prices[str(name)] = _norm_price(p, name)
    gw["model_prices"] = prices
    gw["store"].set_kv("model_prices", prices)
    overrides = {}
    if req.user_overrides is not None:
        for uname, m in (req.user_overrides or {}).items():
            mm = {}
            for name, p in (m or {}).items():
                mm[str(name)] = _norm_price(p, "%s/%s" % (uname, name))
            if mm:
                overrides[str(uname)] = mm
        gw["model_prices_user"] = overrides
        gw["store"].set_kv("model_prices_user", overrides)
    log.info("网关模型单价变更: %s (user=%s)", prices, user)
    return ok({"model_prices": prices, "model_prices_user": overrides})


class LimitsReq(BaseModel):
    # 月度限额：{"default": {"tokens":N,"cost":X}, "users": {username: {...}}}（0/缺省=不限）
    monthly: dict = None
    # 速率限制：{"rps": N, "burst": M, "per_key": {key_id: N}}（0/缺省=不限）
    rate: dict = None


@router.patch("/limits")
def set_limits(req: LimitsReq, request: Request, user: str = Depends(get_current_user)):
    """用户月度额度 + 每 key 速率限制：内存立即生效 + gateway.db 持久化。"""
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")

    def _side(v, label):
        try:
            return {"tokens": int(v.get("tokens", 0) or 0), "cost": float(v.get("cost", 0) or 0.0)}
        except (TypeError, ValueError, AttributeError):
            raise ApiError(VALIDATION_FAILED, "月度限额格式错误：%s" % label)

    if req.monthly is not None:
        m = req.monthly or {}
        monthly = {}
        if isinstance(m.get("default"), dict):
            monthly["default"] = _side(m["default"], "default")
        users = {}
        for uname, v in (m.get("users") or {}).items():
            s_ = _side(v, uname)
            if s_["tokens"] > 0 or s_["cost"] > 0:
                users[str(uname)] = s_
        monthly["users"] = users
        gw["monthly_limits"] = monthly
        gw["store"].set_kv("monthly_limits", monthly)
        gw["monthly"] = None   # 让下一次检查重读聚合表

    if req.rate is not None:
        r = req.rate or {}
        try:
            rps = float(r.get("rps", 0) or 0)
            burst = float(r.get("burst", 0) or 0)
            per = {str(k): float(v or 0) for k, v in (r.get("per_key") or {}).items()}
        except (TypeError, ValueError):
            raise ApiError(VALIDATION_FAILED, "速率限制需为数字")
        if rps < 0 or burst < 0 or any(v < 0 for v in per.values()):
            raise ApiError(VALIDATION_FAILED, "速率限制不能为负")
        rate = {"rps": rps, "burst": burst, "per_key": per}
        gw["rate_limit"] = rate
        gw["store"].set_kv("rate_limit", rate)

    return ok({"monthly_limits": gw.get("monthly_limits") or {},
               "rate_limit": gw.get("rate_limit") or {}})


class UserQuotaReq(BaseModel):
    username: str
    monthly_tokens: int = 0
    monthly_cost: float = 0.0


@router.get("/user_usage")
def user_usage(request: Request, user: str = Depends(get_current_user)):
    """各用户本月的网关用量聚合（gateway_monthly），供配额页展示。"""
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    return ok(gw["store"].monthly_usage(time.strftime("%Y-%m")))


def _default_owner() -> str:
    """legacy 空归属/已删 key 的兜底归属：最早的 admin。
    role 列出现前是单管理员面板，其时所有 key 均为其所建。"""
    try:
        from ..ctl import database as ctl_db
        row = ctl_db.query_one(
            "SELECT username FROM users WHERE role='admin' ORDER BY id LIMIT 1")
        return (row["username"] if row else "") or ""
    except Exception:
        return ""


@router.get("/analytics")
def analytics_get(request: Request, start: float = None, end: float = None,
                  user: str = Depends(get_current_user)):
    """分析页数据：懒刷新（30s 节流）+ 读 analytics.db 快照。
    start/end epoch 秒 [start,end)，与观测 stats 同口径；缺省近 30 天。"""
    _require_page(user, "gateway/analytics")
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    from . import analytics as an
    path = gw.get("analytics_path") or os.path.join(
        gw["store"].archive_dir or ".", "analytics.db")
    an.refresh(gw["store"], path, default_owner=_default_owner())
    return ok(an.overview(path, start, end))


@router.post("/analytics/refresh")
def analytics_refresh(request: Request, user: str = Depends(get_current_user)):
    """强制重扫（手动按钮）。扫描互斥，绝不与请求路径争锁。"""
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    from . import analytics as an
    path = gw.get("analytics_path") or os.path.join(
        gw["store"].archive_dir or ".", "analytics.db")
    return ok(an.refresh(gw["store"], path, force=True,
                         default_owner=_default_owner()))


def _content_path(gw) -> str:
    return gw.get("content_path") or os.path.join(
        gw["store"].archive_dir or ".", "content.db")


@router.get("/content")
def content_get(request: Request, user: str = Depends(get_current_user),
                q_user: str = "", api_key_id: str = "",
                start: float = None, end: float = None,
                side: str = "both", top: int = 20, edges: int = 60):
    """内容分析：词频 TopN + 共现关系对。维度过滤：q_user（key 归属人）/
    api_key_id / 时间窗 [start,end) / side=req|resp|both。懒扫（每轮预算行数为限）。"""
    _require_page(user, "gateway/analytics")
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    from . import content as ct
    path = _content_path(gw)
    ct.refresh(gw["store"], path)
    if side not in ("req", "resp", "both"):
        raise ApiError(VALIDATION_FAILED, "side 须为 req/resp/both")
    top = max(5, min(int(top or 20), 80))
    edges = max(0, min(int(edges or 60), 300))
    return ok(ct.query(path, gw["store"], user=q_user, api_key_id=api_key_id,
                       start=start, end=end, side=side, top=top, edges=edges))


@router.post("/content/refresh")
def content_refresh(request: Request, user: str = Depends(get_current_user)):
    """强制补扫（手动按钮；每轮预算 5000 行，重复点直到 pending 清零）。"""
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    from . import content as ct
    return ok(ct.refresh(gw["store"], _content_path(gw), force=True, budget=5000))


class HostGwReq(BaseModel):
    excluded: bool


@router.get("/hosts")
def list_gateway_hosts(request: Request, user: str = Depends(get_current_user)):
    """各主机在网关里的状态（在线 / 已排除 / 模型）。"""
    gw = _gw(request)
    if gw is None:
        return ok({"hosts": []})
    registry = gw.get("registry")
    excluded = gw.get("excluded") or set()
    out = []
    for mon in (registry.monitors.values() if registry else []):
        if not _is_admin(user) and not perm.host_visible(user, mon.cfg.id):
            continue
        try:
            eng = engine_of(mon.snapshot())
            model_name = (eng.get("model") or {}).get("name") or ""
        except Exception:
            model_name = ""
        out.append({
            "mid": mon.cfg.id,
            "name": mon.cfg.name,
            "online": _online(mon),
            "excluded": mon.cfg.id in excluded,
            "model_name": model_name,
        })
    return ok({"hosts": out})


@router.patch("/hosts/{host_id}")
def set_host_excluded(host_id: str, req: HostGwReq, request: Request,
                      user: str = Depends(get_current_user)):
    """主机纳入/排除网关：持久化到 hosts 表 + 更新内存路由集合。"""
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        raise ApiError(INTERNAL, "网关未启用")
    from ..ctl import database as ctl_db
    row = ctl_db.query_one("SELECT mid FROM hosts WHERE mid = ?", (host_id,))
    if row is None:
        raise ApiError(VALIDATION_FAILED, "主机不存在")
    ctl_db.execute("UPDATE hosts SET gateway_excluded = ? WHERE mid = ?",
                   (1 if req.excluded else 0, host_id))
    excluded = gw.setdefault("excluded", set())
    if req.excluded:
        excluded.add(host_id)
    else:
        excluded.discard(host_id)
    log.info("网关主机排除变更: %s excluded=%s (user=%s)", host_id, req.excluded, user)
    return ok({"mid": host_id, "excluded": bool(req.excluded)})


@router.get("/requests")
def list_requests(request: Request, user: str = Depends(get_current_user),
                  limit: int = 50, page: int = 1, api_key_id: str = None,
                  target_host: str = None, degraded: int = None,
                  model: str = None, status: int = None,
                  since: float = None, until: float = None,
                  client_ip: str = None):
    """审计列表：页码分页（page 从 1 起），自定义时间段 since/until，
    返回 total 供分页条；列表不含报文体（全量后单行可达 MB），详情走 /requests/{id}。"""
    store = _store(request)
    own = _own_key_ids(store, user, "gateway/observe")
    if own is not None and api_key_id and api_key_id not in own:
        return ok({"requests": [], "total": 0})
    fl = dict(api_key_id=api_key_id, target_host=target_host, degraded=degraded,
              model=model, status=status, since_ts=since, until_ts=until,
              api_key_ids=own, client_ip=client_ip)
    lim = max(1, min(int(limit or 50), 500))
    offset = max(0, (int(page or 1) - 1) * lim)
    rows = store.query_requests(limit=lim, offset=offset, **fl)
    return ok({"requests": rows, "total": store.count_requests(**fl)})


@router.get("/images/{sha}")
def gateway_image(sha: str, request: Request, user: str = Depends(get_current_user)):
    """审计图片：按 sha（元数据行的 16 位前缀或全 64 位）取**重编码压缩**图。
    库里只有 JPG 高压缩件（原尺寸），原图字节从未落库。"""
    gw = _gw(request)
    images = (gw or {}).get("images")
    if images is None:
        raise ApiError(VALIDATION_FAILED, "图片库未启用")
    got = images.get(sha)
    if got is None:
        raise ApiError(VALIDATION_FAILED, "图片不存在（旧行未存图或已超出图片库）")
    body, mime = got
    return Response(content=body, media_type=mime,
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/requests/{request_id}")
def request_detail(request_id: str, request: Request,
                   user: str = Depends(get_current_user)):
    """单请求详情：全量报文（不截断，前端折叠展示）。"""
    store = _store(request)
    row = store.get_request(request_id)
    if row is None:
        raise ApiError(VALIDATION_FAILED, "请求不存在")
    own = _own_key_ids(store, user, "gateway/observe")
    if own is not None and (row.get("api_key_id") or "") not in own:
        raise ApiError(FORBIDDEN, "无权查看该请求")
    return ok({"request": row})


# ---- 归档查询（独立页面，不与在线联查；一次只查一档）----

@router.get("/archives")
def archives(request: Request, user: str = Depends(get_current_user),
             limit: int = 20, page: int = 1, start: float = None, end: float = None):
    """归档索引：时间过滤=档内报文范围与窗口重叠；分页语义与报文查询一致。"""
    _require_page(user, "gateway/archive")
    st = _store(request)
    if st is None:
        return ok({"archives": [], "total": 0})
    lim = max(1, min(int(limit or 20), 200))
    offset = max(0, (int(page or 1) - 1) * lim)
    rows, total = st.query_archives_index(start=start, end=end, limit=lim, offset=offset)
    return ok({"archives": rows, "total": total})


@router.post("/archives/rollover")
def rollover_now(request: Request, user: str = Depends(get_current_user)):
    """立即换库（排期到 writer 线程执行，不阻塞请求路径）。"""
    _require_admin(user)
    gw = _gw(request)
    writer = gw.get("writer") if gw else None
    if writer is None:
        raise ApiError(VALIDATION_FAILED, "gateway writer 未启用")
    writer.force_rollover()
    return ok({"scheduled": True})


@router.delete("/archives/{archive_id}")
def delete_archive(archive_id: str, request: Request,
                   user: str = Depends(get_current_user)):
    _require_admin(user)
    st = _store(request)
    if not st or not st.delete_archive(archive_id):
        raise ApiError(VALIDATION_FAILED, "归档不存在或删除被拒绝")
    log.info("归档删除: %s (user=%s)", archive_id, user)
    return ok({"deleted": archive_id})


@router.get("/archives/{archive_id}/requests")
def archive_requests(archive_id: str, request: Request,
                     user: str = Depends(get_current_user),
                     limit: int = 50, page: int = 1, api_key_id: str = None,
                     target_host: str = None, degraded: int = None,
                     model: str = None, status: int = None,
                     since: float = None, until: float = None,
                     client_ip: str = None):
    """归档库查询：过滤/分页语义与在线完全一致（同一查询构建器）。"""
    _require_page(user, "gateway/archive")
    st = _store(request)
    conn = st.archive_conn(archive_id) if st else None
    if conn is None:
        raise ApiError(VALIDATION_FAILED, "归档不存在或文件缺失")
    try:
        fl = dict(api_key_id=api_key_id, target_host=target_host,
                  degraded=degraded, model=model, status=status,
                  since_ts=since, until_ts=until, client_ip=client_ip)
        lim = max(1, min(int(limit or 50), 500))
        offset = max(0, (int(page or 1) - 1) * lim)
        rows = query_requests_on(conn, limit=lim, offset=offset, **fl)
        return ok({"requests": rows,
                   "total": count_requests_on(conn, **fl)})
    finally:
        conn.close()


@router.get("/archives/{archive_id}/requests/{request_id}")
def archive_request_detail(archive_id: str, request_id: str, request: Request,
                           user: str = Depends(get_current_user)):
    _require_page(user, "gateway/archive")
    st = _store(request)
    conn = st.archive_conn(archive_id) if st else None
    if conn is None:
        raise ApiError(VALIDATION_FAILED, "归档不存在或文件缺失")
    try:
        row = get_request_on(conn, request_id)
        if row is None:
            raise ApiError(VALIDATION_FAILED, "请求不存在")
        return ok({"request": row,
                   "spans": query_spans_on(conn, request_id)})
    finally:
        conn.close()


class ArchiveParamsReq(BaseModel):
    threshold_mb: int


@router.get("/params")
def get_params(request: Request, user: str = Depends(get_current_user)):
    _require_page(user, "gateway/archive")
    st = _store(request)
    if st is None:
        raise ApiError(VALIDATION_FAILED, "gateway 未启用")
    kv = st.get_kv("archive_params") or {}
    return ok({"threshold_mb": int(kv.get("threshold_mb") or 256),
               "archive_dir": st.archive_dir})


@router.put("/params")
def set_params(req: ArchiveParamsReq, request: Request,
               user: str = Depends(get_current_user)):
    _require_admin(user)
    st = _store(request)
    if st is None:
        raise ApiError(VALIDATION_FAILED, "gateway 未启用")
    mb = max(16, min(int(req.threshold_mb), 4096))
    st.set_kv("archive_params", {"threshold_mb": mb})
    log.info("归档阈值更新: %sMB (user=%s)", mb, user)
    return ok({"threshold_mb": mb})


@router.get("/stats")
def stats(request: Request, user: str = Depends(get_current_user),
          group_by: str = "key", days: int = 30, api_key_id: str = None,
          start: float = None, end: float = None):
    """成本/用量聚合（docs/07 §6.2 观测：成本统计）。group_by: key|model|day。
    start/end（epoch 秒）给定则精确区间（与功耗页时间带同语义），否则回退 days。"""
    store = _store(request)
    if store is None:
        return ok({"stats": []})
    if start is not None:
        since = float(start)
        until = float(end) if end is not None else time.time()
    else:
        days = max(1, min(int(days or 30), 365))
        since = time.time() - days * 86400
        until = None
    rows = store.query_stats(group_by=group_by, since_ts=since, until_ts=until,
                             api_key_id=api_key_id, api_key_ids=_own_key_ids(store, user, "gateway/observe"))
    if group_by == "key":
        keys = {k["id"]: k for k in store.list_keys()}
        for r in rows:
            k = keys.get(r["group"])
            r["name"] = (k or {}).get("name") or r["group"] or "(无 key)"
    return ok({"stats": rows, "days": days})


@router.get("/topology")
def topology(request: Request, user: str = Depends(get_current_user),
             start: float = None, end: float = None):
    """链路拓扑汇聚：窗口内 客户端IP→网关→上游主机 的节点聚合统计。
    普通用户仅统计自己 key（默拒语义与审计一致）。"""
    _require_page(user, "gateway/observe")
    st = _store(request)
    if st is None:
        return ok({"gw": {}, "clients": [], "hosts": []})
    return ok(st.topology(start=start, end=end, api_key_ids=_own_key_ids(st, user, "gateway/observe")))


@router.get("/requests/{request_id}/trace")
def trace(request_id: str, request: Request, user: str = Depends(get_current_user)):
    st = _store(request)
    own = _own_key_ids(st, user, "gateway/observe")
    row = st.get_request(request_id)
    if row is not None and own is not None and (row.get("api_key_id") or "") not in own:
        raise ApiError(FORBIDDEN, "无权查看该请求")
    return ok({"request_id": request_id,
               "request": row,
               "spans": st.query_spans(request_id)})


# ---------------------------------------------------------------------------
# 网关推理压测：经统一路由打到上游（合成负载，不写审计、不污染统计）
# ---------------------------------------------------------------------------

STRESS_READ_TIMEOUT = 300.0   # 单请求读超时（秒）


class StressReq(BaseModel):
    model: str = ""            # 网关模型名（host/model 可指定主机）
    concurrency: int = 4       # 并发路数（1-16）
    count: int = 8             # 总请求数（1-100）
    max_tokens: int = 64       # 每请求生成上限（16-512，短请求）
    prompt: str = ""           # 压测 prompt（≤500 字，缺省用内置短 prompt）
    temperature: float = 0.7


def _pct(sorted_vals: List[float], p: float):
    """分位数（nearest-rank，无第三方依赖）；p 为 0-100。空列表返回 None。"""
    if not sorted_vals:
        return None
    k = int(round(p / 100.0 * (len(sorted_vals) - 1)))
    return sorted_vals[max(0, min(len(sorted_vals) - 1, k))]


def _sse(event: Optional[str], data: dict) -> str:
    out = ""
    if event:
        out += "event: " + event + "\n"
    out += "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"
    return out


@router.post("/stress")
async def stress(req: StressReq, request: Request,
                 user: str = Depends(get_current_user)):
    """网关推理压测：按当前路由策略选主机，并发短请求打满上游，SSE 回报进度与汇总。

    - progress：每完成一个请求发一条（done/total/ok/fail + 该请求 ttft/total/tokens/error）
    - summary：全部完成后发聚合指标（聚合/解码吞吐、TTFT/延迟 P50/P99、总 tokens、耗时、served_by）
    - 合成负载不写审计（不污染费用/统计）；客户端断开 → 取消全部在途请求。
    """
    _require_admin(user)
    gw = _gw(request)
    if gw is None:
        return StreamingResponse(
            iter([_sse("error", {"msg": "gateway not initialized"})]),
            media_type="text/event-stream")
    registry = gw.get("registry")
    default_host = gw.get("default_host", "")
    model = (req.model or "").strip()
    if not model:
        return StreamingResponse(
            iter([_sse("error", {"msg": "缺少 model 参数"})]),
            media_type="text/event-stream")

    concurrency = max(1, min(int(req.concurrency or 4), 16))
    total = max(1, min(int(req.count or 8), 100))
    max_tokens = max(16, min(int(req.max_tokens or 64), 512))
    prompt = (req.prompt or "").strip()[:500] or "用一句话介绍你自己。"
    temperature = max(0.0, min(float(req.temperature or 0.7), 2.0))

    strategy = gw.get("strategy")
    excluded = gw.get("excluded")

    def _route_once():
        return do_route(model, registry, default_host,
                        excluded=excluded, strategy=strategy)

    mon0, _, _, degraded_reason = _route_once()
    if mon0 is None:
        return StreamingResponse(
            iter([_sse("error", {"msg": "无可用主机（模型亲和无匹配；跨模型降级默认关闭，见集群页路由策略）"})]),
            media_type="text/event-stream")

    async def gen():
        sem = asyncio.Semaphore(concurrency)
        results: List[dict] = []
        tasks: List[asyncio.Task] = []

        async def one(client: httpx.AsyncClient) -> dict:
            async with sem:
                # 按请求路由（与真实流量一致：LB 开启时分布到多台主机）
                mon, new_model, _e, _d = _route_once()
                if mon is None:
                    return {"ok": False, "error": "无可用主机"}
                upstream = upstream_url(mon)
                host_id = mon.cfg.id
                body = {
                    "model": new_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                start = time.time()
                ttft: Optional[float] = None
                delta_count = 0
                usage_tokens: Optional[int] = None
                try:
                    async with client.stream("POST", upstream + "/v1/chat/completions",
                                             json=body,
                                             headers=auth_headers(mon.cfg.engine.api_key)) as resp:
                        if resp.status_code != 200:
                            detail = (await resp.aread()).decode("utf-8", "replace")[:200]
                            return {"ok": False, "error": "HTTP %d %s" % (resp.status_code, detail)}
                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                break
                            try:
                                chunk = json.loads(payload)
                            except ValueError:
                                continue
                            usage = chunk.get("usage")
                            if isinstance(usage, dict) and usage.get("completion_tokens") is not None:
                                usage_tokens = int(usage["completion_tokens"])
                            for choice in chunk.get("choices") or []:
                                delta = (choice or {}).get("delta") or {}
                                if delta.get("reasoning_content") or delta.get("content"):
                                    if ttft is None:
                                        ttft = time.time() - start
                                    delta_count += 1
                    tokens = usage_tokens if usage_tokens is not None else delta_count
                    return {
                        "ok": True,
                        "host": host_id,
                        "ttft_ms": round(ttft * 1000) if ttft is not None else None,
                        "total_ms": round((time.time() - start) * 1000),
                        "tokens": tokens,
                    }
                except httpx.HTTPError as e:
                    return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
                except Exception as e:
                    return {"ok": False, "error": str(e)}

        try:
            t0 = time.time()
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=STRESS_READ_TIMEOUT)) as client:
                tasks = [asyncio.create_task(one(client)) for _ in range(total)]
                for fut in asyncio.as_completed(tasks):
                    r = await fut
                    results.append(r)
                    ok_n = sum(1 for x in results if x["ok"])
                    yield _sse("progress", {
                        "done": len(results), "total": total,
                        "ok": ok_n, "fail": len(results) - ok_n,
                        "ttft_ms": r.get("ttft_ms"),
                        "total_ms": r.get("total_ms"),
                        "tokens": r.get("tokens"),
                        "error": r.get("error"),
                    })
            wall = time.time() - t0
            ok_results = [r for r in results if r["ok"]]
            total_tokens = sum(r.get("tokens") or 0 for r in ok_results)
            ttfts = sorted(r["ttft_ms"] for r in ok_results if r.get("ttft_ms") is not None)
            latencies = sorted(r["total_ms"] for r in ok_results if r.get("total_ms") is not None)
            # 解码吞吐：与主机压测同口径（剔除 prefill/TTFT），便于横向对比
            gen_secs = 0.0
            gen_tokens = 0
            for r in ok_results:
                if r.get("total_ms") is not None and r.get("ttft_ms") is not None:
                    gen_secs += max(0.0, (r["total_ms"] - r["ttft_ms"]) / 1000.0)
                    gen_tokens += r.get("tokens") or 0
            decode_tps = round(gen_tokens / gen_secs, 1) if gen_secs > 0 else None
            host_counts = {}
            for r in ok_results:
                h = r.get("host") or "?"
                host_counts[h] = host_counts.get(h, 0) + 1
            served_by = ", ".join("%s×%d" % (h, n) for h, n in
                                  sorted(host_counts.items(), key=lambda x: -x[1]))
            yield _sse("summary", {
                "total": total,
                "ok": len(ok_results),
                "fail": total - len(ok_results),
                "total_tokens": total_tokens,
                "wall_s": round(wall, 1),
                "throughput_tps": round(total_tokens / wall, 1) if wall > 0 else 0.0,
                "decode_tps": decode_tps,
                "ttft_p50_ms": _pct(ttfts, 50),
                "ttft_p99_ms": _pct(ttfts, 99),
                "latency_p50_ms": _pct(latencies, 50),
                "latency_p99_ms": _pct(latencies, 99),
                "served_by": served_by,
                "degraded": bool(degraded_reason),
                "degraded_reason": degraded_reason or "",
            })
        except Exception as e:
            yield _sse("error", {"msg": "压测失败：%s" % e})
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
