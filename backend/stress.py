"""CPU 压测 / 内存测速（纯 python3，免安装）。

设计要点
--------
- 不依赖 stress-ng——内网机常没有 apt 源。主机只要求有 python3
  （Ubuntu 全系预带；实测 tvai 3.12 / 2080ai 3.14）。
- 脚本内联生成（数学循环占 CPU / 大块 bytearray 并发 copy 测内存带宽），
  shlex.quote 包进 `python3 -c`；deadline 写死在脚本里自退，外层再套
  coreutils `timeout` 双保险。
- 用 `setsid nohup ... & echo $!` 后台化并拿到 PID；stop 端点按进程组杀
  （setsid 后 PID 即组长，`kill -- -PID` 连带杀 multiprocessing worker）。
- 内存测速 = 每 worker 两块缓冲（源+目标）反复整块 copy，缓冲合计 ≤
  MemAvailable×25%（封顶 24GB）、单块 ≥64MB（大于 L3 才压到 DRAM）。
  流量按 读+写 计（copy 一次 = 2×缓冲字节），与内存卡 SMBIOS 理论带宽
  同一口径可直接对比。结果由脚本 stdout 写 /tmp 文件，面板在测速结束后
  cat 回来解析（读后即删）。
- CPU 压测输出丢弃（不关心结果，只制造负载）；测速才需要回收结果。
- GPU 算力压测（gpucalc）：同 vram 思路，Driver API + 内联 PTX FMA kernel，
  校准后按批发射到 deadline，RESULT 口径 = 逻辑 FLOPS/秒（GFLOPS）。
- 会话状态放模块级 dict（单进程部署，重启丢失可接受：任务本身有自限时长）。
"""
import json
import os
import shlex
import time
from typing import Dict, Optional

# ---------------------------------------------------------------------------
MAX_DURATION_S = 600      # 压测/测速时长上限（10 分钟）
MIN_DURATION_S = 5
MEM_FRAC = 0.25           # 测速缓冲合计 = MemAvailable × 25%
MEM_CAP_GB = 24
MEM_MIN_GB = 1
MS_MIN_MB = 64            # 单块缓冲下限（大于 L3 才测的是 DRAM，不是缓存）
MS_MAX_MB = 1024          # 单块缓冲上限
MS_MAX_WORKERS = 8        # 测速并发上限（内存带宽 4-6 线程即饱和，多了只是排队）
MEMSPEED_OUT = "/tmp/llmlens-memspeed.out"   # 固定路径：cpu/memspeed 共用每主机一个会话坑
VRAM_OUT = "/tmp/llmlens-vramspeed-g%d.out"      # 结果文件按卡：两卡可同时测速互不串
GPUCALC_OUT = "/tmp/llmlens-gpucalc-g%d.out"     # 同上，按卡分文件分会话
GPU_KINDS = ("vram", "gpucalc")
RESULT_LATE_S = 45        # 测速结束后允许结果文件迟到的窗口（worker 退出+join）
STALE_SESSION_S = 7200    # 超过 2h 的残留会话直接清（主机重启等边界）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RESULT_DIR = os.path.join(_ROOT, "data", "memspeed")     # 内存测速上次结果（重启不丢）
_VRAM_RESULT_DIR = os.path.join(_ROOT, "data", "vramspeed")  # 显存测速按 GPU 分别持久化
_CALC_RESULT_DIR = os.path.join(_ROOT, "data", "gpucalc")    # GPU 算力压测按 GPU 分别持久化

sessions: Dict[str, Dict] = {}      # mid -> 会话
_available_cache: Dict[str, tuple] = {}   # mid -> (ts, bool)


class StressError(Exception):
    """带 HTTP 语义的压测错误（detail 可直接给用户看）。"""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _py_run(script: str, duration_s: int, out_file: str = "/dev/null") -> str:
    """setsid 后台跑内联 python3；deadline 在脚本内，外层 timeout 兜底 +15s。"""
    return ("setsid nohup timeout %d python3 -c %s > %s 2>/dev/null & echo $!"
            % (int(duration_s) + 15, shlex.quote(script), out_file))


