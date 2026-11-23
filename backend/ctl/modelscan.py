"""模型索引子系统：远端扫描 → SQLite 快照（models_cache），页面读库不扫盘。

设计（2026-11-23 用户拍板）：
- 只扫本地盘挂载（ext4/xfs/…），CIFS/NFS/网络挂载一律跳过并如实记录（用户：「不要扫描CIFS」）
- 识别不靠后缀单打：后缀白名单 + 文件头 magic 抽样（≥50MB 未知后缀）+ 目录结构信号（HF config.json）
- 扫描全在后台线程（每主机串行队列，重复触发合并），GET 只读库 = 毫秒级
- 一致性：整快照组装完（或超时 partial）才单行原子替换，库里永远是一份完整代际；
  面板经手的文件增删改名 → 触发该主机后台重扫（队列合并），外部改动靠周期扫自愈
- 服务占用 used_by / VRAM 预估不入库：服务配置与显存是动态的，查询时现算

表：models_cache(host_id PK, scanned_at, partial, skipped, payload JSON)——与 services_cache 同构。
"""
import json
import logging
import queue
import re
import shlex
import threading
import time

from . import database as db
from .ssh_pool import exec_cmd, pool

log = logging.getLogger("modelscan")

# ── 扫描参数 ────────────────────────────────────────────────────────────────
WEIGHTS_MIN_MB = 20      # 散权重下限：模型文件都是大块头；小 .pt/.pth 是 Python 夹具（distutils-precedence.pth 实案）
MAGIC_MIN_MB = 50        # 未知后缀进入 magic 抽样的下限
MAX_ROWS = 3000          # 单主机行数上限（实测 ai 20MB 档 ~300 行，余量充足）
FIND_TIMEOUT = 300       # 单根 find 超时（本地 ext4 全盘无深度限实测 7.4s；超时=大目录异常，保 partial）
SCAN_STAGGER_S = 2       # 多主机预热之间的间隔，防 SSH 风暴
PERIODIC_S = 6 * 3600    # 周期全扫

# 本地文件系统白名单：不在表里的一律视为网络/伪挂载跳过（CIFS/NFS/fuse/overlay…）
LOCAL_FSTYPES = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "jfs", "reiserfs",
                 "ntfs", "ntfs3", "vfat", "exfat", "zfs"}
SKIP_MOUNT_PREFIX = ("/proc", "/sys", "/dev", "/run", "/boot")   # /boot 无模型且是引导分区

# 后缀白名单（核心直通，不看 magic）
CORE_EXTS = (".safetensors", ".gguf", ".ckpt", ".pt", ".pth", ".onnx", ".pack")
# magic 命中表：前缀十六进制 → (kind, magic 名)。safetensors 判 hex[16:18]=='7b'（LE 头长后紧跟 '{'）
_MAGIC_PREFIX = {
    "47475546": ("gguf", "gguf"),                       # GGUF
    "504b0304": ("weights", "torch-zip"),               # zip：torch 新版 ckpt
    "8002": ("weights", "pickle"), "8003": ("weights", "pickle"),
    "8004": ("weights", "pickle"), "8005": ("weights", "pickle"),
}
_EXTLABEL = {".gguf": "gguf", ".safetensors": "safetensors", ".pack": "pack"}

_PRUNE = "-not -path '*/var/lib/docker/*' -not -path '*/snap/*' -not -path '*/.git/*'"


def _row_ext(path: str) -> str:
    p = path.lower()
    for e in CORE_EXTS:
        if p.endswith(e):
            return e
    # 分片/杂后缀：取最后一段扩展名（无点则空）
    base = p.rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return "." + base.rsplit(".", 1)[-1]


def _category_of(path: str) -> str:
    """ComfyUI 惯例：路径里 models 段的下一段作类别；没有则空"""
    segs = path.split("/")
    for i, seg in enumerate(segs):
        if seg.lower() == "models" and i + 1 < len(segs) - 1:
            return segs[i + 1]
    return ""


