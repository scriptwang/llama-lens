"""P0-2 模型管理：模型清单（读 models_cache 快照）+ 显存适配预估 + 一键切换模型。

- GET  /api/hosts/{host_id}/models       读后台扫描落库的快照（毫秒级）+ 现算 used_by/显存预估/scan 状态
- POST /api/hosts/{host_id}/models/rescan 触发后台重扫（队列合并）
- POST /api/services/{name}/switch-model  改目标服务 ExecStart 的 -m/--mmproj + daemon-reload + 重启

扫描本体（挂载枚举/后缀白名单/magic 抽样/HF 目录信号/一致性）在 ctl/modelscan.py。
"""
import re
import shlex

from fastapi import APIRouter, Depends, Request

from .. import database as db
from .. import modelscan
from ..core import scanner
from ..core.execstart import ParseError, build_execstart, parse_execstart
from ..core.systemctl import systemctl
from ..core.unitfile import detect_execstart_style, find_execstart_span, join_continuation, replace_execstart
from ..errors import (
    ApiError,
    BACKUP_FAILED,
    DAEMON_RELOAD_FAILED,
    FILE_NOT_FOUND,
    PARSE_FAILED,
    VALIDATION_FAILED,
    WRITE_FAILED,
    ok,
    validate_unit_name,
)
from ..schemas import SwitchModelReq
from ..ssh_pool import exec_cmd, pool, sftp_copy, sftp_exists, sftp_read, sftp_write_atomic
from .auth import get_current_user
from .hosts import get_host_row, host_to_conn_dict
from .rules import get_rules_value

router = APIRouter(prefix="/api/hosts", tags=["models"])
svc_router = APIRouter(prefix="/api/services", tags=["models"])

# 量化格式：Q4_K_M / Q6_K / IQ2_XXS / F16 / BF16 ...（取文件名中最后一个匹配，量化一般在末尾）
QUANT_RE = re.compile(r"(I?Q\d+(?:_[A-Z0-9]+)*|BF16|FP16|F16|F32)", re.IGNORECASE)
QUANT_TAIL_RE = re.compile(r"[-_.](I?Q\d+[A-Z0-9_]*|BF16|FP16|F16|F32)$", re.IGNORECASE)

MAX_DEPTH = 6      # 相对浏览路径根的最大深度
MAX_MODELS = 500   # 单次扫描模型数上限
SCAN_TIMEOUT = 60  # find 超时（秒）


# 附属件文件名特征：这些不是可加载主模型（把它们塞进 -m 会让服务起不来）
_AUX_RE = re.compile(r"(mmproj|projector|vocab|tokenizer|chat_template|imatrix)", re.I)


def auxiliary_hit(path: str) -> str:
    """文件名像附属文件（视觉投影 / 词表 / 分词器 / imatrix 量表）时返回命中的特征词，否则空串。

    清单里这些 .gguf 和主模型混在一起（同目录、同扩展名），只看大小认不出来；
    一键切换如果把 mmproj 当主模型写进 ExecStart，服务会直接起不来。
    """
    name = (path or "").rsplit("/", 1)[-1]
    m = _AUX_RE.search(name)
    return m.group(1) if m else ""


def set_model_arg(args: list, model: str) -> bool:
    """把已存在的 -m/--model 参数改成新模型；返回是否改到。

    改不到（命令行里没有这个 flag）时**不追加**：对 NInfer/sglang 这类引擎，
    追加一个 `-m` 是无效参数，会把服务改死。调用方据此拒绝切换。
    """
    hit = False
    for a in args:
        if a.get("flag") in ("-m", "--model"):
            a["value"] = model
            hit = True
    return hit


def _pair_mmproj(models: list) -> None:
    """同目录内配对 mmproj：优先文件名包含模型主名（去量化后缀/扩展名）的，否则取目录内第一个 mmproj 文件。
    mmproj 文件自身不再配对（避免 mmproj 配 mmproj）。"""
    by_dir = {}
    for m in models:
        by_dir.setdefault(m["dir"], []).append(m)
    for m in models:
        if "mmproj" in m["name"].lower():
            continue
        cands = [x for x in by_dir[m["dir"]] if x is not m and "mmproj" in x["name"].lower()]
        if not cands:
            continue
        base = m["name"]
        if base.lower().endswith(".gguf"):
            base = base[:-5]
        base = QUANT_TAIL_RE.sub("", base)
        matched = [x for x in cands if base.lower() in x["name"].lower()]
        if matched:
            pick = sorted(matched, key=lambda x: x["name"].lower())[0]
        elif len(cands) == 1:
            pick = cands[0]  # 目录内唯一 mmproj（如 mmproj-model-f16.gguf 通用命名）
        else:
            continue  # 多个 mmproj 且无主名匹配 → 不配对，避免误配
        m["mmproj"] = pick["path"]
        m["mmproj_name"] = pick["name"]