def build_cpu_cmd(duration_s: int, threads: int) -> str:
    script = (
        "import math, time, multiprocessing\n"
        "multiprocessing.set_start_method('fork', force=True)\n"
        "D = time.time() + %d\n"
        "def w():\n"
        "    s = 0.0\n"
        "    while time.time() < D:\n"
        "        for _ in range(200000):\n"
        "            s += math.sqrt(12345.678)\n"
        "ps = [multiprocessing.Process(target=w) for _ in range(%d)]\n"
        "[p.start() for p in ps]\n"
        "[p.join() for p in ps]\n"
    ) % (int(duration_s), max(1, int(threads)))
    return _py_run(script, duration_s)


def build_mem_speed_cmd(duration_s: int, workers: int, mb: int) -> str:
    """每 worker 两块 MB 级缓冲反复整块 copy；stdout 写 `RESULT <流量字节> <秒>`。
    copy 一次 = 读 src + 写 dst = 2×字节，与 SMBIOS 理论带宽同口径。

    注：脚本里 set_start_method('fork') 是必须的——Python 3.14 起 Linux 默认起法改为
    forkserver，`python3 -c` 内联脚本没有可导入的 __main__，forkserver 子进程取不到
    worker 函数（AttributeError: module '__main__' has no attribute 'w'），worker 全灭
    且 RESULT 不写（2080ai 实测踩中；旧版 Python 默认 fork 所以从没暴露）。"""
    script = (
        "import time, multiprocessing\n"
        "multiprocessing.set_start_method('fork', force=True)\n"
        "D = time.time() + %d\n"
        "W = max(1, %d)\n"
        "MB = max(16, %d)\n"
        "def w(q):\n"
        "    a = bytearray(MB * 2**20)\n"
        "    b = bytearray(MB * 2**20)\n"
        "    n = 0\n"
        "    t0 = time.time()\n"
        "    while time.time() < D:\n"
        "        b[:] = a\n"
        "        n += 1\n"
        "    el = time.time() - t0\n"
        "    if el > 0:\n"
        "        q.put((n, el))\n"
        "q = multiprocessing.Queue()\n"
        "ps = [multiprocessing.Process(target=w, args=(q,)) for _ in range(W)]\n"
        "[p.start() for p in ps]\n"
        "res = [q.get() for _ in ps]\n"
        "[p.join() for p in ps]\n"
        "tr = sum(n * MB * 2 * 2**20 for n, _ in res)\n"
        "el = sum(el for _, el in res) / len(res) if res else 0\n"
        "print('RESULT', tr, el)\n"
    ) % (int(duration_s), max(1, int(workers)), max(1, int(mb)))
    return _py_run(script, duration_s, MEMSPEED_OUT)