# ── 挂载枚举 ────────────────────────────────────────────────────────────────
def list_roots(client) -> tuple:
    """findmnt 一次：返回 (本地根列表, [(挂载点, fstype) 跳过说明])"""
    code, out, _ = exec_cmd(client, "findmnt -rno TARGET,FSTYPE 2>/dev/null", timeout=15)
    roots, skipped = [], []
    if code != 0:
        return ["/"], []
    seen_target = set()
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        target, fst = parts[0], parts[1].strip()
        if target in seen_target:      # bind 重复挂载：保留第一条
            continue
        seen_target.add(target)
        if fst in LOCAL_FSTYPES and not any(target == p or target.startswith(p + "/") for p in SKIP_MOUNT_PREFIX):
            roots.append(target)
        elif target != "/" and not any(target.startswith(p) for p in ("/proc", "/sys", "/dev", "/run")):
            skipped.append((target, fst))
    return (roots or ["/"]), skipped


# ── 单根扫描 ────────────────────────────────────────────────────────────────
def _find_lines(client, cmd: str, timeout: int) -> tuple:
    """执行 find 取 (rows, truncated_by_head_or_timeout)"""
    code, out, _ = exec_cmd(client, cmd, timeout=timeout)
    lines = (out or "").splitlines()
    hit_head = len(lines) >= MAX_ROWS
    ok_rc = code in (0, 1)             # find 权限错误 rc=1 但已扫部分可用
    return lines, (not ok_rc or hit_head)