def _memory_from_registry(request: Request, row) -> dict:
    """优先复用监控快照（零额外 SSH）"""
    reg = getattr(request.app.state, "registry", None)
    if reg is None:
        return None
    mon = reg.monitors.get(row["mid"])
    if mon is None:
        return None
    try:
        snap = mon.snapshot()
    except Exception:
        return None
    hm = snap.get("host_metrics") or {}
    if not hm.get("reachable"):
        return None
    gpus = [
        {
            "index": g.get("index", 0),
            "name": g.get("name", ""),
            "total_mb": g.get("mem_total_mb") or 0,
            "used_mb": g.get("mem_used_mb") or 0,
            "free_mb": g.get("mem_free_mb") or 0,
        }
        for g in hm.get("gpus") or []
    ]
    mem = hm.get("mem") or {}
    ram = {"total_mb": mem.get("total_mb") or 0, "available_mb": mem.get("available_mb") or 0}
    if not gpus and not ram["total_mb"]:
        return None
    return {"gpus": gpus, "ram": ram, "source": "monitor"}


def _probe_memory(client) -> dict:
    """监控不可用时的远端兜底探测（nvidia-smi + free）"""
    gpus = []
    code, out, _ = exec_cmd(
        client,
        "nvidia-smi --query-gpu=index,name,memory.total,memory.used --format=csv,noheader,nounits 2>/dev/null",
        timeout=10,
    )
    if code == 0:
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 4:
                try:
                    total, used = int(parts[2]), int(parts[3])
                except ValueError:
                    continue
                gpus.append({
                    "index": int(parts[0]) if parts[0].isdigit() else 0,
                    "name": parts[1],
                    "total_mb": total,
                    "used_mb": used,
                    "free_mb": max(total - used, 0),
                })
    ram = {"total_mb": 0, "available_mb": 0}
    code, out, _ = exec_cmd(client, "free -m 2>/dev/null | awk '/^Mem:/ {print $2, $7}'", timeout=10)
    if code == 0 and out.strip():
        parts = out.split()
        if len(parts) >= 2:
            try:
                ram = {"total_mb": int(parts[0]), "available_mb": int(parts[1])}
            except ValueError:
                pass
    if not gpus and not ram["total_mb"]:
        return None
    return {"gpus": gpus, "ram": ram, "source": "probe"}


def _fit(size: int, memory: dict) -> dict:
    """适配预估：llama.cpp 支持 GPU+CPU 混合加载，按「空闲显存 + 可用内存」总池评估。
    需求 = 权重 + 约 25% KV cache/运行时开销；总池够权重但不够需求 → 紧张。"""
    if not memory:
        return {"level": "unknown", "note": "无内存数据"}
    size_mb = size / 1024 / 1024
    need = size_mb * 1.25
    gpus = memory.get("gpus") or []
    free_vram = sum(g.get("free_mb") or 0 for g in gpus)
    ram_avail = (memory.get("ram") or {}).get("available_mb") or 0
    total = free_vram + ram_avail
    if total >= need:
        if gpus and free_vram >= need:
            note = f"显存装得下（空闲 {free_vram / 1024:.1f} GiB）"
        elif gpus:
            note = f"装得下（显存 {free_vram / 1024:.1f} + 内存 {ram_avail / 1024:.1f} GiB 混合加载）"
        else:
            note = f"内存装得下（可用 {ram_avail / 1024:.1f} GiB，CPU 推理）"
        return {"level": "ok", "note": note}
    if total >= size_mb:
        return {"level": "tight", "note": "内存紧张（总池仅够权重），建议减小上下文长度"}
    return {"level": "no", "note": "显存与内存均不足"}


_PATH_TOK_RE = re.compile(r"""[ \t"'=(/](/[A-Za-z0-9._/+ -]+)""")   # 脚本里出现的绝对路径（宽松抓，靠与清单精确匹配收口）
_SCRIPT_READ_MAX = 64 * 1024


def _expand_script_paths(client, services: list, svc_paths: list) -> None:
    """ExecStart 是 .sh/.py 包装脚本的服务（sglang-run-*.sh / strata run-*.sh…），模型路径写在
    脚本里而非 ExecStart——读脚本内容（一层，不递归追脚本里的脚本）把绝对路径补进占用集合。"""
    read = 0
    for name, paths in svc_paths:
        src = next((sv.get("execstart") or "" for sv in services if sv.get("name") == name), "")
        exe = src.strip()
        if exe.startswith("ExecStart="):          # scanner 下发的是整行「ExecStart=…」
            exe = exe[len("ExecStart="):]
        exe = (exe.split() or [""])[0]
        if not exe.endswith((".sh", ".py")) or read >= 20:
            continue
        try:
            content = sftp_read(client, exe)[:_SCRIPT_READ_MAX]
        except Exception:
            continue
        read += 1
        for m in _PATH_TOK_RE.finditer(content):
            tok = m.group(1).rstrip(".,;:")
            if len(tok) > 1:
                paths.add(tok)