def build_vram_cmd(duration_s: int, gpu_idx: int) -> str:
    """显存带宽实测：ctypes 直接调驱动里的 libcuda（主机跑 NVIDIA 驱动必然有），
    两块设备缓冲互拷到 deadline，RESULT 口径与内存测速一致（读+写）。零安装。"""
    script = (
        "import ctypes, sys, time\n"
        "try:\n"
        "    cu = ctypes.CDLL('libcuda.so.1')\n"
        "except OSError:\n"
        "    try:\n"
        "        cu = ctypes.CDLL('libcuda.so')\n"
        "    except OSError:\n"
        "        print('RESULT', 0, 1)\n"
        "        sys.exit(0)\n"
        "def sym(n):\n"
        "    return getattr(cu, n + '_v2', None) or getattr(cu, n, None)\n"
        "if cu.cuInit(0) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "dev = ctypes.c_int(0)\n"
        "ctx = ctypes.c_void_p(0)\n"
        "if sym('cuDeviceGet')(ctypes.byref(dev), %d) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "PRIMARY = cu.cuDevicePrimaryCtxRetain(ctypes.byref(ctx), dev) == 0\n"
        "if not PRIMARY and sym('cuCtxCreate')(ctypes.byref(ctx), 0, dev) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "cu.cuCtxSetCurrent(ctx)\n"
        "free = ctypes.c_size_t(0)\n"
        "tot = ctypes.c_size_t(0)\n"
        "sym('cuMemGetInfo')(ctypes.byref(free), ctypes.byref(tot))\n"
        "# 引擎常驻时空闲显存可能只剩几百 MB：新起非 primary context 驱动自己要\n"
        "# 200~300MB，会挤爆（tvai 实踩 free=257MB 时 RESULT 0 1）。primary ctx 复用\n"
        "# 引擎的分配池只预留一点余量，缓冲装不下再折半重试，宁小不崩引擎。\n"
        "# 下限 128MB/块：必须大于最大消费卡 L2（Blackwell 48~128MB），小缓冲全部\n"
        "# 命中 L2 会测出 >理论的假数（tvai 33MB 块实踩 990>896 GB/s）；装不下就\n"
        "# 诚实失败显示未测，建议空闲时再测。\n"
        "slack = (32 if PRIMARY else 320) * 2**20\n"
        "mb = max(128, min(512, int(max(0, int(free.value) - slack) * 3 // 10 // 2 // 2**20)))\n"
        "a = ctypes.c_void_p(0)\n"
        "b = ctypes.c_void_p(0)\n"
        "while True:\n"
        "    n = mb * 2**20\n"
        "    if sym('cuMemAlloc')(ctypes.byref(a), n) == 0 and sym('cuMemAlloc')(ctypes.byref(b), n) == 0:\n"
        "        break\n"
        "    mb //= 2\n"
        "    if mb < 128:\n"
        "        print('RESULT', 0, 1)\n"
        "        sys.exit(0)\n"
        "st = ctypes.c_void_p(0)\n"
        "cu.cuStreamCreate(ctypes.byref(st), 0)\n"
        "cp = sym('cuMemcpyDtoDAsync')\n"
        "end = time.time() + %d\n"
        "cnt = 0\n"
        "el = 0.0\n"
        "while time.time() < end:\n"
        "    t0 = time.perf_counter()\n"
        "    if cp(b, a, ctypes.c_size_t(n), st) != 0:\n"
        "        break\n"
        "    cu.cuStreamSynchronize(st)\n"
        "    dt = time.perf_counter() - t0\n"
        "    if dt > 0:\n"
        "        cnt += 1\n"
        "        el += dt\n"
        "tr = cnt * n * 2\n"
        "if tr > 0 and el > 0:\n"
        "    print('RESULT', tr, el)\n"
        "else:\n"
        "    print('RESULT', 0, 1)\n"
    ) % (int(gpu_idx), int(duration_s))
    return _py_run(script, duration_s, VRAM_OUT % int(gpu_idx or 0))