def scan_host(client) -> tuple:
    """全量扫描一台主机（本地挂载）。返回 (rows, meta)；rows=[{path,name,kind,category,size,mtime,quant,magic}]"""
    roots, skipped = list_roots(client)
    found = {}
    truncated = False
    # ① GGUF（含 .cache/huggingface——HF hub 缓存是合法模型位置，不 prune）
    for root in roots:
        cmd = (f"find {shlex.quote(root)} -xdev -type f -name '*.gguf' "
               f"{_PRUNE} -printf '%s\\t%T@\\t%p\\n' 2>/dev/null | head -n {MAX_ROWS}")
        lines, trunc = _find_lines(client, cmd, FIND_TIMEOUT)
        truncated = truncated or trunc
        for ln in lines:
            p = ln.split("\t", 2)
            if len(p) != 3:
                continue
            path = p[2].strip()
            if path and path not in found:
                try:
                    found[path] = {"path": path, "name": path.rsplit("/", 1)[-1], "kind": "gguf",
                                   "category": "", "size": int(p[0]), "mtime": int(float(p[1])),
                                   "quant": "", "magic": ""}
                except ValueError:
                    continue
    # ② HF 目录（config.json 浅层信号；无深度限，本地盘便宜）
    hf_dirs = set()
    for root in roots:
        code, res, _ = exec_cmd(
            client,
            f"find {shlex.quote(root)} -xdev -type f -name config.json {_PRUNE} "
            f"-printf '%h\\n' 2>/dev/null | sort -u | head -n {MAX_ROWS}", timeout=FIND_TIMEOUT)
        for d in sorted({x.strip() for x in (res or "").splitlines() if x.strip().startswith("/")}):
            if not any(d == k or d.startswith(k + "/") for k in hf_dirs):
                hf_dirs.add(d)
    hf_dirs = sorted(hf_dirs)
    for i in range(0, len(hf_dirs), 80):
        chunk = hf_dirs[i:i + 80]
        lines = []
        for d in chunk:
            q = shlex.quote(d)
            lines.append(
                'd=' + q + '; '
                'if ls "$d"/*.gguf >/dev/null 2>&1; then :; '
                'elif [ -n "$(ls "$d"/*.safetensors "$d"/*.bin 2>/dev/null)" ]; then '
                'sz=$(du -sk "$d" 2>/dev/null | cut -f1); '
                'mt=$(stat -c %Y "$d" 2>/dev/null); '
                "qt=$(awk -F'\"' '{for(i=1;i<=NF;i++) if($i==\"quant_method\"){print $(i+2); exit}}' "
                "\"$d/config.json\" 2>/dev/null | head -n1); "
                'echo "$d|$sz|$mt|$qt"; fi')
        _code, det, _e = exec_cmd(client, "\n".join(lines), timeout=FIND_TIMEOUT)
        for ln in (det or "").splitlines():
            p = ln.strip().split("|")
            if len(p) != 4:
                continue
            try:
                kb = int(p[1] or 0)
            except ValueError:
                kb = 0
            if kb <= 0:
                continue
            try:
                mt = int(p[2] or 0)
            except ValueError:
                mt = 0
            d = p[0]
            found[d] = {"path": d, "name": d.rsplit("/", 1)[-1], "kind": "hf", "category": "",
                        "size": kb * 1024, "mtime": mt, "quant": (p[3] or "").upper(), "magic": ""}
    # ③ 散权重（核心后缀 + 体积下限）
    for root in roots:
        cmd = (f"find {shlex.quote(root)} -xdev -type f -size +{WEIGHTS_MIN_MB}M "
               f"\\( -name '*.safetensors' -o -name '*.ckpt' -o -name '*.pt' -o -name '*.pth' "
               f"-o -name '*.onnx' -o -name '*.pack' \\) "
               f"{_PRUNE} -printf '%s\\t%T@\\t%p\\n' 2>/dev/null | head -n {MAX_ROWS}")
        lines, trunc = _find_lines(client, cmd, FIND_TIMEOUT)
        truncated = truncated or trunc
        for ln in lines:
            p = ln.split("\t", 2)
            if len(p) != 3:
                continue
            path = p[2].strip()
            if not path or path in found:
                continue
            parent = path.rsplit("/", 1)[0] or "/"
            if any(parent == hd or parent.startswith(hd + "/") for hd in hf_dirs):
                continue        # HF 目录已聚合
            try:
                found[path] = {"path": path, "name": path.rsplit("/", 1)[-1], "kind": "weights",
                               "category": _category_of(path), "size": int(p[0]),
                               "mtime": int(float(p[1])), "quant": "", "magic": _EXTLABEL.get(_row_ext(path), "")}
            except ValueError:
                continue
    # ④ magic 抽样：≥MAGIC_MIN_MB 且后缀不在核心集的大文件（.bin 分片 / 无后缀 / 未知格式在这里被内容定罪）
    cand = []
    for root in roots:
        cmd = (f"find {shlex.quote(root)} -xdev -type f -size +{MAGIC_MIN_MB}M "
               f"-not -name '*.safetensors' -not -name '*.gguf' -not -name '*.ckpt' -not -name '*.pt' "
               f"-not -name '*.pth' -not -name '*.onnx' -not -name '*.pack' -not -name '*.so*' "
               f"{_PRUNE} -printf '%s\\t%T@\\t%p\\n' 2>/dev/null | head -n {MAX_ROWS}")
        lines, _tr = _find_lines(client, cmd, FIND_TIMEOUT)
        for ln in lines:
            p = ln.split("\t", 2)
            if len(p) != 3:
                continue
            path = p[2].strip()
            if path and path not in found:
                parent = path.rsplit("/", 1)[0] or "/"
                if any(parent == hd or parent.startswith(hd + "/") for hd in hf_dirs):
                    continue
                cand.append((path, int(p[0]) if p[0].isdigit() else 0, int(float(p[1])) if p[1] else 0))
    cand = cand[:600]
    for i in range(0, len(cand), 60):
        batch = cand[i:i + 60]
        shell = []
        for path, _s, _m in batch:
            q = shlex.quote(path)
            shell.append(f"printf '%s|' {q}; head -c 12 {q} 2>/dev/null | od -An -tx1 | tr -d ' \\n'; echo")
        _code, out, _e = exec_cmd(client, "\n".join(shell), timeout=FIND_TIMEOUT)
        for ln in (out or "").splitlines():
            path, _, hexs = ln.partition("|")
            path = path.strip()
            hexs = hexs.strip().lower()
            if not path or path in found:
                continue
            hit = _MAGIC_PREFIX.get(hexs[:8]) or _MAGIC_PREFIX.get(hexs[:4])
            if not hit and hexs[16:18] == "7b":
                hit = ("weights", "safetensors")
            if not hit:
                continue          # .so(7f454c46)/docker blob/随机数据：内容判非模型，不列
            kind, magic = hit
            meta = next(((pp, s, m) for pp, s, m in batch if pp == path), None)
            if not meta:
                continue
            found[path] = {"path": path, "name": path.rsplit("/", 1)[-1],
                           "kind": kind if kind == "gguf" else "weights",
                           "category": _category_of(path), "size": meta[1], "mtime": meta[2],
                           "quant": "", "magic": magic}
    rows = list(found.values())
    # gguf 量化标签（同 _scan_gguf 语义）
    _q = re.compile(r"(I?Q\d+(?:_[A-Z0-9]+)*|BF16|FP16|F16|F32)", re.I)
    for r in rows:
        if r["kind"] == "gguf" and not r["quant"]:
            mm = _q.findall(r["name"])
            r["quant"] = mm[-1].upper() if mm else ""
    rows.sort(key=lambda r: r["path"].lower())
    meta = {"roots": roots,
            "skipped": [f"{t} ({f})" for t, f in skipped],
            "partial": bool(truncated)}
    return rows, meta


