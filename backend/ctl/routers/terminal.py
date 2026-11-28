"""终端：WebSocket 交互式 shell（xterm.js ↔ paramiko invoke_shell）+ SFTP 文件管理。

- 终端走独立 SSH 连接（不进命令池，避免长会话占满池槽位），断开即释放。
- 文件管理走命令池（短操作）：列目录 / 上传 / 下载 / 新建目录 / 删除。
- 终端与文件管理都使用主机管理里配置的 SSH 用户登录。
"""
import asyncio
import io
import json
import logging
import os
import queue
import socket
import re
import shlex

import stat as statmod
import threading
import time
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, UploadFile, WebSocket, WebSocketDisconnect

from .. import database as db
from .. import modelscan
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from .. import perm
from ..config import settings
from ..errors import ApiError, FILE_NOT_FOUND, SSH_UNREACHABLE, VALIDATION_FAILED, ok
from ..routers.auth import get_current_user
from ..routers.hosts import get_host_row, host_to_conn_dict
from ..security import decode_token
from ..ssh_pool import exec_cmd, pool, sftp_exists

router = APIRouter(prefix="/api/hosts", tags=["terminal"])
# WS 端点必须走这个 router：main.py 给 HTTP router 统一挂 Depends(perm.guard)，
# 而 FastAPI 的 router-level dependency 同样作用于 websocket 路由——guard(request)
# 在 WS 路由拿不到 Request，直接 TypeError → 握手 500（2026-11-28 r4-G4：
# auth 开启后终端/磁盘占用 WS 全员断）。WS 鉴权改为 handler 内联（同 ws.py 模式），
# 且必须同时补角色/可见性——只拆 guard 会留下 r4-G5 越权侧门。
ws_router = APIRouter(prefix="/api/hosts", tags=["terminal-ws"])
log = logging.getLogger("llmlens.terminal")

MAX_UPLOAD_BYTES = 2 * 1024 ** 3  # 单文件上传上限 2GB
CHUNK = 256 * 1024
DL_CHUNK = 1024 * 1024  # 下载读块：exec 通道 cat 裸字节流，1MB/次
DU_TIMEOUT = 60  # du 上限：再大的目录也不该让前端一直转


def _ws_user(token: Optional[str]) -> str:
    if not settings.auth_enabled:
        return "local"   # 与 get_current_user 同款语义：auth 关闭无需 token
    if not token:
        raise ApiError(3001, "缺少 token")
    try:
        payload = decode_token(token)
    except Exception:
        raise ApiError(3001, "token 无效或已过期")
    return payload.get("sub") or ""


def _ws_guard(user: str, host_id, kind: str) -> None:
    """WS 内联权限（guard 挂不到 WS 路由，见 ws_router 注释）。

    - terminal：admin 独有——权限页文案承诺「写操作/终端/用户管理永远是管理员的」，
      后端必须与文案一致（r4-G5：此前只验登录，任何账号可对任意 host_id 开交互 shell）。
    - du_stream：与 HTTP GET files 同款「host 可见」语义（guard 对 GET /api/hosts/{id}/files
      做 can_page(host)+host_visible，WS 不能比 HTTP 宽）。
    auth 关闭 = 单用户 dev 语义，直通（与 perm.guard 一致）。
    """
    if not settings.auth_enabled:
        return
    if kind == "terminal":
        if not perm.is_admin(user):
            raise ApiError(3001, "终端仅限管理员使用")
    else:
        if not perm.can_page(user, "host") or not perm.host_visible(user, host_id):
            raise ApiError(3001, "无权查看该主机")


# ---------------- 会话保持（tmux） ----------------
# 终端跑在 tmux 会话里：页面刷新/面板重启后重连即恢复原场景（命令历史、运行中程序都在）。
# 主机无 tmux 时自动回退普通 shell（功能可用但不保持）。
_TMUX_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _tmux_exec(client, cmd: str) -> Optional[str]:
    """独立通道跑短命令（tmux 探测/杀会话），不占用主 shell 通道。"""
    try:
        ch = client.get_transport().open_session()
        ch.settimeout(5)
        ch.exec_command(cmd)
        out = ch.makefile("rb").read(4096).decode("utf-8", "replace")
        ch.close()
        return out
    except Exception:
        return None


def _has_tmux(client) -> bool:
    out = _tmux_exec(client, "command -v tmux")
    return bool(out and out.strip())


def _tmux_boot_cmds(name: str) -> tuple:
    """attach 前的两步准备，返回 (独立通道预置命令, 主通道命令)。

    刻意**不开 tmux mouse**（2026-11-12 晚开过一版，当晚撤回）：mouse on 会把
    左键拖拽整个喂给 tmux，xterm.js 就拿不到选区——高亮松手即消失、复制失效，
    用户点名「选中后要能消失不了…选中就要能复制」。滚轮改由前端合成 tmux 按键
    （C-b [ 进 copy-mode + PgUp/PgDn；2026-11-19 撤「闲置 800ms 自动 Esc」——
    用户实报「刷到中间后自己跳到尾巴上」，上翻视图现常驻），这里只需把
    会话 prefix 钉死成 C-b（会话级 set -t，tmux 3.0a+；**绝不 set -g**——用户
    自己 tmux 的全局偏好面板无权改），前端才不用猜用户 ~/.tmux.conf 把 prefix
    改成了什么。
    attach 命令不能带尾巴（tmux 的 \\; 要等 attach 退出才执行后续），所以先走
    _tmux_exec 独立通道备会话，再 attach；-d 保持
    「本连接是唯一客户端」的既有语义（attach-session -d = detach 其他客户端，
    从 tmux 0.x 一路活到 3.6，2026-11-12 在 tvai 3.4 / 2080ai 3.6 双机实测存活。
    **不要想用 -D/-k**：attach -D 是 tmux 3.6 才加的 flag，3.4 报
    「unknown flag -D」exit 1；-k 从来没进过 attach-session——两者都曾把终端
    秒断成「会话已结束」（同日晚实锤两轮）。new-session -d 撞已存在会话时
    stderr 吞掉，与旧命令 new-session -A 容错等价）。name 已过白名单。
    """
    return ("tmux new-session -d -s %s 2>/dev/null; tmux set -t %s prefix C-b" % (name, name),
            "tmux attach -d -t %s" % name)


def _norm_path(path: str) -> str:
    p = os.path.normpath(path or "/")
    if not p.startswith("/"):
        raise ApiError(VALIDATION_FAILED, "路径必须是绝对路径")
    return p