def _service_model_map(services: list) -> tuple:
    """解析各服务 ExecStart 引用的绝对路径 → (model→[服务], mmproj→[服务], [(服务, 全部路径值)])。

    vLLM/SGLang 的模型是 --model 目录或位置参数，ComfyUI 类服务不引用——第三项保留
    每个服务出现过的全部绝对路径，供目录/权重模型做前缀匹配占用。"""
    in_use, mm_in_use, svc_paths = {}, {}, []
    for svc in services:
        try:
            parsed = parse_execstart(svc.get("execstart") or "")
        except ParseError:
            continue
        paths = set()
        for a in parsed["args"]:
            v = a.get("value")
            if not v or not v.startswith("/"):
                continue
            paths.add(v)
            if a.get("flag") in ("-m", "--model"):
                in_use.setdefault(v, []).append(svc["name"])
            elif a.get("flag") == "--mmproj":
                mm_in_use.setdefault(v, []).append(svc["name"])
        svc_paths.append((svc["name"], paths))
    return in_use, mm_in_use, svc_paths


@router.get("/{host_id}/models")
def list_models(host_id: int, request: Request, min_mb: int = 0, user: str = Depends(get_current_user)):
    """模型清单：读 models_cache 快照（后台扫描落库，毫秒级返回）。
    used_by/显存预估是动态的——查询时现算；快照缺失自动触发首扫，前端据 scan.running 轮询。"""
    row = get_host_row(host_id)
    snap = modelscan.read_snapshot(host_id)
    if snap is None:
        modelscan.request_scan(host_id, modelscan.PRIO_EVENT)
        models = []
        scan = {"never_scanned": True, "running": True, "partial": 0, "skipped": [], "scanned_at": 0}
    else:
        models = [dict(m) for m in snap["models"]]
        scan = {"never_scanned": False, "running": modelscan.is_running(host_id),
                "partial": snap["partial"], "skipped": snap["skipped"], "scanned_at": snap["scanned_at"]}
    for m in models:
        m.setdefault("dir", m["path"].rsplit("/", 1)[0] or "/")
        m.setdefault("mmproj", "")
        m.setdefault("mmproj_name", "")
    # mmproj 配对在读取时对 gguf 子集现算：快照只存事实，配对是视图语义
    _pair_mmproj([m for m in models if m.get("kind") == "gguf"])
    client = pool.checkout(host_to_conn_dict(row))
    try:
        services = scanner.scan_services(client, get_rules_value())
        memory = _memory_from_registry(request, row) or _probe_memory(client)
        svc_in_use, svc_mm, svc_paths = _service_model_map(services)
        _expand_script_paths(client, services, svc_paths)   # 脚本包装服务的模型引用在 .sh 里
    finally:
        pool.checkin(client)
    if min_mb > 0:
        models = [m for m in models if m["size"] >= min_mb * 1024 * 1024]
    in_use, mm_in_use = svc_in_use, svc_mm
    for m in models:
        used = in_use.get(m["path"], [])
        if not used and m.get("kind") in ("hf", "weights"):
            # 目录/权重模型：服务命令行里的路径等于它、或落在它里面（vLLM --model 目录等）
            used = [n for n, ps in svc_paths
                    if m["path"] in ps or (m["kind"] == "hf" and any(p.startswith(m["path"] + "/") for p in ps))]
        m["used_by"] = used
        m["auxiliary"] = auxiliary_hit(m["name"])  # 非空 = 附属件（不能当主模型切换）
        if "mmproj" in m["name"].lower():
            m["mmproj_used_by"] = mm_in_use.get(m["path"], [])
        else:
            m["mmproj_used_by"] = mm_in_use.get(m["mmproj"], []) if m["mmproj"] else []
        m["fit"] = _fit(m["size"], memory)
    return ok({"models": models, "services": services, "memory": memory, "scan": scan})


@router.post("/{host_id}/models/rescan")
def rescan_models(host_id: int, request: Request, user: str = Depends(get_current_user)):
    """手动触发后台重扫（队列合并：排队中不重复排；扫描中则扫完自动补一轮）"""
    get_host_row(host_id)
    status = modelscan.request_scan(host_id)
    db.log_action(host_id, user, "models_rescan", "-", status,
                  request.client.host if request.client else "")
    return ok({"status": status})


