import re
import time

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from .. import database as db
from .. import perm
from ..config import settings
from ..errors import ApiError, FORBIDDEN, JWT_INVALID, LOGIN_FAILED, VALIDATION_FAILED, ok
from ..schemas import LoginReq
from ..security import create_token, decode_token, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 登录限流：同一 (IP, 用户名) 15 分钟内失败达 5 次即锁（防暴力破解）。
# 只计失败：成功登录清零——正常使用（多端/重登）不受限，自动化误伤也是 bug。
_MAX_LOGIN_ATTEMPTS = 5
_LOGIN_WINDOW_SEC = 15 * 60
_login_attempts = {}


def _login_locked(ip: str, username: str) -> bool:
    key = (ip or "?", (username or "").lower())
    count, start = _login_attempts.get(key, (0, 0))
    return time.time() - start <= _LOGIN_WINDOW_SEC and count >= _MAX_LOGIN_ATTEMPTS


def _login_fail(ip: str, username: str):
    key = (ip or "?", (username or "").lower())
    now = time.time()
    count, start = _login_attempts.get(key, (0, now))
    if now - start > _LOGIN_WINDOW_SEC:
        count, start = 0, now
    _login_attempts[key] = (count + 1, start)
    if len(_login_attempts) > 1000:
        # 只清理已过期条目：整体 clear() 可被攻击者用大量不同 (IP,用户名) 触发，
        # 从而冲掉正在生效的限流
        expired = [k for k, (_, st) in _login_attempts.items()
                   if now - st > _LOGIN_WINDOW_SEC]
        for k in expired:
            del _login_attempts[k]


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
    if _login_locked(ip, req.username):
        raise ApiError(LOGIN_FAILED, "尝试次数过多，请 15 分钟后再试")
    if not settings.auth_enabled:
        tok = create_token("local")
        response.set_cookie(SESSION_COOKIE, tok, max_age=settings.jwt_expire_hours * 3600,
                            httponly=True, samesite="lax", path="/")
        return ok({
            "token": tok,
            "expires_in": settings.jwt_expire_hours * 3600,
            "auth_enabled": False,
            "role": "admin", "grants": {},
        })
    row = db.query_one("SELECT * FROM users WHERE username = ?", (req.username,))
    if row is None or not verify_password(req.password, row["password_hash"]):
        _login_fail(ip, req.username)
        raise ApiError(LOGIN_FAILED, "账号或密码错误")
    # 成功登录清空失败计数：限流只惩罚连续失败的猜密，不限制正常使用
    _login_attempts.pop((ip, req.username.lower()), None)
    tok = create_token(row["username"])
    response.set_cookie(SESSION_COOKIE, tok, max_age=settings.jwt_expire_hours * 3600,
                        httponly=True, samesite="lax", path="/")
    p = perm.get_perms(row["username"])
    return ok({
        "token": tok,
        "expires_in": settings.jwt_expire_hours * 3600,
        "auth_enabled": True,
        "username": row["username"], "role": p["role"], "grants": p["grants"],
    })


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return ok(None)


@router.get("/me")
def me(user: str = Depends(get_current_user)):
    if not settings.auth_enabled:
        # 鉴权关闭（本地/dev/测试）：等价管理员，前端不做隐藏
        return ok({"username": user, "role": "admin", "grants": {}})
    p = perm.get_perms(user)
    return ok({"username": user, "role": p["role"], "grants": p["grants"]})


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


# ---- 用户与授权管理（仅 admin；auth 关闭时 get_current_user="local"，
# perm.require_admin 对不存在的账号按 user 处理会 403——所以先判 auth_enabled）----

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff]{2,32}$")


class UserCreateReq(BaseModel):
    username: str
    password: str
    role: str = "user"
    # None=用默认模板（消费者四件套）；[]（显式空）=建号即无任何授权
    grants: list = None


class RoleReq(BaseModel):
    role: str


class GrantItem(BaseModel):
    kind: str
    pattern: str


class GrantsReq(BaseModel):
    grants: list


class AdminResetPwdReq(BaseModel):
    new_password: str


def _require_admin(user: str) -> None:
    if not settings.auth_enabled:
        return
    perm.require_admin(user)


def _last_admin(username: str) -> bool:
    row = db.query_one(
        "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND username != ?", (username,))
    own = db.query_one("SELECT role FROM users WHERE username = ?", (username,))
    return own is not None and own["role"] == "admin" and row["c"] == 0


@router.get("/users")
def users_list(user: str = Depends(get_current_user)):
    _require_admin(user)
    out = []
    for r in db.query("SELECT id, username, role, created_at FROM users ORDER BY id"):
        grants = [{"kind": g["kind"], "pattern": g["pattern"]} for g in
                  db.query("SELECT kind, pattern FROM user_grants WHERE user_id = ?", (r["id"],))]
        out.append({"id": r["id"], "username": r["username"], "role": r["role"],
                    "created_at": r["created_at"], "grants": grants})
    return ok(out)