@ws_router.websocket("/{host_id}/terminal/ws")
async def terminal_ws(ws: WebSocket, host_id: int, token: Optional[str] = None,
                      session: Optional[str] = None):
    token = token or ws.cookies.get("llmlens_session", "")   # 浏览器同源 ws 自动带 httpOnly cookie
    await ws.accept()
    client = None
    channel = None
    stop = threading.Event()
    loop = asyncio.get_running_loop()
    input_q: "queue.Queue" = queue.Queue()

    async def send(obj: dict):
        # send 失败 = 连接已断。starlette 此时把 application_state 置为 DISCONNECTED，
        # 之后任何 receive_* 都会抛 RuntimeError("WebSocket is not connected")。
        # 所以这里除了吞异常，还必须 stop.set()：让 reader/writer 线程和主接收循环一起收摊，
        # 否则主循环下一次 receive_text() 就变成整屏 ASGI traceback
        # （实测触发路径：前端关标签 → 发 kill → 立即断开 → tmux 会话被杀 → reader 读到 EOF
        #   → 这里 send({"state":"closed"}) 失败 → 主循环 receive_text() 抛错）。
        try:
            await ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            stop.set()

    async def safe_close():
        # 客户端可能已经先断开（浏览器关标签/前端主动重连）。此时再 close() 会抛
        # RuntimeError("Cannot call \"send\" once a close message has been sent")，
        # 把一次正常的「主机不可达」变成整屏 ASGI traceback。
        try:
            await ws.close()
        except Exception:
            pass

    try:
        _ws_guard(_ws_user(token), host_id, "terminal")
        row = get_host_row(host_id)
        client = await asyncio.to_thread(pool.create_client, host_to_conn_dict(row))
    except Exception as e:
        await send({"type": "status", "state": "error", "reason": getattr(e, "msg", str(e))})
        await safe_close()
        return

    # 会话保持：tmux 会话名（前端生成并持久化）；非法名忽略 → 普通 shell
    tmux_name = session if (session and _TMUX_NAME_RE.match(session)) else None
    persist = False
    try:
        channel = client.get_transport().open_session()
        channel.get_pty(term="xterm-256color", width=80, height=24)
        if tmux_name and await asyncio.to_thread(_has_tmux, client):
            # 滚轮滚动（2026-11-12 用户报「输出超过屏幕高度没法滚动」）：tmux 的 mouse
            # 默认 off，attach 后滚轮既不被转发也不落 xterm 回滚缓冲（备用屏），全盘失灵。
            # attach 不能带尾巴（\; 要等 attach 退出才执行后续），先独立通道备好再 attach。
            pre_cmd, exec_cmd = _tmux_boot_cmds(tmux_name)
            await asyncio.to_thread(_tmux_exec, client, pre_cmd)
            channel.exec_command(exec_cmd)
            persist = True
        else:
            channel.invoke_shell()
        # 不设 recv 超时：reader 线程阻塞等待，shell 空闲不中断；WS 断开时 close channel 使其退出
    except Exception as e:
        await send({"type": "status", "state": "error", "reason": f"打开 shell 失败：{e}"})
        client.close()
        await safe_close()
        return

    def reader():
        while not stop.is_set():
            try:
                data = channel.recv(65536)
            except Exception:
                break
            if not data:
                break
            try:
                asyncio.run_coroutine_threadsafe(
                    send({"type": "output", "data": data.decode("utf-8", "replace")}), loop
                )
            except Exception:
                break
        try:
            asyncio.run_coroutine_threadsafe(send({"type": "status", "state": "closed"}), loop)
        except Exception:
            pass

    def writer():
        # 输入/resize 走独立线程：paramiko sendall 是阻塞调用，通道缓冲满时（远端暂不读，
        # 如 vim -- More -- / 慢操作）绝不能阻塞事件循环，否则整个面板卡死
        while not stop.is_set():
            try:
                item = input_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                kind, payload = item
                if kind == "in":
                    channel.sendall(payload)
                else:
                    channel.resize_pty(payload[0], payload[1])
            except Exception:
                break

    threading.Thread(target=reader, daemon=True).start()
    threading.Thread(target=writer, daemon=True).start()
    await send({"type": "status", "state": "ready", "persist": persist})

    try:
        while not stop.is_set():
            msg = await ws.receive_text()
            try:
                m = json.loads(msg)
            except Exception:
                continue
            mtype = m.get("type")
            if mtype == "input":
                data = m.get("data", "")
                if data:
                    input_q.put(("in", data.encode("utf-8")))
            elif mtype == "resize":
                try:
                    input_q.put(("resize", (int(m.get("cols", 80)), int(m.get("rows", 24)))))
                except (TypeError, ValueError):
                    pass
            elif mtype == "kill" and tmux_name:
                # 前端关闭标签时显式杀 tmux 会话；WS 断开本身不杀（刷新后要重连恢复）
                await asyncio.to_thread(_tmux_exec, client, f"tmux kill-session -t {tmux_name}")
    except (WebSocketDisconnect, RuntimeError):
        # RuntimeError：连接在 await 期间被对端关掉（starlette 状态检查），与断线同义，
        # 走 finally 释放 SSH，不需要 traceback。
        pass
    finally:
        stop.set()
        input_q.put(None)
        for closer in (lambda: channel.close(), lambda: client.close()):
            try:
                closer()
            except Exception:
                pass


# ---------------- 文件管理（SFTP） ----------------

class MkdirReq(BaseModel):
    path: str


def _list_dir(client, path: str) -> list:
    sftp = client.open_sftp()
    try:
        entries = []
        for attr in sftp.listdir_attr(path):
            entries.append({
                "name": attr.filename,
                # listdir_attr 走 lstat：符号链接不会算进 is_dir，mode 里带 S_IFLNK 由前端识别
                "is_dir": statmod.S_ISDIR(attr.st_mode),
                "size": attr.st_size or 0,
                "mtime": attr.st_mtime or 0,
                "mode": attr.st_mode,
                "uid": attr.st_uid,
                "gid": attr.st_gid,
            })
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    finally:
        sftp.close()
    # 软链指向哪：一条 find 批量取本层全部链接目标（%l），不逐条 lstat
    if any((e["mode"] or 0) & 0o170000 == 0o120000 for e in entries):
        try:
            _code, out, _err = exec_cmd(client, f"find {shlex.quote(path)} -maxdepth 1 -type l -printf '%f\t%l\n' 2>/dev/null", timeout=10)
            for line in (out or "").splitlines():
                nm, _, tgt = line.partition("\t")
                for e in entries:
                    if e["name"] == nm:
                        e["link_target"] = tgt
                        break
        except Exception:
            pass  # 拿不到指向不影响列表（行内不显灰字）
    return entries


@router.get("/{host_id}/files")
def list_files(host_id: int, path: str = "/", user: str = Depends(get_current_user)):
    p = _norm_path(path)
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        try:
            entries = _list_dir(client, p)
        except IOError:
            raise ApiError(FILE_NOT_FOUND, f"目录不存在或不可读：{p}")
        return ok({"path": p, "entries": entries})
    finally:
        pool.checkin(client)


@router.post("/{host_id}/files/upload")
async def upload_file(host_id: int, path: str = Form("/"), file: UploadFile = File(...),
                      user: str = Depends(get_current_user)):
    # 独立 SSH 连接：大文件上传可能持续数分钟，不能占用命令池槽位（会阻塞监控轮询/服务操作）
    p = _norm_path(path)
    row = get_host_row(host_id)
    client = await asyncio.to_thread(pool.create_client, host_to_conn_dict(row))
    sftp = None
    try:
        name = os.path.basename(file.filename or "upload") or "upload"
        dst = os.path.join(p, name)
        sftp = client.open_sftp()
        written = 0
        with sftp.open(dst, "w") as f:
            while True:
                chunk = await file.read(CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise ApiError(VALIDATION_FAILED, "文件超过 2GB 上传上限")
                f.write(chunk)
        modelscan.on_fs_change(host_id, dst)   # 上传的模型文件立即可见（后缀不匹配则内部忽略）
        return ok({"path": dst, "size": written})
    except IOError:
        raise ApiError(FILE_NOT_FOUND, f"目标目录不存在或不可写：{p}")
    finally:
        if sftp:
            sftp.close()
        try:
            client.close()
        except Exception:
            pass


@router.get("/{host_id}/files/download")
def download_file(host_id: int, path: str, token: Optional[str] = None,
                  user: str = Depends(get_current_user)):
    """下载走独立 SSH 连接 + 浏览器原生流式下载（支持 ?token= 直链，<a href> 直接下载）。

    不用命令池：大文件传输可能持续数分钟，占池会阻塞监控轮询/服务操作导致全局卡顿。
    前端用直链而非 fetch+blob：浏览器直接流式写盘，不吃内存。
    """
    p = _norm_path(path)
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))

    def gen():
        # 用 exec 通道 cat 文件：裸 SSH 字节流，绕过 SFTP 逐包请求/应答开销（实测比 SFTP 快数倍）
        transport = client.get_transport()
        channel = transport.open_session()
        try:
            channel.exec_command(f"cat {shlex.quote(p)}")
            while True:
                chunk = channel.recv(DL_CHUNK)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                channel.close()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

    try:
        sftp = client.open_sftp()
        st = sftp.stat(p)
        sftp.close()
    except IOError:
        client.close()
        raise ApiError(FILE_NOT_FOUND, f"文件不存在：{p}")
    if statmod.S_ISDIR(st.st_mode):
        # 此前对目录执行 cat 会产出一个空文件：看着像下载成功，实际啥都没有
        client.close()
        raise ApiError(VALIDATION_FAILED, f"这是目录，请用右键【打包下载 (.tar.gz)】：{p}")
    size = st.st_size
    return StreamingResponse(
        gen(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": _disposition(os.path.basename(p)),
                 "Content-Length": str(size or "")},
    )


@router.post("/{host_id}/files/mkdir")
def mkdir(host_id: int, req: MkdirReq, user: str = Depends(get_current_user)):
    p = _norm_path(req.path)
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        sftp = client.open_sftp()
        try:
            sftp.mkdir(p)
        except IOError as e:
            raise ApiError(VALIDATION_FAILED, f"创建目录失败：{e}")
        finally:
            sftp.close()
        return ok({"path": p})
    finally:
        pool.checkin(client)