@svc_router.post("/{name}/switch-model")
def switch_model(name: str, host_id: int, req: SwitchModelReq, request: Request,
                 user: str = Depends(get_current_user)):
    """一键切换模型：改 ExecStart 的 -m（含 --mmproj）+ 备份 + daemon-reload + 重启"""
    validate_unit_name(name)
    model = (req.model_path or "").strip()
    if not model.startswith("/"):
        raise ApiError(VALIDATION_FAILED, "model_path 必须是绝对路径")
    mmproj = (req.mmproj_path or "").strip()
    row = get_host_row(host_id)
    client = pool.checkout(host_to_conn_dict(row))
    try:
        code, out, _ = exec_cmd(client, f"systemctl show {name} -p FragmentPath --value 2>/dev/null")
        fragment = out.strip()
        if not fragment or not sftp_exists(client, fragment):
            raise ApiError(FILE_NOT_FOUND, f"服务文件不存在：{name}")
        if not sftp_exists(client, model):
            raise ApiError(FILE_NOT_FOUND, f"模型文件不存在：{model}")
        aux = auxiliary_hit(model)
        if aux:
            raise ApiError(VALIDATION_FAILED,
                           "%s 看着是附属文件（命中 %s），不是可加载主模型；"
                           "视觉投影请填在 mmproj 位置" % (model.rsplit("/", 1)[-1], aux))
        if mmproj and not sftp_exists(client, mmproj):
            raise ApiError(FILE_NOT_FOUND, f"mmproj 文件不存在：{mmproj}")

        content = sftp_read(client, fragment)
        lines = content.splitlines()
        span = find_execstart_span(lines)
        if span is None:
            raise ApiError(PARSE_FAILED, "未找到 ExecStart 行")
        try:
            parsed = parse_execstart(join_continuation(lines, span[0], span[1]))
        except ParseError as e:
            raise ApiError(PARSE_FAILED, str(e))

        args = parsed["args"]
        if not set_model_arg(args, model):
            # NInfer / sglang 的模型是位置参数或别的写法（没有 -m/--model）。
            # 旧代码在这种情况下会往命令行尾巴上追加一个 "-m 路径"——对非 llama.cpp 二进制
            # 那是无效参数，紧接着 daemon-reload + restart，等于把正在服务的 GPU 主机改坏。
            raise ApiError(VALIDATION_FAILED,
                           "该服务的命令行里没有 -m/--model（%s 这类引擎用位置参数或其它写法），"
                           "自动切换只支持 llama.cpp 风格命令行，已拒绝以免改坏服务；"
                           "请在【服务】里手工编辑 ExecStart" % parsed["executable"].rsplit("/", 1)[-1])
        if mmproj:
            has_mm = False
            for a in args:
                if a.get("flag") == "--mmproj":
                    a["value"] = mmproj
                    has_mm = True
            if not has_mm:
                args.append({"flag": "--mmproj", "canonical": "model", "value": mmproj, "known": True})
        else:
            args = [a for a in args if a.get("flag") != "--mmproj"]

        style = detect_execstart_style(lines, span)
        new_content = replace_execstart(content, build_execstart(parsed, args, style, lines, span))

        try:
            sftp_copy(client, fragment, fragment + ".bak")
        except Exception as e:
            raise ApiError(BACKUP_FAILED, f"备份失败，已中止写入：{e}")
        try:
            sftp_write_atomic(client, fragment, new_content)
        except Exception as e:
            raise ApiError(WRITE_FAILED, f"写入失败：{e}")

        code, out, err = systemctl(client, host_id, "daemon-reload")
        if code != 0:
            # 与 save_config/create/delete 同模式回滚：新内容已落盘但 reload 失败 → 还原 .bak
            try:
                sftp_copy(client, fragment + ".bak", fragment)
                exec_cmd(client, "systemctl daemon-reload 2>/dev/null")
            except Exception:
                pass
            raise ApiError(DAEMON_RELOAD_FAILED, f"daemon-reload 失败，已从备份还原：{err.strip()}")
        restarted, restart_error = False, ""
        code, out, err = systemctl(client, host_id, "restart", name, timeout=90)
        if code == 0:
            restarted = True
        else:
            restart_error = (err or out).strip()
        db.log_action(host_id, user, "switch_model", name,
                      f"model={model}, mmproj={mmproj}",
                      request.client.host if request.client else "")
    finally:
        pool.checkin(client)
    return ok({"reloaded": True, "restarted": restarted, "restart_error": restart_error,
               "model": model, "mmproj": mmproj})
