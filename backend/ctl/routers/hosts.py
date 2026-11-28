import json
import re
import stat
import time
from datetime import datetime, timezone
from fnmatch import fnmatch

import httpx

from fastapi import APIRouter, Depends, Request

from .. import database as db
from .. import perm
from ..errors import ApiError, VALIDATION_FAILED, ok, validate_unit_name
from ..hostsync import MONITOR_FIELDS, apply_monitor, apply_monitor_async, gen_mid
from .auth import get_current_user
from ...notify import CHANNELS as NOTIFY_CHANNELS
from ..schemas import DetectReq, HostConnectReq, HostUpdateReq
from ..security import decrypt_secret, encrypt_secret
from ..core.systemctl import forget as cmd_prefix_forget
from ..ssh_pool import pool, run, exec_cmd
from ..core.systemctl import cmd_prefix
from ...engine.httpbase import base_url as _base_url
from ...engine.detect import detect_endpoint, display_of
from ...engine.spec import (AUTO_TYPE, SPECS, Probe, default_port,
                            get_spec, is_auto, placeholder_spec_for, type_choices)

router = APIRouter(prefix="/api/hosts", tags=["hosts"])

# ---------------------------------------------------------------------------
# 主机配置字段校验
# 这些字段会被拼进在被监控主机上执行的 shell 命令（BATCH_CMD / 日志跟随），
# 必须白名单限制，防止命令注入（服务名另有 validate_unit_name 校验）
# ---------------------------------------------------------------------------
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")      # 进程名
UNIT_REF_RE = re.compile(r"^[A-Za-z0-9._@-]+$")      # unit 名（可不含 .service 后缀）
SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")    # 日志文件绝对路径
SAFE_MOUNT_RE = re.compile(r"^/[A-Za-z0-9._-]*$")    # 挂载点
SAFE_CMDLINE_RE = re.compile(r"^[\w .:/+-]*$")   # 进程匹配串


def validate_engine_fields(engine_type, process_cmdline) -> None:
    """校验引擎字段。process_cmdline 会拼进远端 shell 命令，必须白名单限制。
    引擎白名单单一真相：backend/engine/spec.py 的 SPECS。"""
    if engine_type not in SPECS and not is_auto(engine_type):
        raise ApiError(VALIDATION_FAILED, "engine_type 必须是 %s 之一" % "/".join(type_choices()))
    cmd = (process_cmdline or "").strip()
    if len(cmd) > 128 or not SAFE_CMDLINE_RE.match(cmd):
        raise ApiError(VALIDATION_FAILED, "进程匹配串仅允许字母数字及 . _ : / + - 空格，长度 ≤ 128")


def validate_monitor_fields(systemd_unit, process_name, log_source, log_unit,
                            log_path, disk_mounts) -> None:
    """校验监控相关字段的最终取值（写入 DB 前调用）。

    进程名 / unit 名留空是合法值，含义是「不写死，按引擎端口在 OS 侧反查」；
    只有填了非空值才校验字符合法性（防命令注入）。
    """
    if systemd_unit:
        validate_unit_name(systemd_unit)
    pname = (process_name or "").strip()
    if pname and not SAFE_NAME_RE.match(pname):
        raise ApiError(VALIDATION_FAILED, "进程名仅允许字母数字 . _ -")
    if log_source not in ("journal", "file"):
        raise ApiError(VALIDATION_FAILED, "log_source 必须是 journal 或 file")
    if log_unit and not UNIT_REF_RE.match(log_unit):
        raise ApiError(VALIDATION_FAILED, "日志 unit 名仅允许字母数字 . _ - @")
    if log_path and not SAFE_PATH_RE.match(log_path):
        raise ApiError(VALIDATION_FAILED, "日志路径必须是绝对路径，仅允许字母数字 . _ / -")
    if log_source == "file" and not log_path:
        raise ApiError(VALIDATION_FAILED, "log_source=file 时必须配置 log_path")
    for m in disk_mounts or []:
        if not SAFE_MOUNT_RE.match(str(m)):
            raise ApiError(VALIDATION_FAILED, "非法挂载点：%s" % m)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def spec_monitor_defaults(engine_type: str) -> tuple:
    """监控侧身份字段（进程名 / systemd unit / 日志 unit）的默认值：一律留空。

    留空的语义是「不写死，由采集器按引擎端口在 OS 侧反查」：
      pid  ← ss -ltnp "sport = :<引擎端口>"（谁监听端口，谁就是引擎进程）
      unit ← /proc/<pid>/cgroup（该进程真正归属的 systemd 单元）
      comm ← /proc/<pid>/comm
    见 pollers/ssh_host.py 的 ==PIDMETA== 段与 HostMonitor._apply_process_identity()。

    历史版本按 engine/spec.py 的规格给这三个字段兜底（llama_cpp → llama-server 三件套），
    于是非 llama.cpp 主机一进来就按别人的进程名和日志单元去查——「引擎显示 Strata、
    日志却一片空白」就是这么来的。规格里的名字终究是猜的，端口和 cgroup 才是事实，
    所以这里不再猜；用户在表单里显式填的值仍然优先（反查失败时才作兜底）。
    """
    return "", "", ""