def _rmtree_sftp(sftp, path: str):
    for attr in sftp.listdir_attr(path):
        sub = os.path.join(path, attr.filename)
        if statmod.S_ISDIR(attr.st_mode):
            _rmtree_sftp(sftp, sub)
            sftp.rmdir(sub)
        else:
            sftp.remove(sub)
    sftp.rmdir(path)


def _marks_like_prefix(p: str) -> str:
    # 路径当 LIKE 模式用必须转义：下划线/百分号是通配符，漏转义会误伤兄弟路径
    return p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"


def _cascade_marks_drop(host_id: int, p: str) -> None:
    """删除文件/目录后清掉它及其子路径的标签。孤儿标签留在 tag 视图里指向幽灵路径，
    点击定位只会得到红条报错——用户故事 S12 暴露的缺陷。"""
    db.get_conn().execute(
        "DELETE FROM file_marks WHERE host_id=? AND (path=? OR path LIKE ? ESCAPE '\\')",
        (host_id, p, _marks_like_prefix(p)))
    db.get_conn().commit()


def _cascade_marks_move(host_id: int, src: str, dst: str) -> None:
    """重命名/移动后把标签迁到新路径（自身 + 子树），否则旧标签成孤儿、新路径丢标。"""
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT path, color, starred, note, dir FROM file_marks"
        " WHERE host_id=? AND (path=? OR path LIKE ? ESCAPE '\\')",
        (host_id, src, _marks_like_prefix(src))).fetchall()
    for r in rows:
        newp = dst if r["path"] == src else dst + r["path"][len(src):]
        conn.execute("DELETE FROM file_marks WHERE host_id=? AND path=?", (host_id, r["path"]))
        # OR REPLACE：dst 可能留有历史孤儿 mark（级联修复前删的文件），撞 UNIQUE 会把 rename 变 500
        conn.execute(
            "INSERT OR REPLACE INTO file_marks (host_id, path, color, starred, note, dir, updated_at)"
            " VALUES (?,?,?,?,?,?,datetime('now'))",
            (host_id, newp, r["color"], r["starred"], r["note"], r["dir"]))
    if rows:
        conn.commit()


@router.delete("/{host_id}/files")
def delete_file(host_id: int, path: str, user: str = Depends(get_current_user)):
    p = _norm_path(path)
    if p == "/":
        raise ApiError(VALIDATION_FAILED, "不允许删除根目录")
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        sftp = client.open_sftp()
        try:
            attr = sftp.stat(p)
        except IOError:
            raise ApiError(FILE_NOT_FOUND, f"不存在：{p}")
        try:
            if statmod.S_ISDIR(attr.st_mode):
                _rmtree_sftp(sftp, p)
            else:
                sftp.remove(p)
        except IOError as e:
            raise ApiError(VALIDATION_FAILED, f"删除失败：{e}")
        finally:
            sftp.close()
        _cascade_marks_drop(host_id, p)
        modelscan.on_fs_change(host_id, p, is_dir=statmod.S_ISDIR(attr.st_mode))
        return ok({"path": p})
    finally:
        pool.checkin(client)


# ---------------- 属性 / 目录大小 / 打包下载 / 重命名 / 权限 ----------------

# GNU stat 一次取全属性（含 uid/gid 到用户名的映射，SFTP 做不到）
_STAT_FMT = "%F\t%a\t%A\t%u\t%U\t%g\t%G\t%s\t%y\t%x\t%z\t%i\t%h\t%N"
_STAT_KEYS = ("type", "mode_octal", "mode_symbolic", "uid", "user", "gid", "group",
              "size", "mtime", "atime", "ctime", "inode", "nlink", "target_raw")
_NANO_RE = re.compile(r"\.\d+")


def _remote_stat(client, p: str, follow: bool = False):
    """文件属性。优先远端 stat（带用户名/符号链接目标/ctime），缺 stat 时退回 SFTP。
    follow=True 用 stat -L 跟随符号链接拿**目标**类型（点开链接进目录要用）。"""
    flag = "-L " if follow else ""
    code, out, _err = exec_cmd(client, f"stat {flag}-c '{_STAT_FMT}' -- {shlex.quote(p)}", timeout=10)
    line = (out or "").strip("\n")
    if code == 0 and line:
        parts = line.split("\t")
        if len(parts) == len(_STAT_KEYS):
            info = dict(zip(_STAT_KEYS, parts))
            target = ""
            if " -> " in info["target_raw"]:
                target = info["target_raw"].split(" -> ", 1)[1].strip("'")
            del info["target_raw"]
            info["symlink_target"] = target
            for k in ("mtime", "atime", "ctime"):
                info[k] = _NANO_RE.sub("", info[k]).strip()
            info["size"] = int(info["size"]) if info["size"].isdigit() else 0
            info["is_dir"] = info["type"] == "directory"
            info["path"] = p
            info["name"] = os.path.basename(p)
            info["stat_source"] = "stat"
            return info
    # 退回 SFTP：拿不到用户名/ctime，但属性对话框仍可显示基本项
    sftp = client.open_sftp()
    try:
        attr = sftp.stat(p)
    except IOError:
        return None
    finally:
        sftp.close()
    is_link = statmod.S_ISLNK(attr.st_mode or 0)
    return {
        "path": p, "name": os.path.basename(p),
        "type": "symbolic link" if is_link else ("directory" if statmod.S_ISDIR(attr.st_mode or 0) else "regular file"),
        "mode_octal": oct(statmod.S_IMODE(attr.st_mode or 0))[2:],
        "mode_symbolic": statmod.filemode(attr.st_mode or 0),
        "uid": attr.st_uid, "user": "", "gid": attr.st_gid, "group": "",
        "size": attr.st_size or 0,
        "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(attr.st_mtime or 0)),
        "atime": "", "ctime": "", "inode": "", "nlink": "", "symlink_target": "",
        "is_dir": statmod.S_ISDIR(attr.st_mode or 0), "stat_source": "sftp",
    }


def _disposition(filename: str) -> str:
    """Content-Disposition：ASCII 回退名 + RFC 5987 UTF-8 名（中文名此前会让响应头编码失败）。"""
    ascii_name = filename.encode("ascii", "ignore").decode().strip() or "download"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'


@router.get("/{host_id}/files/stat")
def file_stat(host_id: int, path: str, follow: int = 0, user: str = Depends(get_current_user)):
    p = _norm_path(path)
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        info = _remote_stat(client, p, follow=bool(follow))
        if info is None:
            raise ApiError(FILE_NOT_FOUND, f"不存在：{p}")
        return ok(info)
    finally:
        pool.checkin(client)


@router.get("/{host_id}/files/du")
def file_du(host_id: int, path: str, user: str = Depends(get_current_user)):
    """目录大小（du -sk，1KB 块）。独立连接：大目录可能几十秒，不能占命令池槽位。"""
    p = _norm_path(path)
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))
    try:
        code, out, _err = exec_cmd(client, f"du -sk -- {shlex.quote(p)}", timeout=DU_TIMEOUT)
        line = (out or "").strip().split()
        if code != 0 or not line or not line[0].isdigit():
            raise ApiError(VALIDATION_FAILED, f"统计目录大小失败（主机 du 不可用或目录不可读）：{p}")
        return ok({"path": p, "size_kb": int(line[0]), "size": int(line[0]) * 1024})
    finally:
        try:
            client.close()
        except Exception:
            pass


# ---------------- 磁盘占用（SpaceSniffer 式 treemap，懒下钻：只算当前层 + 子目录一层内嵌）----------------
# 性能铁律同搜索：远端 timeout 硬杀不留僵尸；截断如实标 partial，绝不假装扫完。
# 文件按该层封顶 500 条大者在前（找大文件的视图，小文件本来就不是主角）。