def build_gpu_calc_cmd(duration_s: int, gpu_idx: int) -> str:
    """GPU 算力压测：ctypes 调驱动自带 libcuda 的 Driver API，加载内联 PTX（手写
    FMA 循环 kernel）满并发发射，统计 GFLOPS。零安装、不依赖 torch/cuBLAS。
    kernel 的种子是运行时参数（pid 派生）——纯编译期常量的 FMA 链会被 ptxas
    常量折叠（5070 Ti 实测折叠后报 36 TFLOPS 假数），运行时种子防折叠。
    先校准一小批迭代估吞吐，再按 ~0.5s/批发射直到 deadline；RESULT <flops> <秒>。"""
    script = (
        "import ctypes, sys, time, os\n"
        "try:\n"
        "    cu = ctypes.CDLL('libcuda.so.1')\n"
        "except OSError:\n"
        "    try:\n"
        "        cu = ctypes.CDLL('libcuda.so')\n"
        "    except OSError:\n"
        "        print('RESULT', 0, 1)\n"
        "        sys.exit(0)\n"
        "def sym(n):\n"
        "    return getattr(cu, n + '_v2', None) or getattr(cu, n, None)\n"
        "if cu.cuInit(0) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "dev = ctypes.c_int(0)\n"
        "ctx = ctypes.c_void_p(0)\n"
        "if sym('cuDeviceGet')(ctypes.byref(dev), %d) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "if cu.cuDevicePrimaryCtxRetain(ctypes.byref(ctx), dev) != 0:\n"
        "    if sym('cuCtxCreate')(ctypes.byref(ctx), 0, dev) != 0:\n"
        "        print('RESULT', 0, 1)\n"
        "        sys.exit(0)\n"
        "cu.cuCtxSetCurrent(ctx)\n"
        "ptx = (\n"
        "    b'.version 6.0\\n'\n"
        "    b'.target sm_50\\n'\n"
        "    b'.address_size 64\\n'\n"
        "    b'.visible .entry lens_fma(.param .u64 pp, .param .u64 pl, .param .f32 ps)\\n'\n"
        "    b'{\\n'\n"
        "    b'  .reg .f32 %%f<7>;\\n'\n"
        "    b'  .reg .f32 %%e<6>;\\n'\n"
        "    b'  .reg .f32 %%a<6>;\\n'\n"
        "    b'  .reg .u64 %%rd<4>;\\n'\n"
        "    b'  .reg .pred %%p0;\\n'\n"
        "    b'  ld.param.u64 %%rd0, [pp];\\n'\n"
        "    b'  ld.param.u64 %%rd1, [pl];\\n'\n"
        "    b'  ld.param.f32 %%f0, [ps];\\n'\n"
        "    b'  mov.f32 %%f1, 0f3F800000;\\n'\n"
        "    b'  mov.f32 %%f2, 0f3A83126F;\\n'\n"
        "    b'  mov.f32 %%f3, 0f40000000;\\n'\n"
        "    b'  mov.f32 %%f4, 0f40800000;\\n'\n"
        "    b'  mov.f32 %%f5, 0f41000000;\\n'\n"
        "    b'  mul.rn.f32 %%e0, %%f0, %%f2;\\n'\n"
        "    b'  mul.rn.f32 %%e1, %%e0, %%f3;\\n'\n"
        "    b'  mul.rn.f32 %%e2, %%e0, %%f4;\\n'\n"
        "    b'  mul.rn.f32 %%e3, %%e0, %%f5;\\n'\n"
        "    b'  add.rn.f32 %%e4, %%e0, %%f1;\\n'\n"
        "    b'  add.rn.f32 %%e5, %%e1, %%f1;\\n'\n"
        "    b'  mov.f32 %%a0, %%f0;\\n'\n"
        "    b'  mov.f32 %%a1, %%f0;\\n'\n"
        "    b'  mov.f32 %%a2, %%f0;\\n'\n"
        "    b'  mov.f32 %%a3, %%f0;\\n'\n"
        "    b'  mov.f32 %%a4, %%f0;\\n'\n"
        "    b'  mov.f32 %%a5, %%f0;\\n'\n"
        "    b'  mov.u64 %%rd2, 0;\\n'\n"
        "    b'LOOP:\\n'\n"
        "    b'  fma.rn.f32 %%a0, %%a0, %%f1, %%e0;\\n'\n"
        "    b'  fma.rn.f32 %%a1, %%a1, %%f1, %%e1;\\n'\n"
        "    b'  fma.rn.f32 %%a2, %%a2, %%f1, %%e2;\\n'\n"
        "    b'  fma.rn.f32 %%a3, %%a3, %%f1, %%e3;\\n'\n"
        "    b'  fma.rn.f32 %%a4, %%a4, %%f1, %%e4;\\n'\n"
        "    b'  fma.rn.f32 %%a5, %%a5, %%f1, %%e5;\\n'\n"
        "    b'  add.u64 %%rd2, %%rd2, 1;\\n'\n"
        "    b'  setp.lt.u64 %%p0, %%rd2, %%rd1;\\n'\n"
        "    b'  @%%p0 bra LOOP;\\n'\n"
        "    b'  add.f32 %%f6, %%a0, %%a1;\\n'\n"
        "    b'  add.f32 %%f6, %%f6, %%a2;\\n'\n"
        "    b'  add.f32 %%f6, %%f6, %%a3;\\n'\n"
        "    b'  add.f32 %%f6, %%f6, %%a4;\\n'\n"
        "    b'  add.f32 %%f6, %%f6, %%a5;\\n'\n"
        "    b'  st.global.f32 [%%rd0], %%f6;\\n'\n"
        "    b'  exit;\\n'\n"
        "    b'}\\n'\n"
        ")\n"
        "mod = ctypes.c_void_p(0)\n"
        "if cu.cuModuleLoadData(ctypes.byref(mod), ptx) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "fn = ctypes.c_void_p(0)\n"
        "if cu.cuModuleGetFunction(ctypes.byref(fn), mod, b'lens_fma') != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "buf = ctypes.c_void_p(0)\n"
        "if sym('cuMemAlloc')(ctypes.byref(buf), 4) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "GRID, BLK = 640, 256\n"
        "TH = GRID * BLK\n"
        "lk = cu.cuLaunchKernel\n"
        "lk.argtypes = [ctypes.c_void_p] + [ctypes.c_uint] * 7 + [ctypes.c_void_p] * 3\n"
        "def run(it, seed):\n"
        "    p0 = ctypes.c_void_p(buf.value)\n"
        "    li = ctypes.c_ulonglong(it)\n"
        "    fs = ctypes.c_float(seed)\n"
        "    prm = (ctypes.c_void_p * 3)(ctypes.cast(ctypes.byref(p0), ctypes.c_void_p),\n"
        "                               ctypes.cast(ctypes.byref(li), ctypes.c_void_p),\n"
        "                               ctypes.cast(ctypes.byref(fs), ctypes.c_void_p))\n"
        "    return lk(fn, GRID, 1, 1, BLK, 1, 1, 0, None,\n"
        "              ctypes.cast(prm, ctypes.c_void_p), None)\n"
        "if run(50000, 0.31 + os.getpid() %% 97 * 0.01) != 0:\n"
        "    print('RESULT', 0, 1)\n"
        "    sys.exit(0)\n"
        "cu.cuCtxSynchronize()\n"
        "tc = time.perf_counter()\n"
        "run(50000, 0.5)\n"
        "cu.cuCtxSynchronize()\n"
        "tc = time.perf_counter() - tc\n"
        "fl1 = TH * 50000 * 12\n"
        "batch = max(1000, int(50000 * 0.5 / tc)) if tc > 0 else 50000\n"
        "end = time.time() + %d\n"
        "fl = 0\n"
        "el = 0.0\n"
        "b = 0\n"
        "while time.time() < end:\n"
        "    t0 = time.perf_counter()\n"
        "    if run(batch, 0.11 + (b %% 97) * 0.01) != 0:\n"
        "        break\n"
        "    cu.cuCtxSynchronize()\n"
        "    dt = time.perf_counter() - t0\n"
        "    fl += TH * batch * 12\n"
        "    el += dt\n"
        "    b += 1\n"
        "if fl > 0 and el > 0:\n"
        "    print('RESULT', fl, el)\n"
        "else:\n"
        "    print('RESULT', 0, 1)\n"
    ) % (int(gpu_idx), max(2, int(duration_s) - 1))
    return _py_run(script, duration_s, GPUCALC_OUT % int(gpu_idx))