@router.post("/users")
def users_create(req: UserCreateReq, user: str = Depends(get_current_user)):
    _require_admin(user)
    if not _USERNAME_RE.match(req.username or ""):
        raise ApiError(VALIDATION_FAILED, "用户名需为 2-32 位字母/数字/._- 或中文")
    if len(req.password or "") < 6:
        raise ApiError(VALIDATION_FAILED, "密码至少 6 位")
    if req.role not in ("admin", "user"):
        raise ApiError(VALIDATION_FAILED, "role 只能是 admin 或 user")
    if db.query_one("SELECT 1 FROM users WHERE username = ?", (req.username,)) is not None:
        raise ApiError(VALIDATION_FAILED, "用户名已存在")
    # 先验后写：grants 非法必须拦在 INSERT 之前，不留半成品账号
    rows = []
    if req.role == "user":
        if req.grants is None:
            rows = [{"kind": "page", "pattern": p} for p in perm.DEFAULT_USER_PAGES]
        else:
            for g in req.grants:
                kind, pattern = (g or {}).get("kind"), str((g or {}).get("pattern") or "")
                if kind not in perm.GRANT_KINDS:
                    raise ApiError(VALIDATION_FAILED, "kind 只能是 %s" % "|".join(perm.GRANT_KINDS))
                if not pattern or len(pattern) > 128:
                    raise ApiError(VALIDATION_FAILED, "pattern 不能为空且不超过 128 位")
                if kind == "page" and pattern not in perm.PAGE_IDS:
                    raise ApiError(VALIDATION_FAILED, "page 只能是 %s" % "|".join(perm.PAGE_IDS))
                rows.append({"kind": kind, "pattern": pattern})
    db.execute("INSERT INTO users (username, password_hash, role) VALUES (?,?,?)",
               (req.username, hash_password(req.password), req.role))
    if req.role == "user":
        # 建号即可带授权（页面点+通配符）；不带则挂默认模板：网关消费者四件套。
        # 观测/归档/分析与监控页必须显式授予——建号即全见不是「普通用户」该有的。
        uid = db.query_one("SELECT id FROM users WHERE username = ?", (req.username,))["id"]
        for g in {(r["kind"], str(r["pattern"])) for r in rows}:
            db.execute("INSERT OR IGNORE INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                       (uid, g[0], g[1]))
    perm.invalidate()
    return ok({"created": True})


@router.delete("/users/{username}")
def users_delete(username: str, user: str = Depends(get_current_user)):
    _require_admin(user)
    if username == user:
        raise ApiError(VALIDATION_FAILED, "不能删除当前登录账号")
    if db.query_one("SELECT 1 FROM users WHERE username = ?", (username,)) is None:
        raise ApiError(VALIDATION_FAILED, "用户不存在")
    if _last_admin(username):
        raise ApiError(VALIDATION_FAILED, "必须保留至少一个管理员")
    db.execute("DELETE FROM user_grants WHERE user_id = (SELECT id FROM users WHERE username = ?)",
               (username,))
    db.execute("DELETE FROM users WHERE username = ?", (username,))
    perm.invalidate()
    return ok({"deleted": True})


@router.put("/users/{username}/role")
def users_role(username: str, req: RoleReq, user: str = Depends(get_current_user)):
    _require_admin(user)
    if req.role not in ("admin", "user"):
        raise ApiError(VALIDATION_FAILED, "role 只能是 admin 或 user")
    if db.query_one("SELECT 1 FROM users WHERE username = ?", (username,)) is None:
        raise ApiError(VALIDATION_FAILED, "用户不存在")
    if req.role != "admin" and _last_admin(username):
        raise ApiError(VALIDATION_FAILED, "必须保留至少一个管理员")
    db.execute("UPDATE users SET role = ? WHERE username = ?", (req.role, username))
    perm.invalidate()
    return ok({"role": req.role})


@router.put("/users/{username}/grants")
def users_grants(username: str, req: GrantsReq, user: str = Depends(get_current_user)):
    """整组替换授权：[{kind,pattern}]。kind ∈ page|host|model；
    page 是二级枚举（见 perm.PAGE_IDS），host/model 支持 fnmatch 通配。"""
    _require_admin(user)
    row = db.query_one("SELECT id FROM users WHERE username = ?", (username,))
    if row is None:
        raise ApiError(VALIDATION_FAILED, "用户不存在")
    seen = set()
    for g in req.grants or []:
        kind, pattern = (g or {}).get("kind"), (g or {}).get("pattern")
        if kind not in perm.GRANT_KINDS:
            raise ApiError(VALIDATION_FAILED, "kind 只能是 %s" % "|".join(perm.GRANT_KINDS))
        if not pattern or len(str(pattern)) > 128:
            raise ApiError(VALIDATION_FAILED, "pattern 不能为空且不超过 128 位")
        if kind == "page" and str(pattern) not in perm.PAGE_IDS:
            raise ApiError(VALIDATION_FAILED,
                           "page 只能是 %s" % "|".join(perm.PAGE_IDS))
        key = (kind, str(pattern))
        if key in seen:
            continue
        seen.add(key)
        db.execute("INSERT OR IGNORE INTO user_grants (user_id, kind, pattern) VALUES (?,?,?)",
                   (row["id"], kind, str(pattern)))
    for kind in perm.GRANT_KINDS:
        keep = [p for (k, p) in seen if k == kind]
        marks = ",".join("?" * len(keep)) if keep else None
        sql = "DELETE FROM user_grants WHERE user_id = ? AND kind = ?"
        if marks:
            sql += " AND pattern NOT IN (%s)" % marks
        db.execute(sql, (row["id"], kind, *keep) if keep else (row["id"], kind))
    perm.invalidate()
    return ok({"grants": len(seen)})


@router.put("/users/{username}/password")
def users_reset_pwd(username: str, req: AdminResetPwdReq,
                    user: str = Depends(get_current_user)):
    _require_admin(user)
    if db.query_one("SELECT 1 FROM users WHERE username = ?", (username,)) is None:
        raise ApiError(VALIDATION_FAILED, "用户不存在")
    if len(req.new_password or "") < 6:
        raise ApiError(VALIDATION_FAILED, "新密码至少 6 位")
    db.execute("UPDATE users SET password_hash = ? WHERE username = ?",
               (hash_password(req.new_password), username))
    return ok({"changed": True})