@router.get("/{host_id}/files/du_tree")
def file_du_tree(host_id: int, path: str, timeout_s: int = 30, user: str = Depends(get_current_user)):
    p = _norm_path(path)
    T = max(1, min(int(timeout_s or 30), 120))
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))
    try:
        # stdbuf -oL（GNU coreutils 有，busybox 缺→$_S 空=裸 du）：行缓冲让 timeout 硬杀前已扫出的行保住。
        # 单命令单跑：绝不用 || 串行回退（双跑会把总时长撑爆 paramiko 超时）
        q = shlex.quote(p)
        # 注意：du 的 -s 与 --max-depth/-d 互斥（GNU 直接报错），用 -k 不限深汇总行即可
        # -x 不跨文件系统：根级扫挂载点里的网络盘(CIFS/NFS 数百 GB)是 205s→6s 的元凶；挂载点双击下钻即可(起点已在该 fs 内，-x 照常扫)
        du_cmd = ("{ timeout " + str(T) + " $(command -v stdbuf >/dev/null 2>&1 && echo stdbuf -oL) du -k -x --max-depth=2 -- " + q +
                  " 2>/tmp/.du_tree_err; _rc=$?; [ $_rc -ne 0 ] && [ $_rc -ne 124 ] &&"
                  " { timeout " + str(T) + " du -k -x -d 2 " + q + " 2>/dev/null; _rc=$?; };"
                  " echo -n $'\\n__RC__'$_rc; }")
        _code, out, _err = exec_cmd(client, du_cmd, timeout=T + 15)
        rc = None
        entries = []
        for ln in (out or "").splitlines():
            if ln.startswith("__RC__"):
                rc = ln[6:]; continue
            parts = ln.split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            d = parts[1].rstrip("/") or "/"  # 根行 "/" rstrip 后为空串——不兜底会 IndexError
            if d != p:
                entries.append((int(parts[0]), d))
        if rc not in ("0", "1", "124") and not entries:
            _c2, err_snip, _e2 = exec_cmd(client, "head -c 200 /tmp/.du_tree_err 2>/dev/null", timeout=10)
            raise ApiError(VALIDATION_FAILED, f"统计失败（主机 du 不可用或目录不可读）：{p}" + (f" [{err_snip.strip()[:160]}]" if (err_snip or "").strip() else ""))
        # rc=1 是 du 对不可读子目录的常规噪音；rc=124 是超时硬杀——都算部分结果，如实标注
        partial = rc == "124" or (rc == "1" and not entries)

        def parent_of(d):
            q = d.rsplit("/", 1)[0]
            return q or "/"

        dirs = {}
        root_kb = None
        lines0 = [(kb, d) for kb, d in entries]
        for kb, d in lines0:
            if parent_of(d) == p:
                dirs[d] = {"name": d.rsplit("/", 1)[1], "path": d, "kb": kb, "children": []}
        for kb, d in lines0:
            par = parent_of(d)
            if par != p and par in dirs:
                dirs[par]["children"].append({"name": d.rsplit("/", 1)[1], "path": d, "kb": kb})
        # 根大小：du 正常结束时含根行；截断时由子项求和（如实标注，不冒充精确）
        for kb, d in lines0:
            if d == p:
                root_kb = kb; break

        f_cmd = ("{ timeout " + str(min(T, 20)) + " find " + shlex.quote(p) +
                 " -maxdepth 1 -type f ! -lname '*' -printf '%s\\t%p\\n' 2>/dev/null | sort -rn | head -n 500;"
                 " echo -n $'\\n__RC__'$?; }")
        _fcode, fout, _ferr = exec_cmd(client, f_cmd, timeout=min(T, 20) + 15)
        frc = None
        files = []
        for ln in (fout or "").splitlines():
            if ln.startswith("__RC__"):
                frc = ln[6:]; continue
            parts = ln.split("\t", 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            fp = parts[1]
            files.append({"name": fp.rsplit("/", 1)[1], "path": fp, "kb": max(1, (int(parts[0]) + 1023) // 1024)})
        if frc == "124":
            partial = True
        if root_kb is None:
            root_kb = sum(d["kb"] for d in dirs.values()) + sum(f["kb"] for f in files)
        return ok({"path": p, "kb": root_kb, "dirs": sorted(dirs.values(), key=lambda x: -x["kb"]),
                   "files": files, "partial": partial})
    finally:
        try:
            client.close()
        except Exception:
            pass



# ---------------- 磁盘占用流式扫描（SpaceSniffer 式逐块生长）----------------
@ws_router.websocket("/{host_id}/files/du_stream")
async def files_du_stream(ws: WebSocket, host_id: int, path: str, timeout_s: int = 900,
                          token: Optional[str] = None):
    """du --max-depth=2 逐行流推：一行到达=该子树已完整，前端即时成块。
    事件：start → file× → dir×/sub×（du 后序：子先于父）→ root → done{partial}；失败 err。
    与 HTTP du_tree 并存：HTTP 供 API/e2e 一次性取，ws 供界面实时生长。"""
    token = token or ws.cookies.get("llmlens_session", "")   # 同源 ws 自动带 httpOnly cookie
    await ws.accept()
    stop = threading.Event()
    q: "queue.Queue" = queue.Queue()

    async def send(obj):
        try:
            await ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            stop.set()

    try:
        _ws_guard(_ws_user(token), host_id, "du")
        p = _norm_path(path)
        # 界面不暴露超时：扫到完为止（15 分钟仅为防僵尸 ssh 的后台安全网，非产品概念）
        T = max(1, min(int(timeout_s or 900), 1800))
        row = get_host_row(host_id)
    except Exception as e:
        await send({"ev": "err", "msg": getattr(e, "msg", str(e))})
        try:
            await ws.close()
        except Exception:
            pass
        return

    def parent_of(d):
        return d.rsplit("/", 1)[0] or "/"

    def scan():
        # 工作线程：解析即入队；None 收摊。绝不阻塞事件循环。
        try:
            client = pool.create_client(host_to_conn_dict(row))
        except Exception as e:
            q.put({"ev": "err", "msg": getattr(e, "msg", str(e))}); q.put(None); return
        chan = None
        try:
            # 1) 本级文件先行（多数秒内完成，文件块先落画布）
            f_cap = min(T, 120)
            f_cmd = ("{ timeout " + str(f_cap) + " find " + shlex.quote(p) +
                     " -maxdepth 1 -type f ! -lname '*' -printf '%s\\t%p\\n' 2>/dev/null | sort -rn | head -n 500;"
                     " echo -n $'\\n__RC__'$?; }")
            _c, fout, _e = exec_cmd(client, f_cmd, timeout=f_cap + 10)
            fpartial = False
            for ln in (fout or "").splitlines():
                if ln.startswith("__RC__"):
                    if ln[6:] == "124": fpartial = True
                    continue
                parts = ln.split("\t", 1)
                if len(parts) != 2 or not parts[0].isdigit(): continue
                fp = parts[1]
                q.put({"ev": "file", "name": fp.rsplit("/", 1)[1], "path": fp,
                       "kb": max(1, (int(parts[0]) + 1023) // 1024)})
            if stop.is_set(): return
            # 1.5) 挂载点清单：du -x 根级不含挂载点(网络盘等)内容——前端需标出"可下钻"
            try:
                _c3, mout, _e3 = exec_cmd(client, "awk '$2 ~ /^\\// {print $2}' /proc/mounts | sort -u", timeout=8)
                mps = [x.strip() for x in (mout or "").splitlines()
                       if x.strip() and x.strip() != p and not re.match(r"^/(proc|sys|dev|run)(/|$)", x.strip())]
                if mps: q.put({"ev": "mnt", "paths": mps[:200]})
            except Exception:
                pass
            # 2) du 流式：独立 channel 逐行读；timeout T 远端硬杀；GNU 失败换 busybox -d 2
            q2 = shlex.quote(p)
            cmd = ("{ timeout " + str(T) + " $(command -v stdbuf >/dev/null 2>&1 && echo stdbuf -oL) du -k -x --max-depth=2 -- " + q2 +
                   " 2>/dev/null; _rc=$?; [ $_rc -ne 0 ] && [ $_rc -ne 124 ] &&"
                   " { timeout " + str(T) + " du -k -x -d 2 " + q2 + " 2>/dev/null; _rc=$?; }; exit $_rc; }")
            chan = client.get_transport().open_session()
            chan.settimeout(1.0)
            chan.exec_command(cmd)
            buf = b""; got = 0; hard = False
            t0 = time.time()
            while not stop.is_set():
                if time.time() - t0 > T + 15:   # 对端兜底：远端 timeout 失效也不吊死连接
                    hard = True; break
                try:
                    chunk = chan.recv(65536)
                except socket.timeout:
                    continue
                except Exception:
                    break
                if not chunk: break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    parts = raw.decode("utf-8", "replace").strip().split(None, 1)
                    if len(parts) != 2 or not parts[0].isdigit(): continue
                    d = parts[1].rstrip("/") or "/"; kb = int(parts[0])
                    if d == p:
                        q.put({"ev": "root", "kb": kb})
                    elif parent_of(d) == p:
                        q.put({"ev": "dir", "name": d.rsplit("/", 1)[1], "path": d, "kb": kb})
                    else:
                        q.put({"ev": "sub", "name": d.rsplit("/", 1)[1], "path": d, "kb": kb})
                    got += 1
            rc = None
            try:
                if chan.recv_exit_status is not None and chan.exit_status_ready():
                    rc = chan.recv_exit_status()
            except Exception:
                pass
            partial = hard or rc == 124 or (got == 0 and rc not in (0,)) or fpartial
            q.put({"ev": "done", "rc": rc, "partial": bool(partial), "got": got})
        finally:
            try:
                if chan: chan.close()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
            q.put(None)

    await send({"ev": "start", "path": p, "timeout_s": T})
    th = threading.Thread(target=scan, daemon=True)
    th.start()
    try:
        while True:
            item = await asyncio.to_thread(q.get)
            if item is None: break
            await send(item)
            if item.get("ev") == "err": break
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        stop.set()
        try:
            await ws.close()
        except Exception:
            pass


# ---------------- 文件标记（Finder 式颜色标签 + 收藏，入库共享）----------------
MARK_COLORS = {"", "red", "orange", "yellow", "green", "blue", "purple", "gray"}


class MarkReq(BaseModel):
    path: str
    color: str = ""
    starred: int = 0
    note: str = ""
    dir: int = -1


@router.get("/{host_id}/marks")
def marks_list(host_id: int, user: str = Depends(get_current_user)):
    get_host_row(host_id)   # 主机必须存在
    rows = db.get_conn().execute(
        "SELECT path, color, starred, note, dir FROM file_marks WHERE host_id=?", (host_id,)).fetchall()
    return ok({"marks": {r["path"]: {"color": r["color"], "starred": r["starred"], "note": r["note"], "dir": r["dir"]} for r in rows}})


@router.put("/{host_id}/marks")
def marks_put(host_id: int, req: MarkReq, user: str = Depends(get_current_user)):
    get_host_row(host_id)
    p = _norm_path(req.path)
    if req.color not in MARK_COLORS:
        raise ApiError(VALIDATION_FAILED, f"非法标签色：{req.color}")
    color, starred, note = req.color, 1 if req.starred else 0, (req.note or "")[:200]
    d = req.dir if req.dir in (0, 1) else -1
    if not color and not starred and not note:
        db.get_conn().execute("DELETE FROM file_marks WHERE host_id=? AND path=?", (host_id, p))
    else:
        db.get_conn().execute(
            "INSERT INTO file_marks (host_id, path, color, starred, note, dir, updated_at) VALUES (?,?,?,?,?,?,datetime('now'))"
            " ON CONFLICT(host_id, path) DO UPDATE SET color=?, starred=?, note=?,"
            " dir=CASE WHEN excluded.dir>=0 THEN excluded.dir ELSE file_marks.dir END, updated_at=datetime('now')",
            (host_id, p, color, starred, note, d, color, starred, note))
    db.get_conn().commit()
    return ok({"path": p, "color": color, "starred": starred, "note": note})


@router.delete("/{host_id}/marks")
def marks_delete(host_id: int, path: str, user: str = Depends(get_current_user)):
    get_host_row(host_id)
    db.get_conn().execute("DELETE FROM file_marks WHERE host_id=? AND path=?", (host_id, _norm_path(path)))
    db.get_conn().commit()
    return ok()


@router.get("/{host_id}/files/flatten")
def files_flatten(host_id: int, path: str, limit: int = 400,
                  user: str = Depends(get_current_user)):
    """穿透文件夹：目录下全部文件（含子目录）按 mtime 降序拉平。
    远端 find+sort 截断，只回 top N——几万条目录不过网。独立连接防占命令池。"""
    p = _norm_path(path)
    lim = max(1, min(int(limit or 400), 2000))
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))
    try:
        cmd = (f"find {shlex.quote(p)} -type f -printf '%T@\\t%s\\t%m\\t%P\\n' 2>/dev/null"
               f" | sort -rn | head -n {lim}")
        _code, out, _err = exec_cmd(client, cmd, timeout=25)
        items = []
        for line in (out or "").splitlines():
            parts = line.split("\t", 3)
            if len(parts) != 4:
                continue
            try:
                mt = float(parts[0])
                md = int(parts[2], 8)
            except ValueError:
                continue
            items.append({"rel": parts[3],
                          "size": int(parts[1]) if parts[1].isdigit() else 0,
                          "mtime": mt, "mode": md})
        if not items:
            # find 把错误吞进 /dev/null：空结果必须回查是目录不存在还是真没文件
            info = _remote_stat(client, p)
            if info is None:
                raise ApiError(FILE_NOT_FOUND, f"目录不存在或不可读：{p}")
            if not info["is_dir"]:
                raise ApiError(VALIDATION_FAILED, f"不是目录：{p}")
        return ok({"path": p, "items": items, "limit": lim})
    finally:
        try:
            client.close()
        except Exception:
            pass


# ---------------- 名称搜索（目录递归 / 从根） ----------------
# 性能铁律（实测 ai：全盘 find 8s ~197k 条，/mnt/k SMB 8s ~24k——网络挂载慢一个量级）：
# 远端 `timeout T find` 硬超时（不留僵尸 find）+ head 封顶结果 + prune 伪FS/噪音目录 + 输出字节帽。
# 哨兵行 __RC__N 经 sort -rn 沉底：见到 124=超时截断；被 head 切掉=至少 lim 条也按截断提示（宁可误报不漏报）。

_SEARCH_PRUNE = (r"""\( -path '/proc*' -o -path '/sys*' -o -path '/dev*' -o -path '/run*' """
                 r"""-o -name .git -o -name node_modules -o -name '$RECYCLE.BIN' """
                 r"""-o -name 'System Volume Information' -o -name '.Trash*' -o -name __pycache__ \)""")

@router.get("/{host_id}/files/search")
def search_names(host_id: int, q: str, root: str = "/", limit: int = 300, timeout_s: int = 8,
                 user: str = Depends(get_current_user)):
    import re
    q = (q or "").strip()
    if not q or len(q) > 80:
        raise ApiError(VALIDATION_FAILED, "搜索词需为 1–80 字符")
    p = _norm_path(root)
    lim = max(1, min(int(limit or 300), 1000))
    T = max(1, min(int(timeout_s or 8), 30))
    esc = re.sub(r"([*?\[\]])", r"\\\1", q)   # glob 元字符按字面匹配
    pat = shlex.quote(f"*{esc}*")
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))
    try:
        def find_cmd(top):
            return ("{ timeout " + str(T) + " find " + shlex.quote(top) + " -type f " + _SEARCH_PRUNE +
                    " -prune -o -iname " + pat + " -printf '%T@\\t%s\\t%m\\t%P\\n' 2>/dev/null; "
                    "echo -n $'\\n__RC__'$?; } | sort -rn | head -n " + str(lim + 2))

        def parse_out(text, top=None):
            items, rc = [], None
            for line in (text or "").splitlines():
                if line.startswith("__RC__"):
                    rc = line[6:]; continue
                parts = line.split("\t", 3)
                if len(parts) != 4:
                    continue
                try:
                    mt = float(parts[0]); md = int(parts[2], 8)
                except ValueError:
                    continue
                it = {"rel": parts[3],
                      "size": int(parts[1]) if parts[1].isdigit() else 0,
                      "mtime": mt, "mode": md}
                if top and top != p:
                    it["top"] = top   # rel 的基准是多通道之一的 top，不是搜索 root；不带 top 前端拼绝对路径会丢段
                items.append(it)
            return items, rc

        # root=/ 时必须顶层并发：find 单进程按目录序扫，SMB(/mnt/k) 若排在队尾 8s 轮不到＝0 结果假阴性。
        # 每个顶层一条 find 各带硬超时，同一 SSH 连接多 channel 并发，合并按 mtime 取 top。
        tops = [p]
        dropped = False
        if p == "/":
            _c, out0, _e = exec_cmd(client, "find / -maxdepth 1 -mindepth 1 -type d "
                                    "! -name proc ! -name sys ! -name dev ! -name run 2>/dev/null | head -n 64", timeout=10)
            tops = [x for x in (out0 or "").splitlines() if x.startswith("/")]
            # 网络挂载（CIFS/NFS）展开一层：单通道会被卷内某个子树吃光配额，各卷/大盘子目录独立通道才公平
            try:
                _c2, mtxt, _e2 = exec_cmd(client, "awk '$3 ~ /cifs|nfs|smbfs|fuse/ {print $2}' /proc/mounts 2>/dev/null", timeout=5)
                nets = [x for x in (mtxt or "").splitlines() if x.startswith("/")]
                expanded = []
                for t in tops:
                    if any(n == t or n.startswith(t + "/") for n in nets):
                        _c3, kids, _e3 = exec_cmd(client, f"find {shlex.quote(t)} -maxdepth 1 -mindepth 1 -type d 2>/dev/null | head -n 40", timeout=10)
                        kid_list = [x for x in (kids or "").splitlines() if x.startswith("/")]
                        expanded.extend(kid_list[:16] if kid_list else [t])
                    else:
                        expanded.append(t)
                tops = expanded
            except Exception:
                pass
            if len(tops) > 24:
                tops, dropped = tops[:24], True
            tops = tops or ["/"]
        results = []   # (items, rc)
        if len(tops) == 1:
            _code, out, _err = exec_cmd(client, find_cmd(tops[0]), timeout=T + 15)
            results = [parse_out(out, tops[0])]
        else:
            from concurrent.futures import ThreadPoolExecutor

            def run_top(top):
                try:
                    # sshd MaxSessions 默认 ~10：channel 必须限流开（2026-11-20 实测 16 并发直接 Unable to open channel）
                    ch = client.get_transport().open_session()
                except Exception:
                    return [], "retry"
                ch.settimeout(T + 4)
                try:
                    ch.exec_command(find_cmd(top))
                    buf = b""
                    while len(buf) < 131072:
                        d = ch.recv(65536)
                        if not d:
                            break
                        buf += d
                    ch.recv_exit_status()
                    return parse_out(buf.decode("utf-8", "replace"), top)
                except Exception:
                    return [], "err"
                finally:
                    try:
                        ch.close()
                    except Exception:
                        pass
            with ThreadPoolExecutor(max_workers=min(8, len(tops))) as ex:
                results = list(ex.map(run_top, tops))
            retry = [t for t, (_i, rc) in zip(tops, results) if rc == "retry"]
            for t in retry:   # 前波 channel 已释放，串行补跑一次
                results[tops.index(t)] = run_top(t)
        items = []
        partial = False
        for its, rc in results:
            items.extend(its)
            if rc != "0":
                partial = True   # 任一子树没扫完就按部分提示（宁可误报不漏报）
        if dropped:
            partial = True   # 超出通道预算被丢的顶层也算未扫完
        items.sort(key=lambda it: it["mtime"], reverse=True)
        items = items[:lim]
        if not items and all(rc not in (None, "0", "124", "err") for _its, rc in results) and len(tops) == 1:
            raise ApiError(FILE_NOT_FOUND, f"目录不存在或不可读：{p}")
        return ok({"path": p, "items": items, "limit": lim, "partial": partial, "timeout_s": T})
    finally:
        try:
            client.close()
        except Exception:
            pass


@router.get("/{host_id}/files/archive")
def download_archive(host_id: int, path: str, token: Optional[str] = None,
                     user: str = Depends(get_current_user)):
    """目录打包下载（远端 tar -czf - 流式，不落盘中转）。独立连接 + 浏览器原生流式下载。"""
    p = _norm_path(path)
    if p == "/":
        raise ApiError(VALIDATION_FAILED, "不允许打包根目录")
    name = os.path.basename(p)
    parent = os.path.dirname(p) or "/"
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))
    try:
        if exec_cmd(client, "command -v tar", timeout=5)[0] != 0:
            raise ApiError(VALIDATION_FAILED, "主机上没有 tar，无法打包")
        info = _remote_stat(client, p)
        if info is None:
            raise ApiError(FILE_NOT_FOUND, f"不存在：{p}")
        if not info["is_dir"]:
            raise ApiError(VALIDATION_FAILED, "只有目录可以打包下载，文件请直接点下载")
    except Exception:
        client.close()
        raise

    def gen():
        # tar 的 stderr 只记日志：HTTP 头已发出，无法回头报错，故前置校验存在性 + tar 可用性
        transport = client.get_transport()
        channel = transport.open_session()
        try:
            channel.exec_command(f"tar -czf - -C {shlex.quote(parent)} -- {shlex.quote(name)}")
            while True:
                chunk = channel.recv(DL_CHUNK)
                if not chunk:
                    break
                yield chunk
            code = channel.recv_exit_status()
            if code != 0:
                log.warning("打包下载未完成（tar exit=%s）：%s", code, p)
        finally:
            for closer in (lambda: channel.close(), lambda: client.close()):
                try:
                    closer()
                except Exception:
                    pass

    return StreamingResponse(
        gen(),
        media_type="application/gzip",
        headers={"Content-Disposition": _disposition(f"{name}.tar.gz")},
    )


class RenameReq(BaseModel):
    src: str
    dst: str


@router.post("/{host_id}/files/rename")
def rename_file(host_id: int, req: RenameReq, user: str = Depends(get_current_user)):
    """重命名或移动（同机 rename）。目标已存在一律拒绝，避免手滑覆盖。"""
    src = _norm_path(req.src)
    dst = _norm_path(req.dst)
    if src == "/":
        raise ApiError(VALIDATION_FAILED, "不允许重命名根目录")
    if dst == "/" or dst == src:
        raise ApiError(VALIDATION_FAILED, "目标路径无效")
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        if sftp_exists(client, dst):
            raise ApiError(VALIDATION_FAILED, f"目标已存在，不会被覆盖：{dst}")
        sftp = client.open_sftp()
        try:
            try:
                sftp.rename(src, dst)
            except IOError as e:
                raise ApiError(VALIDATION_FAILED, f"重命名/移动失败：{e}")
        finally:
            sftp.close()
        _cascade_marks_move(host_id, src, dst)
        modelscan.on_fs_change(host_id, "", is_dir=True)   # 改名/移动影响面保守重扫（队列合并）
        return ok({"src": src, "dst": dst})
    finally:
        pool.checkin(client)


class ChmodReq(BaseModel):
    path: str
    mode: str


@router.post("/{host_id}/files/chmod")
def chmod_file(host_id: int, req: ChmodReq, user: str = Depends(get_current_user)):
    p = _norm_path(req.path)
    mode = str(req.mode or "").strip()
    if not re.fullmatch(r"[0-7]{3,4}", mode):
        raise ApiError(VALIDATION_FAILED, "权限需为 3–4 位八进制，例如 755 或 0644")
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        sftp = client.open_sftp()
        try:
            sftp.chmod(p, int(mode, 8))
        except IOError as e:
            raise ApiError(VALIDATION_FAILED, f"改权限失败：{e}")
        finally:
            sftp.close()
        return ok({"path": p, "mode": mode})
    finally:
        pool.checkin(client)


# ---------------- 媒体缩略图（列视图小图） ----------------
# 磁盘缓存：key=host+path哈希+mtime+size，文件变→key 变→自然失效；浏览器 Cache-Control 7 天配合 URL 的 v=mtime。
# 图片=PIL 缩 128；视频=优先远端 ffmpeg 抽首帧（ai 实测 0.4s），远端无 ffmpeg 退本机 ffmpeg+SFTP 头 16MB（moov 在尾的文件会失败→前端降级占位）。
# 走 create_client 不占命令池：生成可能秒级，占池会卡监控轮询（download 同理）。

_THUMB_IMG = {"jpg", "jpeg", "png", "gif", "bmp", "webp", "tiff", "ico"}
_THUMB_VID = {"mp4", "webm", "mov", "mkv"}
_THUMB_IMG_MAX = 32 * 1024 * 1024
_THUMB_HEAD_MAX = 16 * 1024 * 1024
_THUMB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), ".cache", "thumbs")
_THUMB_KEEP = 6000   # 缓存文件数上限，超了按 mtime 清最旧

