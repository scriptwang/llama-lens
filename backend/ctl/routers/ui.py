"""UI 状态：功能开关（config.yaml ui 段，只读下发）+ 集群卡顺序（ctl settings 表，
跨浏览器一致——用户判 localStorage 单机序「不会每次都会变吧」，二十一批续4 入库）。"""
import json
from typing import List

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .. import database as db
from ..config import settings
from ..errors import ok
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