def parse_mem_speed(out: str) -> Optional[Dict]:
    """解析 `RESULT <流量字节> <秒>` → {gbps}。空/畸形返回 None（不编数）。"""
    for line in (out or "").splitlines():
        p = line.split()
        if len(p) == 3 and p[0] == "RESULT":
            try:
                tr, el = float(p[1]), float(p[2])
            except ValueError:
                return None
            if tr > 0 and el > 0:
                return {"gbps": round(tr / el / 1e9, 1)}
            return None
    return None


def parse_gpu_calc(out: str) -> Optional[Dict]:
    """解析 `RESULT <flops> <秒>` → {gflops}。空/畸形返回 None（不编数）。"""
    for line in (out or "").splitlines():
        p = line.split()
        if len(p) == 3 and p[0] == "RESULT":
            try:
                fl, el = float(p[1]), float(p[2])
            except ValueError:
                return None
            if fl > 0 and el > 0:
                return {"gflops": round(fl / el / 1e9, 1)}
            return None
    return None


PROBE_CMD = "command -v python3 >/dev/null 2>&1 && echo yes"


def _mem_plan(available_mb: Optional[float]) -> int:
    """内存测速缓冲总预算 GB（源+目标合计），夹在 [MEM_MIN_GB, MEM_CAP_GB]。"""
    base = available_mb or 4096
    return max(MEM_MIN_GB, min(MEM_CAP_GB, int(base * MEM_FRAC / 1024)))