def _thumb_prune():
    try:
        names = os.listdir(_THUMB_DIR)
        if len(names) <= _THUMB_KEEP:
            return
        named = [(os.path.getmtime(os.path.join(_THUMB_DIR, n)), n) for n in names]
        named.sort()
        for _, n in named[:len(names) - _THUMB_KEEP]:
            try:
                os.remove(os.path.join(_THUMB_DIR, n))
            except OSError:
                pass
    except OSError:
        pass

def _remote_ffmpeg_frame(client, path):
    q = shlex.quote(path)
    cmd = (f"ffmpeg -nostdin -loglevel error -i {q} -frames:v 1 "
           f"-vf scale=160:-2 -f image2pipe -c:v mjpeg -q:v 6 pipe:1")
    transport = client.get_transport()
    channel = transport.open_session()
    channel.settimeout(20)
    try:
        channel.exec_command(cmd)
        buf = b""
        while len(buf) < 2 * 1024 * 1024:
            chunk = channel.recv(65536)
            if not chunk:
                break
            buf += chunk
        code = channel.recv_exit_status()
        return buf if code == 0 and len(buf) > 200 else None
    except Exception:
        return None
    finally:
        try:
            channel.close()
        except Exception:
            pass

_THUMB_CONN = {}            # host_id -> [client, last_used]：缩略图专用长连接（浏览器每屏并发十几个小图，
_THUMB_CONN_LOCK = threading.Lock()   # 每图一次 SSH 握手 = 每图白付 ~0.9s，且给 NAS sshd 制造连接风暴）
_THUMB_CONN_IDLE = 120.0
_THUMB_IMG_FFMPEG_OK = {}   # host_id -> 远端 ffmpeg 能否出图片缩略（探测一次；None=未测，False=不可用走本机 PIL）

