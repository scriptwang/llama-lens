"""P2 权限模型：users.role(admin|user) + user_grants(kind, pattern)。

语义（默认拒绝，全量按矩阵）：
- admin 或 auth 关闭：全量放行（单管理员时代的既有语义不变）。
- user：
  * 页面可见性 → page 二级点（host / gateway/overview…；见 PAGE_IDS）。
    页面点即接口组：guard 把 API 前缀映射到页面点，授了页面才可调该组接口。
    层级语义：授父点（gateway）覆盖全部子点；只授子点（gateway/keys）则
    主 tab 可见但其余子页 403。
  * 机器监控可见性 → host 授权（pattern 匹配 mid/alias/host(IP)/ctl id，fnmatch 通配），
    与 host 页面点叠加：页面点决定"能不能用监控页"，host 通配决定"看哪几台"。
  * 网关模型上限 → model 授权，在建 key 时收口（数据面热路径不做每请求权限查询）。
  * 不可下放（永远 admin，不进勾选 UI）：面板写操作、终端（=SSH=root 面）、
    用户管理、集群路由/重扫类管理端点（handler 层 _require_admin 二次收口）。
- 新建普通用户自动挂 DEFAULT_USER_PAGES 默认模板（网关消费者四件套）。

缓存：按 username 缓存 role+grants，任何 users/user_grants 写入后必须 invalidate()。
"""
import fnmatch
import threading

from fastapi import Request

from . import database as db
from .config import settings
from .errors import ApiError, FORBIDDEN, JWT_INVALID

GRANT_KINDS = ("page", "host", "model")
# 二级页面点；users（用户管理）admin 独有不可下放，故不在列表
PAGE_IDS = (
    "host",
    "gateway",
    "gateway/overview", "gateway/access", "gateway/test", "gateway/keys",
    "gateway/observe", "gateway/archive", "gateway/analytics",
)
DEFAULT_USER_PAGES = ("gateway/overview", "gateway/access", "gateway/test", "gateway/keys")

_cache = {}
_lock = threading.Lock()


def invalidate() -> None:
    with _lock:
        _cache.clear()


def get_perms(username: str) -> dict:
    with _lock:
        p = _cache.get(username)
    if p is not None:
        return p
    row = db.query_one("SELECT id, role FROM users WHERE username = ?", (username,))
    grants = {k: [] for k in GRANT_KINDS}
    if row is not None:
        for g in db.query("SELECT kind, pattern FROM user_grants WHERE user_id = ?",
                          (row["id"],)):
            grants.setdefault(g["kind"], []).append(g["pattern"])
    # 用户不存在（JWT 还没过期但账号已删）按最小权限处理
    p = {"user_id": row["id"] if row is not None else None,
         "role": row["role"] if row is not None else "user",
         "grants": grants}
    with _lock:
        _cache[username] = p
    return p


def is_admin(username: str) -> bool:
    return get_perms(username)["role"] == "admin"


def require_admin(username: str) -> None:
    if not is_admin(username):
        raise ApiError(FORBIDDEN, "需要管理员权限")


def match_any(patterns: list, *values) -> bool:
    for pat in patterns:
        for v in values:
            if v is not None and fnmatch.fnmatchcase(str(v), pat):
                return True
    return False


def host_visible(username: str, ref) -> bool:
    """ref 可以是 ctl id、mid、alias 或 IP/主机名；授权 pattern 命中任意一个即可见。

    数字 ref 先解析成 hosts 行再按整行匹配：授权写 IP 时，按 id 访问的路径
    （/api/hosts/7、/api/metrics?host_id=7）也能对上，不会出现「列表可见但详情 403」。
    """
    if is_admin(username) or not settings.auth_enabled:
        return True
    g = get_perms(username)["grants"]["host"]
    if not g:
        return False
    ref = str(ref)
    row = None
    if ref.isdigit():
        row = db.query_one("SELECT id, mid, alias, host FROM hosts WHERE id = ?", (int(ref),))
    else:
        # 非数字 ref 可能是 mid/alias/IP——任一都能解析到同一行，授权按整行匹配
        row = db.query_one(
            "SELECT id, mid, alias, host FROM hosts WHERE mid = ? OR alias = ? OR host = ?",
            (ref, ref, ref))
    if row is not None:
        return match_any(g, row["mid"], row["alias"], row["host"], row["id"])
    # 不在 ctl 库里的 registry id（如 config.yaml 静态主机）：直接对 ref 匹配
    return match_any(g, ref)


def visible_host_ids(username: str) -> set:
    """admin 返回 None（=不限制）；user 返回可见 ctl id 集合（默拒：无授权即空）。"""
    if is_admin(username) or not settings.auth_enabled:
        return None
    g = get_perms(username)["grants"]["host"]
    out = set()
    for r in db.query("SELECT id, mid, alias, host FROM hosts"):
        if match_any(g, r["mid"], r["alias"], r["host"], r["id"]):
            out.add(r["id"])
    return out