# ── 快照库 ──────────────────────────────────────────────────────────────────
def read_snapshot(host_id: int):
    row = db.query_one("SELECT scanned_at, partial, skipped, payload FROM models_cache WHERE host_id=?", (host_id,))
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except Exception:
        payload = []
    return {"scanned_at": row["scanned_at"], "partial": row["partial"],
            "skipped": [s for s in (row["skipped"] or "").split(";") if s],
            "models": payload}


def _write_snapshot(host_id: int, rows: list, meta: dict) -> None:
    conn = db.get_conn()
    with db._lock:
        # 单行 REPLACE 即原子换快照：库里永远是一份完整代际，无幽灵行（Python sqlite3 隐式事务，勿手动 BEGIN）
        conn.execute(
            "INSERT OR REPLACE INTO models_cache(host_id, scanned_at, partial, skipped, payload) VALUES (?,?,?,?,?)",
            (host_id, int(time.time()), 1 if meta.get("partial") else 0,
             ";".join(meta.get("skipped") or []), json.dumps(rows, ensure_ascii=False)))
        conn.commit()


# ── 后台扫描队列（每主机合并去重，全局串行防 SSH 风暴）──────────────────────
# 优先级队列：事件触发(0) > 手动(1) > 周期/预热(2)。
# 教训（2026-11-23 实测）：纯 FIFO 时 dev/devbox 全盘扫 56~93s 会把 ai 的文件联动重扫卡到队尾，
# 用户上传模型 25s 后看不见——增量必须插队到周期任务前面。
_jobs: "queue.PriorityQueue" = queue.PriorityQueue()
_queued: dict = {}        # host_id -> 当前有效优先级；出队校验，低优先级旧条目被跳过
_seq = 0
_queued_lock = threading.Lock()
_current: set = set()
_rerun: set = set()
_worker = None
_worker_lock = threading.Lock()

PRIO_EVENT, PRIO_MANUAL, PRIO_PERIODIC = 0, 1, 2


def _ensure_worker():
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name="modelscan", daemon=True)
            _worker.start()


def _next_seq():
    global _seq
    _seq += 1
    return _seq