def resolve_engine_port(engine_type: str, engine_port: int) -> int:
    """把「端口 0」解析成采集器实际会用的那个端口。

    表单里 0 = 用该引擎的默认端口，这是合法输入（tvai 存的就是 0）。
    【检测】按钮必须按同一规则解析，否则会出现「面板说在线、检测说端口非法」。
    规则只有一条，且与 hostsync / config.engine_http_base 共用 spec.default_port：
    显式端口 > 规格默认端口（auto 用占位规格的默认端口）。
    旧版在这里还夹了一层「llama_cpp 回退 llama_port」，等于同一台机器两个端口维度，
    2026-11-10 已随 llama_port 列一起删除。
    """
    return default_port(engine_type, engine_port)


def _public(row) -> dict:
    return {
        "id": row["id"],
        "alias": row["alias"],
        "host": row["host"],
        "port": row["port"],
        "username": row["username"],
        "auth_type": row["auth_type"],
        "browse_paths": row["browse_paths"] or "",
        "notify_enabled": bool(row["notify_enabled"]),
        "notify_type": row["notify_type"] or "wecom",
        "notify_url": row["notify_url"] or "",
        "gateway_excluded": bool(row["gateway_excluded"]),
        "engine_type": row["engine_type"] or AUTO_TYPE,
        "engine_host": row["engine_host"] or "",
        "engine_port": row["engine_port"] or 0,
        "process_cmdline": row["process_cmdline"] or "",
        "has_engine_api_key": bool(row["engine_api_key_enc"]),
        "created_at": row["created_at"],
        "last_connected_at": row["last_connected_at"],
    }


def host_to_conn_dict(row) -> dict:
    """把 hosts 行解密为 SSH 池可用的 dict"""
    d = {
        "id": row["id"],
        "host": row["host"],
        "port": row["port"],
        "username": row["username"],
        "auth_type": row["auth_type"],
    }
    if row["auth_type"] == "key":
        d["key_data"] = decrypt_secret(row["encrypted_pwd"])
        d["key_passphrase"] = decrypt_secret(row["key_passphrase_enc"]) if row["key_passphrase_enc"] else None
    else:
        d["password"] = decrypt_secret(row["encrypted_pwd"])
    return d


def get_host_row(host_id: int):
    row = db.query_one("SELECT * FROM hosts WHERE id = ?", (host_id,))
    if row is None:
        raise ApiError(VALIDATION_FAILED, "主机不存在或已被删除")
    return row