def _page_match(patterns: list, page: str) -> bool:
    """页面点匹配（精确 + 层级，不走 fnmatch——点是枚举不是通配）。

    - pattern == page：直接命中。
    - page 以 pattern+"/" 开头：授父盖子（授 gateway → gateway/keys 可用）。
    - pattern 以 page+"/" 开头：只授子点时主 tab 可见（授 gateway/keys → gateway 可见）。
    """
    for pat in patterns:
        if pat == page or page.startswith(pat + "/") or pat.startswith(page + "/"):
            return True
    return False


def can_page(username: str, page: str) -> bool:
    if is_admin(username) or not settings.auth_enabled:
        return True
    return _page_match(get_perms(username)["grants"]["page"], page)


def can_model(username: str, model: str) -> bool:
    """网关建 key 的模型天花板；无 model 授权 = 不能建任何模型的 key。"""
    if is_admin(username) or not settings.auth_enabled:
        return True
    return match_any(get_perms(username)["grants"]["model"], model or "")


# 网关管理面 API 前缀 → 页面点（长前缀在前；keys 的归属细滤在 handler 层叠加，
# refresh/rescan 等管理端点另有 _require_admin，两层墙不是一层）。
# status/hosts 是各网关页面共用的基础数据：映射到主点 gateway——
# 授了任意子点即可读（层级匹配），不强迫"必须授总览才能看 keys"。
_API_PAGES = (
    ("/api/gateway/status", "gateway"),
    ("/api/gateway/hosts", "gateway"),
    ("/api/gateway/keys", "gateway/keys"),
    ("/api/gateway/requests", "gateway/observe"),
    ("/api/gateway/stats", "gateway/observe"),
    # 观测页的拓扑汇聚卡：曾落 fallback gateway/overview——只授 observe 的
    # 消费者用户 403，观测页整卡坏（handler 层要的就是 observe）。
    ("/api/gateway/topology", "gateway/observe"),
    # 归档阈值读取：handler 层 _require_page(archive)，guard 曾落 overview——
    # 两处不同点导致只授 archive 的用户打不开归档页（GET /params 403）。
    ("/api/gateway/params", "gateway/archive"),
    ("/api/gateway/archive", "gateway/archive"),
    ("/api/gateway/analytics", "gateway/analytics"),
    ("/api/gateway/content", "gateway/analytics"),
    ("/api/gateway", "gateway/overview"),
)

# 任何登录用户可通的个人偏好（卡片排序/服务收藏——本人数据，无风险面）
_SELF_PATHS = ("/api/ui",)

# host 页面点放行集：列表类 GET + 带 host_id 的详情（host_id 再过 host 通配细滤）。
# 其余监控 GET（/api/config、/api/logs 等）仍 admin——可配置的是页面组，不是把
# 一切只读接口都摊开。
_USER_GET_PATHS = {"/api/health", "/api/hosts", "/api/hosts/engines",
                   "/api/ui", "/api/ui/card-order", "/api/ui/service-favs"}
_PUBLIC_PATHS = ("/api/health",)


def guard(request: Request) -> None:
    """挂在所有 UI 面 router 上的路由级依赖：auth 关闭直接放行（dev/测试语义不变）。

    全量矩阵：普通用户先过页面点，再过 host 通配；无点即 403（默认拒绝）。
    WebSocket 不挂这里（异常信封不同），ws.py 内联用 can_page/host_visible 检查。
    """
    if not settings.auth_enabled:
        return
    path, method = request.url.path, request.method
    if path.startswith("/api/auth"):
        return
    if method in ("GET", "HEAD", "OPTIONS") and path in _PUBLIC_PATHS:
        return
    from .routers.auth import get_current_user
    try:
        user = get_current_user(request)
    except ApiError:
        raise ApiError(JWT_INVALID, "未登录或登录已过期")
    if is_admin(user):
        return
    if path.startswith(_SELF_PATHS):
        return  # 个人偏好：登录即可，读写都是本人数据
    if path.startswith("/api/gateway"):
        page = next((pg for pfx, pg in _API_PAGES if path.startswith(pfx)),
                    "gateway/overview")
        if not can_page(user, page):
            raise ApiError(FORBIDDEN, "无权使用该网关功能")
        return  # 归属/管理细滤在 handler 层（key 只见自己的；管理类 _require_admin）
    if can_page(user, "host"):
        if method in ("GET", "HEAD", "OPTIONS"):
            hid = request.path_params.get("host_id") or request.query_params.get("host_id")
            if hid is not None:
                if not host_visible(user, hid):
                    raise ApiError(FORBIDDEN, "无权查看该主机")
                return
            if path in _USER_GET_PATHS:
                return
            raise ApiError(FORBIDDEN, "无权查看该数据")
        raise ApiError(FORBIDDEN, "该操作需要管理员权限")
    raise ApiError(FORBIDDEN, "无权查看该页面")