def _thumb_client(row: dict):
    now = time.time()
    with _THUMB_CONN_LOCK:
        for hid in [k for k, (_, lu) in _THUMB_CONN.items() if now - lu > _THUMB_CONN_IDLE]:
            c = _THUMB_CONN.pop(hid)[0]
            try:
                c.close()
            except Exception:
                pass
        ent = _THUMB_CONN.get(row["id"])
        if ent:
            c = ent[0]
            try:
                t = c.get_transport()
                if t and t.is_active():
                    ent[1] = now
                    return c
            except Exception:
                pass
            try:
                c.close()
            except Exception:
                pass
            del _THUMB_CONN[row["id"]]
    c = pool.create_client(row)   # 建连放锁外：并发首屏不互相排队
    with _THUMB_CONN_LOCK:
        prev = _THUMB_CONN.get(row["id"])
        if prev:                    # 竞态：别人已建好，用他的，关掉我的
            try:
                c.close()
            except Exception:
                pass
            prev[1] = now
            return prev[0]
        _THUMB_CONN[row["id"]] = [c, now]
    return c

def _remote_ffmpeg_image(client, path):
    """远端缩略图片：NAS 本地解码缩放，只回传 ~KB 级 jpeg；12MB PNG 不再整文件过 SSH。"""
    q = shlex.quote(path)
    cmd = ("ffmpeg -nostdin -loglevel error -i " + q +
           " -vf scale=128:128:force_original_aspect_ratio=decrease,format=rgb24 "
           "-frames:v 1 -f image2pipe -c:v mjpeg -q:v 6 pipe:1")
    transport = client.get_transport()
    channel = transport.open_session()
    channel.settimeout(20)
    try:
        channel.exec_command(cmd)
        buf = b""
        while len(buf) < 2 * 1024 * 1024:
            chunk = channel.recv(65536)
            if not chunk:
                break
            buf += chunk
        code = channel.recv_exit_status()
        return buf if code == 0 and len(buf) > 200 else None
    except Exception:
        return None
    finally:
        try:
            channel.close()
        except Exception:
            pass