def _worker_loop():
    while True:
        prio, _seqno, host_id = _jobs.get()
        with _queued_lock:
            cur = _queued.get(host_id)
            if cur is not None and prio > cur:
                continue                      # 已被更高优先级条目取代
            if cur == prio:
                del _queued[host_id]
            _current.add(host_id)
        try:
            _scan_one(host_id)
        except Exception as e:
            log.warning("模型扫描 host=%s 失败: %s", host_id, e)
        finally:
            with _queued_lock:
                rerun = host_id in _rerun
                _rerun.discard(host_id)
                _current.discard(host_id)
                if rerun:                     # 扫描过程中又被触发：补一轮（事件级优先）
                    _queued[host_id] = PRIO_EVENT
                    _jobs.put((PRIO_EVENT, _next_seq(), host_id))


def _scan_one(host_id: int) -> bool:
    row = db.query_one("SELECT * FROM hosts WHERE id=?", (host_id,))
    if row is None:
        return False
    from .routers.hosts import host_to_conn_dict    # 延迟 import：避免 router↔core 环
    client = pool.checkout(host_to_conn_dict(row))
    try:
        rows, meta = scan_host(client)
    finally:
        pool.checkin(client)
    _write_snapshot(host_id, rows, meta)
    log.info("模型扫描 host=%s：%d 条（roots=%s skipped=%d partial=%s）",
             host_id, len(rows), ",".join(meta["roots"]), len(meta["skipped"]), meta["partial"])
    return True


def request_scan(host_id: int, prio: int = PRIO_MANUAL) -> str:
    """入队扫描。已在队列：优先级可升不可降（升级=再插一条，旧条目出队时被校验跳过）。
    正在扫：标 rerun，扫完自动补一轮。"""
    _ensure_worker()
    with _queued_lock:
        if host_id in _current:
            _rerun.add(host_id)
            return "running"
        cur = _queued.get(host_id)
        if cur is None:
            _queued[host_id] = prio
            _jobs.put((prio, _next_seq(), host_id))
            return "queued"
        if prio < cur:
            _queued[host_id] = prio
            _jobs.put((prio, _next_seq(), host_id))
            return "promoted"
        return "merged"


def is_running(host_id: int) -> bool:
    with _queued_lock:
        return host_id in _current or host_id in _queued


def snapshot_age(host_id: int) -> int:
    snap = read_snapshot(host_id)
    return int(time.time()) - snap["scanned_at"] if snap else -1


# ── 面板文件操作后的联动：快照存在且变化可能触及模型 → 后台重扫（合并）──────
MODEL_TOUCH_EXTS = CORE_EXTS
_fs_debounce: dict = {}


def on_fs_change(host_id: int, path: str = "", is_dir: bool = False) -> None:
    """文件页增删改名后调用。目录/未知影响 → 重扫整主机（队列合并）；
    后缀明显不是模型且是单文件 → 忽略。"""
    if path and not is_dir and _row_ext(path) not in MODEL_TOUCH_EXTS:
        return
    now = time.time()
    if now - _fs_debounce.get(host_id, 0) < 2.0:      # 批量操作 2s 合并窗
        return
    _fs_debounce[host_id] = now
    if read_snapshot(host_id) is None:
        return                                        # 没快照就不因文件操作平白首扫
    request_scan(host_id, PRIO_EVENT)


# ── 预热与周期扫 ────────────────────────────────────────────────────────────
def warmup_and_periodic() -> None:
    """启动预热：逐主机错峰首扫；之后每 PERIODIC_S 全量重扫一遍。daemon 线程。
    扫的过程中被 on_fs_change 标 rerun 的补扫由 worker 收尾逻辑保证，这里只管排队。"""
    def loop():
        time.sleep(4)
        while True:
            for h in db.query("SELECT id FROM hosts ORDER BY id"):
                request_scan(h["id"], PRIO_PERIODIC)
                time.sleep(SCAN_STAGGER_S)
            time.sleep(PERIODIC_S)
    threading.Thread(target=loop, name="modelscan-periodic", daemon=True).start()
