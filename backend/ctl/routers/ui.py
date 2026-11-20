"""UI 状态：功能开关（config.yaml ui 段，只读下发）+ 集群卡顺序（ctl settings 表，
跨浏览器一致——用户判 localStorage 单机序「不会每次都会变吧」，二十一批续4 入库）。"""
import json
from typing import List

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .. import database as db
from ..config import settings
from ..errors import ApiError, VALIDATION_FAILED, ok
from .auth import get_current_user

router = APIRouter(prefix="/api", tags=["ui"])

CARD_ORDER_KEY = "card_order"
SERVICE_FAVS_KEY = "service_favs"


@router.get("/ui")
def get_ui_config(user: str = Depends(get_current_user)):
    return ok(settings.ui)


@router.get("/ui/card-order")
def get_card_order(user: str = Depends(get_current_user)):
    row = db.query_one("SELECT value FROM settings WHERE key=?", (CARD_ORDER_KEY,))
    try:
        order = json.loads(row["value"]) if row else []
    except (ValueError, TypeError):
        order = []
    return ok({"order": order if isinstance(order, list) else []})


class CardOrderReq(BaseModel):
    order: List[str]


@router.put("/ui/card-order")
def save_card_order(req: CardOrderReq, user: str = Depends(get_current_user)):
    ids = [str(x) for x in req.order][:200]
    db.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (CARD_ORDER_KEY, json.dumps(ids)))
    return ok({"order": ids})


@router.get("/ui/service-favs")
def get_service_favs(user: str = Depends(get_current_user)):
    """服务收藏：元素是 "mid#unit名"，跨浏览器一致（用户点名入库）。"""
    row = db.query_one("SELECT value FROM settings WHERE key=?", (SERVICE_FAVS_KEY,))
    try:
        favs = json.loads(row["value"]) if row else []
    except (ValueError, TypeError):
        favs = []
    return ok({"favs": favs if isinstance(favs, list) else []})


class ServiceFavsReq(BaseModel):
    favs: List[str]


@router.put("/ui/service-favs")
def save_service_favs(req: ServiceFavsReq, user: str = Depends(get_current_user)):
    seen, out = set(), []
    for x in req.favs:
        s = str(x).strip()
        if s and "#" in s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= 500:
            break
    db.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (SERVICE_FAVS_KEY, json.dumps(out)))
    return ok({"favs": out})


# ---------------- 界面偏好（跨浏览器/跨设备一致） ----------------
# 通用 key→JSON 口袋：settings 表加 ui.prefs. 前缀命名空间。
# 前端 prefs.js 负责载入/防抖写/旧 localStorage 键一次性迁移；这里是唯一权威。

import re as _re

PREFS_PREFIX = "ui.prefs."
_PREF_KEY_RE = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")  # 键名沿用组件既有形态（fpPrefs 含大写）


class PrefReq(BaseModel):
    key: str
    value: object


@router.get("/ui/prefs")
def get_prefs(user: str = Depends(get_current_user)):
    rows = db.query("SELECT key, value FROM settings WHERE key LIKE ?", (PREFS_PREFIX + "%",))
    out = {}
    for r in rows:
        try:
            out[r["key"][len(PREFS_PREFIX):]] = json.loads(r["value"])
        except ValueError:
            pass
    return ok({"prefs": out})


@router.put("/ui/prefs")
def put_pref(req: PrefReq, user: str = Depends(get_current_user)):
    if not _PREF_KEY_RE.match(req.key or ""):
        raise ApiError(VALIDATION_FAILED, "偏好键只允许小写字母/数字/_./-（1-64 位）")
    try:
        blob = json.dumps(req.value, ensure_ascii=False)
    except (TypeError, ValueError):
        raise ApiError(VALIDATION_FAILED, "偏好值必须是可 JSON 化的")
    if len(blob.encode("utf-8")) > 65536:
        raise ApiError(VALIDATION_FAILED, "单项偏好超过 64KB")
    db.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (PREFS_PREFIX + req.key, blob))
    return ok({"key": req.key})


# ---------------- 终端会话（标签+分屏布局，换浏览器不丢） ----------------
# 「你开过什么」是状态不是偏好：与 prefs 分开命名空间，按主机一行。

_TS_PREFIX = "term_sessions."
_HOST_KEY_RE = _re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


@router.get("/term/sessions")
def get_term_sessions(user: str = Depends(get_current_user)):
    rows = db.query("SELECT key, value FROM settings WHERE key LIKE ?", (_TS_PREFIX + "%",))
    out = {}
    for r in rows:
        try:
            out[r["key"][len(_TS_PREFIX):]] = json.loads(r["value"])
        except ValueError:
            pass
    return ok({"sessions": out})


class TermSessionReq(BaseModel):
    value: object


@router.put("/term/sessions/{host_id}")
def put_term_session(host_id: str, req: TermSessionReq, user: str = Depends(get_current_user)):
    if not _HOST_KEY_RE.match(host_id or ""):
        raise ApiError(VALIDATION_FAILED, "host_id 非法")
    try:
        blob = json.dumps(req.value, ensure_ascii=False)
    except (TypeError, ValueError):
        raise ApiError(VALIDATION_FAILED, "会话内容必须是可 JSON 化的")
    if len(blob.encode("utf-8")) > 262144:
        raise ApiError(VALIDATION_FAILED, "终端会话超过 256KB")
    db.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (_TS_PREFIX + host_id, blob))
    return ok({"host_id": host_id})


@router.delete("/term/sessions/{host_id}")
def del_term_session(host_id: str, user: str = Depends(get_current_user)):
    if not _HOST_KEY_RE.match(host_id or ""):
        raise ApiError(VALIDATION_FAILED, "host_id 非法")
    db.execute("DELETE FROM settings WHERE key=?", (_TS_PREFIX + host_id,))
    return ok({"host_id": host_id})