def _local_ffmpeg_frame(head):
    # 兜底：本机 ffmpeg 从管道吃 mp4 头段（faststart 友好；moov 在尾则失败，诚实降级）
    import subprocess as sp
    try:
        r = sp.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", "pipe:0",
                    "-frames:v", "1", "-vf", "scale=160:-2",
                    "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "6", "pipe:1"],
                   input=head, capture_output=True, timeout=20)
        return r.stdout if r.returncode == 0 and len(r.stdout) > 200 else None
    except Exception:
        return None

@router.get("/{host_id}/files/thumb")
def get_thumb(host_id: int, path: str, v: int = 0, token: Optional[str] = None,
              user: str = Depends(get_current_user)):
    """缩略图（128px JPEG，磁盘缓存 7 天）。性能路径：
    1) v=mtime（来自目录列表）→ 直接拼缓存键，命中则**零 SSH** 返回（重访目录秒开）；
    2) miss 借长连接 stat 校验真实 mtime（防伪造 v 生成垃圾键）→ 图片先远端 ffmpeg 缩放
       （NAS 本地解码，只回传 KB 级；12MB PNG 不再整文件过 SSH），失败退本机 PIL；视频沿用远端抽帧。"""
    import hashlib
    p = _norm_path(path)
    ext = p.rsplit(".", 1)[-1].lower() if "." in p else ""
    kind = "img" if ext in _THUMB_IMG else ("vid" if ext in _THUMB_VID else None)
    if not kind:
        raise ApiError(VALIDATION_FAILED, "该类型无缩略图")
    if kind == "img" and v > 0:
        key = f"{host_id}_{hashlib.md5(p.encode()).hexdigest()}_{v}.jpg"
        cpath = os.path.join(_THUMB_DIR, key)
        if os.path.isfile(cpath):
            try:
                with open(cpath, "rb") as f:
                    blob = f.read()
                return Response(content=blob, media_type="image/jpeg",
                                headers={"Cache-Control": "public, max-age=604800", "X-Thumb": "hit"})
            except OSError:
                pass
    row = get_host_row(host_id)
    client = _thumb_client(host_to_conn_dict(row))   # 长连接复用；不 close（idle 120s 由 _thumb_client 回收）
    try:
        sftp = client.open_sftp()
        try:
            try:
                st = sftp.stat(p)
            except IOError:
                raise ApiError(FILE_NOT_FOUND, f"文件不存在：{p}")
            if statmod.S_ISDIR(st.st_mode):
                raise ApiError(VALIDATION_FAILED, "目录无缩略图")
            fsize, mtime = st.st_size or 0, int(st.st_mtime or 0)
            if kind == "img" and fsize > _THUMB_IMG_MAX:
                raise ApiError(VALIDATION_FAILED, f"图片超过 {_THUMB_IMG_MAX // 1048576}MB，不出缩略图")
            # 缓存键 = mtime（前端 v 同源）；size 不进键：mtime 变必然键变
            key_hint = f"{host_id}_{hashlib.md5(p.encode()).hexdigest()}_{mtime}.jpg"
            cpath = os.path.join(_THUMB_DIR, key_hint)
            if os.path.isfile(cpath):   # stat 校验后二次查缓存（并发 miss 竞态 + hint 缺失场景）
                with open(cpath, "rb") as f:
                    blob = f.read()
                return Response(content=blob, media_type="image/jpeg",
                                headers={"Cache-Control": "public, max-age=604800", "X-Thumb": "hit"})
            blob = None
            if kind == "img":
                if _THUMB_IMG_FFMPEG_OK.get(row["id"], True):
                    blob = _remote_ffmpeg_image(client, p)
                    if blob is None:
                        _THUMB_IMG_FFMPEG_OK[row["id"]] = False   # 该主机远端不可用，后续直接本机路径
                if blob is None:
                    from PIL import Image
                    with sftp.open(p, "rb") as f:
                        data = f.read()
                    try:
                        im = Image.open(io.BytesIO(data))
                        im.load()
                    except Exception:
                        raise ApiError(VALIDATION_FAILED, "PIL 无法解码，无缩略图")
                    im.thumbnail((128, 128))
                    if "A" in im.getbands() or im.mode in ("P", "LA"):
                        base = Image.new("RGB", im.size, (20, 23, 31))   # 与暗色 UI 同底
                        rgba = im.convert("RGBA")
                        base.paste(rgba, mask=rgba.split()[-1])
                        im = base
                    else:
                        im = im.convert("RGB")
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=80)
                    blob = buf.getvalue()
                _THUMB_IMG_FFMPEG_OK.setdefault(row["id"], True)
            else:
                blob = _remote_ffmpeg_frame(client, p)
                if blob is None and fsize and fsize <= 400 * 1024 * 1024:
                    with sftp.open(p, "rb") as f:
                        head = f.read(_THUMB_HEAD_MAX)
                    blob = _local_ffmpeg_frame(head)
                if blob is None:
                    raise ApiError(VALIDATION_FAILED, "抽帧失败（远端与本机 ffmpeg 都拿不到首帧）")
        finally:
            sftp.close()
        try:
            tmp = cpath + ".tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, cpath)
            _thumb_prune()
        except OSError:
            pass   # 缓存写失败不影响返回
        return Response(content=blob, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800", "X-Thumb": "miss"})
    except ApiError:
        raise
    except Exception as e:
        # 长连接中途坏掉（NAS 重启/网络抖动）：关掉，下次自动重建
        with _THUMB_CONN_LOCK:
            ent = _THUMB_CONN.pop(row["id"], None)
        if ent:
            try:
                ent[0].close()
            except Exception:
                pass
        raise ApiError(SSH_UNREACHABLE, f"缩略图连接异常：{e}")
# ---------------- 图片编辑（保存为新文件，原图不动） ----------------
# 字节经 SFTP 取回，本机 PIL 处理后写回：不依赖目标主机装工具。
# 能力=Finder 预览基本操作：旋转/镜像/缩放/对比度/亮度/饱和度/gamma(曲线近似)/格式转换(=按保存扩展名)/质量(=压缩)。

class EditImageReq(BaseModel):
    path: str
    out: str
    overwrite: bool = False
    rotate: int = 0
    flop: bool = False
    flip: bool = False
    scale: float = 1.0
    contrast: float = 1.0
    brightness: float = 1.0
    saturation: float = 1.0
    gamma: float = 1.0
    quality: int = 90
    straighten: float = 0.0        # 任意角纠偏（度，正=顺时针）
    out_w: int = 0                 # 精确输出宽（0=不改；>0 时优先于 scale）
    out_h: int = 0
    lut: Optional[list] = None     # 曲线：[r,g,b] 三通道各 256 个 0-255 查找表

_FMT_BY_EXT = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP", "bmp": "BMP"}
_EDIT_MAX_BYTES = 64 * 1024 * 1024

@router.post("/{host_id}/files/edit_image")
def edit_image(host_id: int, req: EditImageReq, user: str = Depends(get_current_user)):
    import io
    from PIL import Image, ImageEnhance, ImageOps
    src, dst = _norm_path(req.path), _norm_path(req.out)
    if req.rotate not in (0, 90, 180, 270):
        raise ApiError(VALIDATION_FAILED, "rotate 只能 0/90/180/270")
    src_ext = src.rsplit(".", 1)[-1].lower() if "." in src else ""
    dst_ext = dst.rsplit(".", 1)[-1].lower() if "." in dst else ""
    if dst_ext not in _FMT_BY_EXT:
        raise ApiError(VALIDATION_FAILED, "保存格式只支持 jpg/jpeg/png/webp/bmp（由目标文件名扩展名决定）")
    scale = min(4.0, max(0.05, float(req.scale or 1.0)))
    straighten = max(-45.0, min(45.0, float(req.straighten or 0.0)))
    out_w, out_h = int(req.out_w or 0), int(req.out_h or 0)
    for v in (out_w, out_h):
        if v > 12000:
            raise ApiError(VALIDATION_FAILED, "输出边长最大 12000px")
    lut = None
    if req.lut is not None:
        if (not isinstance(req.lut, list) or len(req.lut) != 3
                or not all(isinstance(ch, list) and len(ch) == 256
                           and all(isinstance(x, int) and 0 <= x <= 255 for x in ch) for ch in req.lut)):
            raise ApiError(VALIDATION_FAILED, "lut 需为 [r,g,b] 三通道、每通道 256 个 0-255 整数")
        lut = req.lut
    quality = min(95, max(1, int(req.quality or 90)))
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        sftp = client.open_sftp()
        try:
            try:
                st = sftp.stat(src)
            except IOError:
                raise ApiError(FILE_NOT_FOUND, f"文件不存在：{src}")
            if statmod.S_ISDIR(st.st_mode):
                raise ApiError(VALIDATION_FAILED, "这是目录")
            if (st.st_size or 0) > _EDIT_MAX_BYTES:
                raise ApiError(VALIDATION_FAILED, f"原图超过 {_EDIT_MAX_BYTES // 1048576}MB，不支持在线编辑")
            try:
                sftp.stat(dst); dst_exists = True
            except IOError:
                dst_exists = False
            if dst_exists and not req.overwrite:
                raise ApiError(VALIDATION_FAILED, f"目标已存在（要覆盖请明确勾选）：{dst}")
            with sftp.open(src, "rb") as f:
                data = f.read()
            try:
                im = Image.open(io.BytesIO(data))
                im.load()
            except Exception:
                raise ApiError(VALIDATION_FAILED, "PIL 无法解码该图（格式不支持或文件损坏）")
            if getattr(im, "n_frames", 1) > 1:
                raise ApiError(VALIDATION_FAILED, "动图不支持编辑（只会保留第一帧，属于骗人）")
            if (straighten or lut) and im.mode == "P":
                im = im.convert("RGBA")
            if req.rotate:
                im = im.rotate(-req.rotate, expand=True)   # PIL 正角=逆时针；取负成顺时针
            if req.flop:
                im = ImageOps.mirror(im)
            if req.flip:
                im = ImageOps.flip(im)
            if straighten:
                fill = (255, 255, 255) if im.mode == "RGB" else (0, 0, 0, 0)
                im = im.rotate(-straighten, expand=True, resample=Image.BICUBIC, fillcolor=fill)
            if out_w or out_h:
                ow = out_w or max(1, int(round(im.width * out_h / im.height)))
                oh = out_h or max(1, int(round(im.height * out_w / im.width)))
                if ow * oh > 60_000_000:
                    raise ApiError(VALIDATION_FAILED, "输出像素超过 6000 万")
                im = im.resize((ow, oh), Image.LANCZOS)
            elif abs(scale - 1.0) > 1e-6:
                im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
            for cls, v in ((ImageEnhance.Contrast, req.contrast), (ImageEnhance.Brightness, req.brightness),
                           (ImageEnhance.Color, req.saturation)):
                v = min(3.0, max(0.0, float(v)))
                if abs(v - 1.0) > 1e-3:
                    im = cls(im).enhance(v)
            g = min(5.0, max(0.2, float(req.gamma or 1.0)))
            if abs(g - 1.0) > 1e-3:
                gl = [min(255, int(round(255 * pow(i / 255.0, 1.0 / g)))) for i in range(256)]
                im = im.point(gl * len(im.getbands()))
            if lut:
                bands = im.getbands()
                alpha = im.split()[-1] if "A" in bands else None
                rgb = im.convert("RGB")
                chs = [c.point(lut[k]) for k, c in enumerate(rgb.split())]
                im = Image.merge("RGB", chs)
                if alpha is not None:
                    im = im.convert("RGBA")
                    im.putalpha(alpha)
            out_fmt = _FMT_BY_EXT[dst_ext]
            has_alpha = "A" in im.getbands() or im.mode in ("P", "LA")
            if out_fmt == "JPEG" and has_alpha:
                base = Image.new("RGB", im.size, (255, 255, 255))
                base.paste(im.convert("RGBA"), mask=im.convert("RGBA").split()[-1])
                im = base
            buf = io.BytesIO()
            kw = {}
            if out_fmt in ("JPEG", "WEBP"):
                kw = {"quality": quality}
            im.save(buf, format=out_fmt, **kw)
            blob = buf.getvalue()
            if len(blob) > _EDIT_MAX_BYTES:
                raise ApiError(VALIDATION_FAILED, "结果超过 64MB，试调低质量/缩放")
            with sftp.file(dst, "wb") as f:
                f.write(blob)
        finally:
            sftp.close()
        return ok({"path": dst, "size": len(blob)})
    finally:
        pool.checkin(client)


# ---------------- 孤儿会话清理 ----------------
# 终端跑在 tmux 里以支持刷新恢复；若用户清 localStorage/换浏览器，远端 llama-* 会话会越积越多。
# 前端传入当前所有标签正在用的会话名（keep），这里杀掉不在 keep 里的 llama-* 会话（安全：只动 llama- 前缀）。

class CleanupReq(BaseModel):
    keep: list = []


@router.post("/{host_id}/terminal/cleanup")
def cleanup_sessions(host_id: int, req: CleanupReq, user: str = Depends(get_current_user)):
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        out = _tmux_exec(client, "tmux ls -F '#{session_name}' 2>/dev/null") or ""
        keep = set(str(x) for x in (req.keep or []))
        killed = []
        for name in out.splitlines():
            name = name.strip()
            if name.startswith("llama-") and name not in keep:
                _tmux_exec(client, f"tmux kill-session -t {shlex.quote(name)}")
                killed.append(name)
        return ok({"killed": killed})
    finally:
        pool.checkin(client)