async def available(mon, force: bool = False) -> bool:
    """主机上有没有 python3（结果缓存 5 分钟，UI 轮询不会打爆 SSH）。"""
    mid = mon.cfg.id
    hit = _available_cache.get(mid)
    if not force and hit and time.time() - hit[0] < 300:
        return hit[1]
    out = await mon.ssh_poller.ssh.exec_command(PROBE_CMD, timeout=10)
    first = out.splitlines()[0] if out else ""
    ok = first.strip() == "yes"
    _available_cache[mid] = (time.time(), ok)
    return ok


def _validate_duration(d: Optional[int]) -> int:
    d = int(d or 0)
    if d < MIN_DURATION_S or d > MAX_DURATION_S:
        raise StressError(400, "压测时长需在 %d-%d 秒之间" % (MIN_DURATION_S, MAX_DURATION_S))
    return d


def _key(mid: str, gpu: Optional[int] = None) -> str:
    """会话槽：GPU 类按卡独占（两卡可同时跑，一张卡的运行态不广播到另一张——
    用户实报：vram 在 GPU0 跑，GPU1 卡上也同步出倒计时）；cpu/memspeed 仍是每主机一槽。"""
    return mid if gpu is None else "%s#g%d" % (mid, gpu)


def _out_file(kind: Optional[str], gpu: int = 0) -> str:
    if kind == "vram":
        return VRAM_OUT % gpu
    if kind == "gpucalc":
        return GPUCALC_OUT % gpu
    return MEMSPEED_OUT


def _harvest_cmd(out_file: str) -> str:
    # 只 cat 不裸 rm：结果文件从进程启动就存在（重定向），RESULT 行要等 worker join
    # 完才写——空文件时 rm 会把还挂着的 fd 一起删掉，结果永远丢（2080ai 实测踩中：
    # join 慢，end 后 2~3s 的轮询 cat 到空 + rm）。见有 RESULT 才删，空文件留着下轮再收。
    return ('c=$(cat %s 2>/dev/null); printf "%%s\\n" "$c"; '
            'case "$c" in *RESULT*) rm -f %s;; esac' % (out_file, out_file))


def _session(mon, gpu: Optional[int] = None) -> Optional[Dict]:
    key = _key(mon.cfg.id, gpu)
    s = sessions.get(key)
    if s and time.time() > s["end"] + STALE_SESSION_S:
        sessions.pop(key, None)
        return None
    return s