@router.post("/connect")
def connect(req: HostConnectReq, request: Request, user: str = Depends(get_current_user)):
    if req.auth_type not in ("password", "key"):
        raise ApiError(VALIDATION_FAILED, "auth_type 必须是 password 或 key")
    if req.notify_type not in NOTIFY_CHANNELS:
        raise ApiError(VALIDATION_FAILED, "notify_type 必须是 %s 之一" % "/".join(NOTIFY_CHANNELS))
    if req.auth_type == "password" and not req.password:
        raise ApiError(VALIDATION_FAILED, "密码不能为空")
    if req.auth_type == "key" and not req.key_data:
        raise ApiError(VALIDATION_FAILED, "私钥内容不能为空")
    # 引擎类型先校验（get_spec 对未知类型抛错）；监控身份字段留空即「按端口反查」，
    # 不再回填任何字面量默认值——见 spec_monitor_defaults 的说明。
    validate_engine_fields(req.engine_type, req.process_cmdline)
    d_proc, d_unit, d_log_unit = spec_monitor_defaults(req.engine_type)
    unit = (req.systemd_unit or "").strip() or d_unit
    process_name = (req.process_name or "").strip() or d_proc
    log_unit = (req.log_unit or "").strip() or d_log_unit
    validate_monitor_fields(unit, process_name, req.log_source,
                            log_unit, req.log_path, req.disk_mounts)

    test_row = {
        "id": 0,
        "host": req.host,
        "port": req.port,
        "username": req.username,
        "auth_type": req.auth_type,
        "password": req.password,
        "key_data": req.key_data,
        "key_passphrase": req.key_passphrase,
    }
    client = pool.create_client(test_row)
    try:
        run(client, "id -u")
        run(client, "systemctl --version 2>/dev/null || true")
    finally:
        client.close()

    enc = encrypt_secret(req.password if req.auth_type == "password" else req.key_data)
    # 密钥口令留空 = 保持已存口令（与引擎 Key 同语义；旧写法重连一次即静默抹掉）
    existing = db.query_one(
        "SELECT * FROM hosts WHERE host = ? AND port = ? AND username = ?",
        (req.host, req.port, req.username),
    )
    if req.key_passphrase:
        enc_pass = encrypt_secret(req.key_passphrase)
    else:
        enc_pass = existing["key_passphrase_enc"] if existing else None
    mon_vals = (
        1 if req.monitor_enabled else 0,
        req.llama_interval, req.llama_slow_interval, req.llama_timeout,
        req.ssh_interval, req.ssh_keepalive, req.ssh_timeout,
        req.key_path, process_name, unit,
        req.log_source, log_unit, req.log_path,
        1 if req.log_follow else 0, req.log_catchup_sec,
        json.dumps(req.disk_mounts) if req.disk_mounts else '["/"]',
        json.dumps(req.thresholds) if req.thresholds else None,
        req.engine_type or AUTO_TYPE, req.engine_host or "", req.engine_port or 0,
        req.engine_interval, req.engine_slow_interval, req.engine_timeout,
        (req.process_cmdline or "").strip(),
    )
    # 引擎 Key：留空 = 保持已存的 Key（与编辑表单占位语一致）。旧写法无条件写 NULL，
    # 重新连接一次就把已配置的 Key 静默抹掉——用户感知即「API-KEY 设置不上」。
    if req.engine_api_key:
        eng_key_enc = encrypt_secret(req.engine_api_key)
    else:
        eng_key_enc = existing["engine_api_key_enc"] if existing else None
    notify_vals = (1 if req.notify_enabled else 0, req.notify_type or "wecom", req.notify_url or "")
    if existing:
        db.execute(
            """UPDATE hosts SET alias = ?, encrypted_pwd = ?, auth_type = ?, key_passphrase_enc = ?,
               browse_paths = ?, last_connected_at = ?,
               monitor_enabled = ?, llama_interval = ?,
               llama_slow_interval = ?, llama_timeout = ?, ssh_interval = ?, ssh_keepalive = ?,
               ssh_timeout = ?, key_path = ?, process_name = ?, systemd_unit = ?,
               log_source = ?, log_unit = ?, log_path = ?, log_follow = ?, log_catchup_sec = ?,
               disk_mounts = ?, thresholds = ?,
               engine_type = ?, engine_host = ?, engine_port = ?, engine_interval = ?,
               engine_slow_interval = ?, engine_timeout = ?, process_cmdline = ?,
               engine_api_key_enc = ?,
               notify_enabled = ?, notify_type = ?, notify_url = ? WHERE id = ?""",
            (req.alias, enc, req.auth_type, enc_pass, req.browse_paths or "", _now(),
             *mon_vals, eng_key_enc, *notify_vals, existing["id"]),
        )
        host_id = existing["id"]
        action = "restart"
        pool.close_host(host_id)  # 凭证已变更：失效管理侧连接池缓存
        cmd_prefix_forget(host_id)  # root 判定随用户名变，sudo 前缀缓存必须同清
    else:
        mid = req.mid or gen_mid(req.alias, req.host)
        cur = db.execute(
            """INSERT INTO hosts (mid, alias, host, port, username, encrypted_pwd, auth_type,
               key_passphrase_enc, browse_paths, last_connected_at,
               monitor_enabled, llama_interval,
               llama_slow_interval, llama_timeout, ssh_interval, ssh_keepalive,
               ssh_timeout, key_path, process_name, systemd_unit,
               log_source, log_unit, log_path, log_follow, log_catchup_sec,
               disk_mounts, thresholds,
               engine_type, engine_host, engine_port, engine_interval,
               engine_slow_interval, engine_timeout, process_cmdline, engine_api_key_enc,
               notify_enabled, notify_type, notify_url)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mid, req.alias, req.host, req.port, req.username, enc, req.auth_type,
             enc_pass, req.browse_paths or "", _now(), *mon_vals, eng_key_enc, *notify_vals),
        )
        host_id = cur.lastrowid
        action = "start"
    db.log_action(
        host_id, user, "connect", "",
        json.dumps({"host": req.host, "port": req.port, "username": req.username}, ensure_ascii=False),
        request.client.host if request.client else "",
    )
    row = db.query_one("SELECT * FROM hosts WHERE id = ?", (host_id,))
    apply_monitor(request, action, row)
    return ok({"host_id": host_id, "mid": row["mid"]})


@router.get("")
def list_hosts(request: Request, user: str = Depends(get_current_user)):
    """统一主机列表：管理字段 + mid + 监控实时状态。

    返回纯数组（监控前端兼容）：id=mid（监控/路由用），db_id=整型主键（管理 API 用）。
    普通用户按 host 授权过滤（默拒；admin/鉴权关闭不过滤）。
    """
    vis = perm.visible_host_ids(user)
    rows = db.query("SELECT * FROM hosts ORDER BY id")
    if vis is not None:
        rows = [r for r in rows if r["id"] in vis]
    reg = getattr(request.app.state, "registry", None)
    out = []
    for r in rows:
        d = _public(r)
        d["id"] = r["mid"]
        d["db_id"] = r["id"]
        d["name"] = r["alias"] or r["host"]
        d["monitor_enabled"] = bool(r["monitor_enabled"])
        mon = reg.get(r["mid"]) if reg is not None else None
        if mon is not None:
            live = mon.portal_summary()
            live.pop("id", None)
            d.update(live)
        else:
            d.update({
                "online": None, "ssh_ok": None, "model_name": "", "n_params": None,
                "gen_speed_tps": 0.0, "prompt_speed_tps": 0.0, "speed_source": None, "gpus": [],
                "cpu_pct": None, "mem_pct": None, "speed_spark": [],
                "alerts": [], "alerts_count": 0,
            })
        out.append(d)
    return out


@router.get("/engines")
def list_engine_types(request: Request, user: str = Depends(get_current_user)):
    """引擎类型下拉选项：单一真相 = backend/engine/spec.py。
    新增引擎只需在规格表登记 + 写适配器，前端下拉自动出现，无需改前端。"""
    auto_opt = {   # 默认选项：类型由端口探测得出，不让人在表单里猜（2026-11-10 用户裁决）
        "type": AUTO_TYPE,
        "display": "自动检测（按端口识别）",
        "default_port": 0,
        "capabilities": [],
        "model_switchable": False,
    }
    return ok({"engines": [auto_opt] + [
        {
            "type": s.type,
            "display": s.display,
            "default_port": s.default_port,
            "capabilities": sorted(s.capabilities),
            "model_switchable": s.model_switchable,
        }
        for s in SPECS.values()
    ]})


@router.post("/detect")
async def detect_engine_route(req: DetectReq, request: Request,
                              user: str = Depends(get_current_user)):
    """按端口探测推理引擎（主机表单的【检测】按钮）。

    判据与运行时 engine_type=auto 完全同源（engine/detect.py），所以这里的结果
    就是面板实际会采用的结论，不是另一套猜测。api_key 留空时沿用该主机已保存的 key。
    """
    host = (req.engine_host or "").strip()
    if not host:
        raise ApiError(VALIDATION_FAILED, "请先填写引擎地址")
    etype = (req.engine_type or AUTO_TYPE).strip().lower()
    if etype not in SPECS and not is_auto(etype):
        raise ApiError(VALIDATION_FAILED, "engine_type 必须是 %s 之一" % "/".join(type_choices()))
    row = get_host_row(int(req.host_id)) if req.host_id else None
    # 0 不是"没填"，是"用默认端口"：按采集器同一规则展开（显式端口 > 规格默认端口）
    port = resolve_engine_port(etype, int(req.engine_port or 0))
    if not 1 <= port <= 65535:
        raise ApiError(VALIDATION_FAILED, "请先填写合法的引擎端口")
    key = req.engine_api_key
    if key is None and row is not None:
        key = decrypt_secret(row["engine_api_key_enc"]) if row["engine_api_key_enc"] else None
    t0 = time.time()
    det = await detect_endpoint(host, port, api_key=key, timeout=5.0)
    return ok({
        "port": port,                       # 实际探测的端口（0 已按规则展开）
        "detected": det.type if det else None,
        "display": display_of(det.type) if det else "未识别",
        "evidence": det.evidence if det else "该端口没有可辨认的引擎自证（未识别）",
        "trace": list(det.trace) if det else [],
        "latency_ms": int((time.time() - t0) * 1000),
    })


@router.get("/{host_id}/fs")
def list_fs(host_id: int, path: str = "/", pattern: str = "", user: str = Depends(get_current_user)):
    """列出远端目录（SFTP），支持按文件名 pattern 过滤（如 *.gguf）"""
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        path = (path or "/").strip() or "/"
        if not path.startswith("/"):
            path = "/" + path
        while "//" in path:
            path = path.replace("//", "/")
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        sftp = client.open_sftp()
        try:
            attrs = sftp.listdir_attr(path)
        except IOError as e:
            raise ApiError(VALIDATION_FAILED, f"无法列出目录 {path}：{e}")
        finally:
            sftp.close()
        base = path.rstrip("/")
        entries = []
        for a in attrs:
            name = a.filename
            is_dir = stat.S_ISDIR(a.st_mode)
            # 过滤只作用于文件；目录始终显示（否则带过滤时无法导航）
            if pattern and not is_dir and not fnmatch(name, pattern):
                continue
            child = (base + "/" + name) if base else ("/" + name)
            entries.append({"name": name, "path": child, "is_dir": is_dir, "size": a.st_size or 0})
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        parent = "/" if path == "/" else (path.rsplit("/", 1)[0] or "/")
        return ok({"path": path, "parent": parent, "entries": entries})
    finally:
        pool.checkin(client)


@router.put("/{host_id}")
async def update_host(host_id: int, req: HostUpdateReq, request: Request, user: str = Depends(get_current_user)):
    row0 = get_host_row(host_id)
    # 引擎类型先校验（未知类型直接 400），再按"最终引擎类型"的规格补默认值
    eff_engine = req.engine_type if req.engine_type is not None else row0["engine_type"]
    validate_engine_fields(
        eff_engine,
        req.process_cmdline if req.process_cmdline is not None else row0["process_cmdline"],
    )
    d_proc, d_unit, d_log_unit = spec_monitor_defaults(eff_engine)
    # 清空字段 = 交给端口反查（d_* 现在恒为空）；历史行为是回填规格默认值，
    # 那只是把一个写死值换成另一个写死值，非 llama.cpp 主机照样查错单元。
    if req.systemd_unit is not None and not req.systemd_unit.strip():
        req.systemd_unit = d_unit
    if req.process_name is not None and not req.process_name.strip():
        req.process_name = d_proc
    if req.log_unit is not None and not req.log_unit.strip():
        req.log_unit = d_log_unit
    # 校验"更新后最终状态"（变更字段 + 现有值合并），防命令注入
    validate_monitor_fields(
        req.systemd_unit if req.systemd_unit is not None else row0["systemd_unit"],
        req.process_name if req.process_name is not None else row0["process_name"],
        req.log_source if req.log_source is not None else row0["log_source"],
        req.log_unit if req.log_unit is not None else row0["log_unit"],
        req.log_path if req.log_path is not None else row0["log_path"],
        req.disk_mounts if req.disk_mounts is not None else json.loads(row0["disk_mounts"] or "[]"),
    )
    fields, params = [], []
    if req.alias is not None:
        fields.append("alias = ?")
        params.append(req.alias)
    if req.browse_paths is not None:
        fields.append("browse_paths = ?")
        params.append(req.browse_paths)
    # 连接信息（主机/端口/用户名/认证/凭证）；凭证仅当提供非空时更新（重新加密）
    conn_changed = False
    mon_changed = False
    if req.host is not None and req.host.strip():
        fields.append("host = ?"); params.append(req.host.strip()); conn_changed = True
    if req.port is not None:
        fields.append("port = ?"); params.append(int(req.port)); conn_changed = True
    if req.username is not None and req.username.strip():
        fields.append("username = ?"); params.append(req.username.strip()); conn_changed = True
    eff_auth = req.auth_type if req.auth_type in ("password", "key") else row0["auth_type"]
    if req.auth_type is not None and req.auth_type in ("password", "key"):
        fields.append("auth_type = ?"); params.append(req.auth_type); conn_changed = True
    if eff_auth == "key":
        if req.key_data:
            fields.append("encrypted_pwd = ?"); params.append(encrypt_secret(req.key_data)); conn_changed = True
        if req.key_passphrase:
            fields.append("key_passphrase_enc = ?"); params.append(encrypt_secret(req.key_passphrase)); conn_changed = True
    elif req.password:
        fields.append("encrypted_pwd = ?"); params.append(encrypt_secret(req.password)); conn_changed = True
    if req.engine_api_key:
        fields.append("engine_api_key_enc = ?"); params.append(encrypt_secret(req.engine_api_key))
        mon_changed = True   # 引擎密钥变化必须重启监控，否则新 key 直到下次重启才生效
    for f in MONITOR_FIELDS:
        v = getattr(req, f)
        if v is None:
            continue
        if f in ("monitor_enabled", "log_follow"):
            v = 1 if v else 0
        elif f in ("disk_mounts", "thresholds"):
            v = json.dumps(v)
        fields.append(f"{f} = ?")
        params.append(v)
        mon_changed = True
    if fields:
        params.append(host_id)
        db.execute(f"UPDATE hosts SET {', '.join(fields)} WHERE id = ?", tuple(params))
    if conn_changed:
        pool.close_host(host_id)  # 连接信息变更：失效管理侧连接池缓存
        cmd_prefix_forget(host_id)  # root 判定随用户名变，sudo 前缀缓存必须同清
        mon_changed = True        # 触发监控重启（主机/凭证可能变化）
    db.log_action(host_id, user, "update_host", "", "更新主机配置", request.client.host if request.client else "")
    if mon_changed:
        row = db.query_one("SELECT * FROM hosts WHERE id = ?", (host_id,))
        await apply_monitor_async(request, "restart", row)
    return ok({"updated": host_id})


@router.post("/{host_id}/test")
def test_host(host_id: int, request: Request, user: str = Depends(get_current_user)):
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))
    try:
        run(client, "id -u")
    finally:
        client.close()
    db.execute("UPDATE hosts SET last_connected_at = ? WHERE id = ?", (_now(), host_id))
    db.log_action(host_id, user, "connect", "", "测试连接", request.client.host if request.client else "")
    return ok({"ok": True})


@router.post("/{host_id}/connectivity-test")
def connectivity_test(host_id: int, request: Request, user: str = Depends(get_current_user)):
    """连通性测试：SSH（id -u）+ 引擎 API（探测路径与成功判据取自 engine/spec.py），分别计时。"""
    row = get_host_row(host_id)

    ssh = {"ok": False}
    t0 = time.time()
    try:
        client = pool.create_client(host_to_conn_dict(row))
        try:
            run(client, "id -u", timeout=10)
            ssh["ok"] = True
        finally:
            client.close()
        ssh["latency_ms"] = int((time.time() - t0) * 1000)
    except ApiError as e:
        ssh["latency_ms"] = int((time.time() - t0) * 1000)
        ssh["detail"] = e.msg
    except Exception as e:
        ssh["latency_ms"] = int((time.time() - t0) * 1000)
        ssh["detail"] = type(e).__name__

    etype = row["engine_type"] or AUTO_TYPE
    # auto：表单没告诉我们是哪种引擎，探活只能按默认规格试；真实类型由 HostMonitor 探测，
    # 结果在快照 engine.detected_type / detect_evidence 里（表单【检测】按钮走 /api/hosts/detect）。
    espec = placeholder_spec_for(etype)
    info: Probe = espec.info or espec.probe
    ehost = row["engine_host"] or row["host"]
    eport = resolve_engine_port(etype, int(row["engine_port"] or 0))
    ekey = decrypt_secret(row["engine_api_key_enc"]) if row["engine_api_key_enc"] else None
    eng = {"ok": False}
    t0 = time.time()
    try:
        with httpx.Client(
            base_url=_base_url(ehost, eport),
            headers={"Authorization": f"Bearer {ekey}"} if ekey else {},
            timeout=8.0,
        ) as c:
            r = c.get(info.path)
        eng["latency_ms"] = int((time.time() - t0) * 1000)
        if r.status_code == info.ok_status:
            eng["ok"] = True
            if info.version_field:
                try:
                    ver = (r.json() or {}).get(info.version_field)
                    if ver:
                        eng["detail"] = "version %s" % ver
                except Exception:
                    pass
        else:
            eng["detail"] = "HTTP %d" % r.status_code
    except httpx.HTTPError as e:
        eng["latency_ms"] = int((time.time() - t0) * 1000)
        eng["detail"] = "%s: %s" % (type(e).__name__, e)
    except Exception as e:
        eng["latency_ms"] = int((time.time() - t0) * 1000)
        eng["detail"] = type(e).__name__

    db.log_action(host_id, user, "connectivity_test", "",
                  json.dumps({"ssh": ssh.get("ok"), "engine": eng.get("ok")}, ensure_ascii=False),
                  request.client.host if request.client else "")
    return ok({"ok": ssh["ok"] and eng["ok"], "ssh": ssh, "engine": eng})


@router.delete("/{host_id}")
async def delete_host(host_id: int, request: Request, user: str = Depends(get_current_user)):
    """删主机：主机行 + 挂在它 mid 上的从属数据一起删。

    `chat_sessions.host_id` 与 `power_host_config.mid` 都是 TEXT 中键，不是外键，SQLite 不会级联。
    只删 hosts 行的话这两份东西就变成选不到的孤儿：聊天记录永远躺在库里占空间，功耗配置
    （WOL MAC、功率模型、动作授权）在下一次同名 mid 复用时还会悄悄生效。
    `session_logs.host_id` 是 FK ON DELETE SET NULL——故意留着，审计要能追到已删除的主机。
    """
    row = get_host_row(host_id)
    mid = (row["mid"] or "").strip()
    await apply_monitor_async(request, "stop", row)
    pool.close_host(host_id)
    cmd_prefix_forget(host_id)
    chat_removed = db.execute("DELETE FROM chat_sessions WHERE host_id = ?", (mid,)).rowcount if mid else 0
    power_removed = False
    power_store = getattr(request.app.state, "power_store", None)
    if mid and power_store is not None:
        power_removed = power_store.delete_host_config(mid)
    db.log_action(
        host_id, user, "delete_host", "",
        json.dumps({"host": row["host"], "port": row["port"],
                    "chat_sessions": chat_removed, "power_config": power_removed},
                   ensure_ascii=False),
        request.client.host if request.client else "",
    )
    db.execute("DELETE FROM hosts WHERE id = ?", (host_id,))
    return ok({"deleted": host_id, "chat_sessions_removed": chat_removed,
               "power_config_removed": power_removed})


@router.post("/{host_id}/poweroff")
def poweroff(host_id: int, request: Request, user: str = Depends(get_current_user)):
    """关机：分离执行 systemctl poweroff（后台延迟 1s 再执行，让 SSH 命令先干净返回，避免被关机打断）。
    关机后 SSH 立即断开，需手动或带外（IPMI/WOL）重新开机。"""
    row = get_host_row(host_id)
    client = pool.create_client(host_to_conn_dict(row))
    try:
        prefix = cmd_prefix(client, host_id)
        exec_cmd(client, f"{prefix}nohup sh -c 'sleep 1; systemctl poweroff' >/dev/null 2>&1 &")
    finally:
        try:
            client.close()
        except Exception:
            pass
    db.log_action(
        host_id, user, "poweroff", "",
        json.dumps({"host": row["host"]}, ensure_ascii=False),
        request.client.host if request.client else "",
    )
    return ok({"powered_off": True, "host": row["host"]})
