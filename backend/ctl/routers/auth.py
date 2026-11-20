import time

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from .. import database as db
from ..config import settings
from ..errors import ApiError, JWT_INVALID, LOGIN_FAILED, VALIDATION_FAILED, ok
from ..schemas import LoginReq
from ..security import create_token, decode_token, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 登录限流：同一 (IP, 用户名) 15 分钟内最多 5 次尝试（防暴力破解）
_MAX_LOGIN_ATTEMPTS = 5
_LOGIN_WINDOW_SEC = 15 * 60
_login_attempts = {}


def _login_rate_limited(ip: str, username: str) -> bool:
    key = (ip or "?", (username or "").lower())
    now = time.time()
    if len(_login_attempts) > 1000:
        # 只清理已过期条目：整体 clear() 可被攻击者用大量不同 (IP,用户名) 触发，
        # 从而冲掉正在生效的限流
        expired = [k for k, (_, start) in _login_attempts.items()
                   if now - start > _LOGIN_WINDOW_SEC]
        for k in expired:
            del _login_attempts[k]
        if len(_login_attempts) > 1000:
            _login_attempts.clear()  # 兜底（全部条目都在窗口内时）
    count, start = _login_attempts.get(key, (0, now))
    if now - start > _LOGIN_WINDOW_SEC:
        count, start = 0, now
    count += 1
    _login_attempts[key] = (count, start)
    return count > _MAX_LOGIN_ATTEMPTS


SESSION_COOKIE = "llmlens_session"   # httpOnly：浏览器 JS 拿不到（XSS 偷不走），同源 img/ws/请求自动携带


def _bearer_or_cookie_or_query(request: Request) -> str:
    # 优先级：Authorization 头（curl/脚本/旧 e2e）→ httpOnly cookie（浏览器主通道）→ ?token=（遗留直链）
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    ck = request.cookies.get(SESSION_COOKIE, "")
    if ck:
        return ck
    return request.query_params.get("token", "")


def get_current_user(request: Request) -> str:
    if not settings.auth_enabled:
        return "local"
    token = _bearer_or_cookie_or_query(request)
    if not token:
        raise ApiError(JWT_INVALID, "未登录或登录已过期")
    try:
        payload = decode_token(token)
        return payload.get("sub", "unknown")
    except Exception:
        raise ApiError(JWT_INVALID, "未登录或登录已过期")


@router.get("/config")
def auth_config():
    return ok({"auth_enabled": settings.auth_enabled})


@router.post("/login")
def login(req: LoginReq, request: Request, response: Response):
    ip = request.client.host if request.client else ""
    if _login_rate_limited(ip, req.username):
        raise ApiError(LOGIN_FAILED, "尝试次数过多，请 15 分钟后再试")
    if not settings.auth_enabled:
        tok = create_token("local")
        response.set_cookie(SESSION_COOKIE, tok, max_age=settings.jwt_expire_hours * 3600,
                            httponly=True, samesite="lax", path="/")
        return ok({
            "token": tok,
            "expires_in": settings.jwt_expire_hours * 3600,
            "auth_enabled": False,
        })
    row = db.query_one("SELECT * FROM users WHERE username = ?", (req.username,))
    if row is None or not verify_password(req.password, row["password_hash"]):
        raise ApiError(LOGIN_FAILED, "账号或密码错误")
    tok = create_token(row["username"])
    response.set_cookie(SESSION_COOKIE, tok, max_age=settings.jwt_expire_hours * 3600,
                        httponly=True, samesite="lax", path="/")
    return ok({
        "token": tok,
        "expires_in": settings.jwt_expire_hours * 3600,
        "auth_enabled": True,
    })


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return ok(None)


@router.get("/me")
def me(user: str = Depends(get_current_user)):
    return ok({"username": user})


class ChangePasswordReq(BaseModel):
    old_password: str
    new_password: str


@router.post("/password")
def change_password(req: ChangePasswordReq, user: str = Depends(get_current_user)):
    """修改当前登录用户的密码（校验旧密码）"""
    if not settings.auth_enabled:
        raise ApiError(VALIDATION_FAILED, "鉴权已关闭，无需修改密码")
    row = db.query_one("SELECT * FROM users WHERE username = ?", (user,))
    if row is None or not verify_password(req.old_password, row["password_hash"]):
        raise ApiError(LOGIN_FAILED, "当前密码不正确")
    if len(req.new_password) < 6:
        raise ApiError(VALIDATION_FAILED, "新密码至少 6 位")
    db.execute("UPDATE users SET password_hash = ? WHERE username = ?",
               (hash_password(req.new_password), user))
    return ok({"changed": True})