def _result_path(kind: str, mid: str, gpu: Optional[int] = None) -> str:
    if kind == "vram":
        return os.path.join(_VRAM_RESULT_DIR, "%s-g%d.json" % (mid, int(gpu or 0)))
    if kind == "gpucalc":
        return os.path.join(_CALC_RESULT_DIR, "%s-g%d.json" % (mid, int(gpu or 0)))
    return os.path.join(_RESULT_DIR, mid + ".json")


def last_result(mid: str, kind: str = "mem", gpu: Optional[int] = None) -> Optional[Dict]:
    """上次测速结果（磁盘持久，面板重启不丢）。"""
    try:
        with open(_result_path(kind, mid, gpu), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def attach_results(mid: str, hm: Dict) -> Dict:
    """把持久化测速结果挂进指标块：mem.speed_test + gpus[i].speed_test。

    REST overview 与 monitor 快照（WS 推送）都调它——否则 WS 每秒重建的
    host_metrics 会把 REST 注入的字段冲掉。幂等。真实形状 host_metrics.gpus
    是列表；兼容测试桩的平铺 gpu.gpus 形状。"""
    if not isinstance(hm, dict):
        return hm
    lr = last_result(mid)
    if lr and isinstance(hm.get("mem"), dict):
        hm["mem"]["speed_test"] = lr
    gpus = hm.get("gpus")
    if not isinstance(gpus, list) and isinstance(hm.get("gpu"), dict):
        gpus = hm["gpu"].get("gpus")
    for gg in (gpus or []):
        if isinstance(gg, dict):
            r = last_result(mid, kind="vram", gpu=gg.get("index"))
            if r:
                gg["speed_test"] = r
            r2 = last_result(mid, kind="gpucalc", gpu=gg.get("index"))
            if r2:
                gg["calc_test"] = r2
    return hm


def _save_result(kind: str, mid: str, sess: Dict, result: Dict) -> None:
    data = dict(result)
    data.update({"at": int(sess["started"]),
                 "duration": sess["duration"], "workers": sess.get("workers"),
                 "mb": sess.get("mb"), "summary": sess.get("summary")})
    try:
        path = _result_path(kind, mid, sess.get("gpu"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass  # 存不下来只影响「上次结果」展示，不影响测速本身


def status(mon, gpu: Optional[int] = None) -> Optional[Dict]:
    """当前会话（含剩余时间，UI 倒计时用）；无会话/已过期返回 None。
    gpu 非 None → 查该卡的 GPU 类会话槽；None → 查主机槽（cpu/memspeed）。"""
    s = _session(mon, gpu)
    if not s:
        return None
    now = time.time()
    s = dict(s)
    s["running"] = now < s["end"]
    s["remaining_s"] = max(0, int(s["end"] - now))
    return s


async def status_async(mon, gpu: Optional[int] = None) -> Optional[Dict]:
    """status + 测速结束后回收结果文件（读后即删；晚到的结果下次轮询补收）。"""
    s = status(mon, gpu)
    # "result" in s 而不是 s.get("result")：None 也是哨兵（已确认无结果，别再 cat）
    if not s or s.get("kind") not in ("memspeed", "vram", "gpucalc") or s["running"] or "result" in s:
        return s
    key = _key(mon.cfg.id, gpu)
    out_file = _out_file(s.get("kind"), s.get("gpu") or 0)
    out = await mon.ssh_poller.ssh.exec_command(_harvest_cmd(out_file), timeout=10)
    r = (parse_gpu_calc(out or "") if s.get("kind") == "gpucalc"
         else parse_mem_speed(out or ""))
    live = sessions.get(key)
    if r and live:
        live["result"] = r
        _save_result(live.get("kind", "memspeed"), mon.cfg.id, live, r)
    elif not r and live and time.time() > live["end"] + RESULT_LATE_S:
        live["result"] = None      # 超时没结果（被杀/无输出）：不再反复 cat
    if r:
        s["result"] = r
    return s


async def start(mon, kind: str, duration_s: int, gpu: int = 0) -> Dict:
    if kind not in ("cpu", "memspeed", "vram", "gpucalc"):
        raise StressError(400, "kind 必须是 cpu / memspeed / vram / gpucalc")
    ssh = mon.ssh_poller.ssh
    gi = int(gpu or 0) if kind in GPU_KINDS else None
    key = _key(mon.cfg.id, gi)
    s = _session(mon, gi)
    if s:
        # 只有「还没到点」的会话才占坑；到点后 timeout 已杀进程，直接回收腾位。
        # 曾按存在即 409：跑完不点「停止」就永远开不了第二次（用户实报 bug）。
        if time.time() <= s["end"] + 3:
            raise StressError(409, ("该卡已有压测/测速在进行中，先停止再开新的"
                                    if gi is not None else
                                    "该主机已有压测/测速在进行中，先停止再开新的"))
        if s.get("kind") in ("memspeed", "vram", "gpucalc") and "result" not in s:
            try:  # 上一轮结果还没回收：先捡走再腾位，不丢（同样只认 RESULT 才删）
                out = await ssh.exec_command(
                    _harvest_cmd(_out_file(s.get("kind"), s.get("gpu") or 0)), timeout=10)
                r = (parse_gpu_calc(out or "") if s.get("kind") == "gpucalc"
                     else parse_mem_speed(out or ""))
                if r:
                    _save_result(s.get("kind"), mon.cfg.id, s, r)
            except Exception:
                pass
        sessions.pop(key, None)
    if not await available(mon):
        raise StressError(503, "主机上没有 python3，无法运行")
    d = _validate_duration(duration_s)
    extra: Dict = {}

    if kind == "cpu":
        threads = int(mon.ssh_poller.metrics.get("cpu", {}).get("cores") or 0) or 4
        cmd = build_cpu_cmd(d, threads)
        summary = "CPU ×%d 核" % threads
    elif kind in ("vram", "gpucalc"):
        gi = int(gpu or 0)
        if kind == "vram":
            cmd = build_vram_cmd(d, gi)
            summary = "显存测速 GPU%d D2D copy" % gi
        else:
            cmd = build_gpu_calc_cmd(d, gi)
            summary = "GPU 算力压测 GPU%d FMA 满载" % gi
        extra = {"gpu": gi}
    else:
        avail_mb = mon.ssh_poller.metrics.get("mem", {}).get("available_mb")
        cores = int(mon.ssh_poller.metrics.get("cpu", {}).get("cores") or 0) or 4
        workers = max(1, min(cores, MS_MAX_WORKERS))
        mb = max(MS_MIN_MB, min(MS_MAX_MB, _mem_plan(avail_mb) * 1024 // (2 * workers)))
        cmd = build_mem_speed_cmd(d, workers, mb)
        summary = "内存测速 %d 并发 × %d MB copy" % (workers, mb)
        extra = {"workers": workers, "mb": mb}

    out = await ssh.exec_command(cmd, timeout=15)
    pid = None
    if out:
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                pid = int(line)
                break
    if not pid:
        raise StressError(500, "进程启动失败（未拿到 PID）")
    sessions[key] = {
        "kind": kind, "pid": pid, "started": time.time(),
        "duration": d, "end": time.time() + d, "summary": summary, **extra,
    }
    return {"kind": kind, "pid": pid, "duration": d, "summary": summary}


async def stop(mon, gpu: Optional[int] = None) -> Dict:
    s = _session(mon, gpu)
    if not s:
        raise StressError(404, "没有进行中的压测")
    pid = s["pid"]
    # setsid 后 PID 即组长：按进程组杀，连带 multiprocessing 的 worker 子进程
    await mon.ssh_poller.ssh.exec_command(
        "kill -- -%d 2>/dev/null; kill %d 2>/dev/null; true" % (pid, pid), timeout=10)
    sessions.pop(_key(mon.cfg.id, gpu), None)
    return {"stopped": pid}
