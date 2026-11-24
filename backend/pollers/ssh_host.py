"""SSH 只读采集器（SshPoller）。

- 每 2s 一条批量只读命令（一次网络往返），解析 GPU/CPU/内存/磁盘/网络/进程/服务/模型。
- 静态信息（hostname/内核/OS/CPU 型号/核数）首次连接采集一次。
- 差分指标（CPU/进程 CPU/磁盘/网络速率）由 DiffEngine 基于连续两次采样计算。
- 全部只读，不修改被监控主机任何配置。兼容 Python 3.9。
"""
import asyncio
import logging
import re
import shlex
import time
from typing import Optional, Dict, Any, List, Tuple

from ..config import HostConfig
from ..diff import DiffEngine
from ..events import EventDetector
from ..store import RingBuffer
from .ssh_conn import SshConnection

log = logging.getLogger("llmlens.sshpoller")

# ---------------------------------------------------------------------------
# 批量命令模板（占位符：{engine_port} {process_name_q} {process_cmdline_q} {systemd_unit_q} {df_mounts}）
# *_q 占位符的值由 shlex.quote 生成（自带引号），因此空值判断写作 [ -n {xxx_q} ] 才正确。
# 进程身份以 {engine_port} 为准（谁监听端口谁是引擎），后三个占位符只作兜底。
# ---------------------------------------------------------------------------

BATCH_CMD = r"""
# shell 防炸声明：zsh 对未引号 `=x` 做 equals 展开、对无匹配 glob(nomatch) 直接
# 中断整个脚本（dev.lan zsh 实踩两处：未引号段标记全蒸发、hwmon glob 截断后段）。
# bash/dash 里 setopt 不存在，`|| :` 吸收报错无副作用。
setopt NULL_GLOB NO_EQUALS NO_NOMATCH 2>/dev/null || :
echo '==GPU=='
nvidia-smi --query-gpu=index,name,driver_version,memory.total,memory.used,memory.free,utilization.gpu,utilization.memory,temperature.gpu,power.draw,power.limit,fan.speed,clocks.current.graphics,clocks.current.memory,pcie.link.gen.current,pcie.link.width.current,pstate,temperature.memory,ecc.errors.corrected.volatile.total,ecc.errors.uncorrected.volatile.total,clocks_throttle_reasons.active,clocks.max.memory --format=csv,noheader,nounits 2>/dev/null; echo EXIT:$?
echo '==APPS=='
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader,nounits 2>/dev/null
echo '==STAT=='
cat /proc/stat
echo '==CPUFREQ=='
# 带标签两行：CUR=全核当前最高频率 MHz，MAX=boost 上限 MHz（kHz→MHz）。
# 旧实现只在 STATIC_CMD 读 core 0 一次：core 0 空闲时「主频」永久冻在 800MHz 的
# 开机快照上，机器满载也不动 —— 用户报障的根因。arm64/部分 VM 无 cpu MHz 时 CUR
# 为空、无 cpufreq sysfs 时 MAX 为空，带标签解析不会把 MAX 误当 CUR。
echo "CUR $(grep 'cpu MHz' /proc/cpuinfo 2>/dev/null | awk '{{print $4}}' | sort -n | tail -1)"
echo "MAX $(awk '{{printf "%d", $1/1000}}' /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq 2>/dev/null)"
# CORES=逐核 scaling_cur_freq（MHz，空格分隔，cpu0..N 序）。无 cpufreq sysfs
# （容器/部分 VM）时行为空。while -e 探测而非 glob：避免 nomatch 依赖 NULL_GLOB。
echo "CORES $(i=0; while [ -e /sys/devices/system/cpu/cpu$i/cpufreq/scaling_cur_freq ]; do printf '%d ' $(( $(cat /sys/devices/system/cpu/cpu$i/cpufreq/scaling_cur_freq 2>/dev/null || echo 0) / 1000 )); i=$((i+1)); done)"
echo '==CPUTEMP=='
# coretemp（Intel）/k10temp·zenpower（AMD）传感器（label|milli°C）；package 温度由后端从 label 里挑
for h in /sys/class/hwmon/hwmon*; do
  case "$(cat $h/name 2>/dev/null)" in coretemp|k10temp|zenpower) ;; *) continue;; esac
  for f in $h/temp*_label; do
    l=$(cat "$f" 2>/dev/null) || continue
    v=$(cat "${{f%_label}}_input" 2>/dev/null) || continue
    [ -n "$v" ] && echo "$l|$v"
  done
done
echo '==CPUVOLT=='
# CPU/主板电压传感器（hwmon in*_input，单位 mV）：消费级主板的 coretemp 通常不暴露
# Vcore（tvai/2080ai 实测无），SuperIO（it87/nct6775 等）有的话能读到；取不到即空段
for h in /sys/class/hwmon/hwmon*/; do
  n=$(cat $h/name 2>/dev/null)
  case "$n" in coretemp|k10temp|it87*|nct6775*|f71882fg*|w83*|adm1*)
    for i in $h/in*_input; do [ -e "$i" ] && echo "$n $(basename "$i") $(cat "$i")"; done;;
  esac
done
echo '==RAPL=='
# powercap 全部能量域逐行输出 `D <dev> <energy_uj> <range_uj>`（µJ，后端差分算 W）。
# intel-rapl:N 是 package 域，:N:M 是其子域（cores/dram）。部分 Xeon 固件 package
# 计数器冻结（40 核满载仍读 0~1W），子域未必有、package 未必活——采全部域，
# 后端按物理下限择优判真伪，宁显示「—」不给假数。
for d in /sys/class/powercap/intel-rapl:[0-9]*/; do
  e=$(cat "${{d}}energy_uj" 2>/dev/null)
  [ -n "$e" ] && echo "D $(basename $d) $e $(cat ${{d}}max_energy_range_uj 2>/dev/null)"
done
echo "LIMIT $(cat /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw 2>/dev/null)"
echo '==CPUIDLE=='
# cpu0 的 cpuidle 状态逐行 `S <name> <latency_us> <time_us 累计驻留>`。
# 后端对 time_us 差分：latency≥10ms 档（C6 级及更深）驻留占比 = Δµs / 墙钟µs。
# 容器（LXC）看不到 cpuidle → 段空，前端不显示该行。
for s in /sys/devices/system/cpu/cpu0/cpuidle/state*/; do
  n=$(cat ${{s}}name 2>/dev/null)
  [ -n "$n" ] && echo "S $n $(cat ${{s}}latency 2>/dev/null) $(cat ${{s}}time 2>/dev/null)"
done
echo '==BW=='
# 内存带宽：IMC 硬件计数器 1s 窗口（每主机一条命令，通道占用不变；ssh 周期 2s，1s 是预算让步）。
# {bw_cmd} 由后端按平台探测生成（server=uncore_imc/cas_count_read 已带 MiB 缩放；
# 客户端=uncore_imc_N/unc_m_cas_count_rd 裸 CAS×64B）；不支持则空段。
{bw_cmd}
echo '==PSS=='
# 内存占用前 10 进程的 Pss（共享按比例去重的真实物理足迹；smaps_rollup 内核自带免装）
ps -eo pid=,rss= --sort=-rss --no-headers 2>/dev/null | head -10 | while read p r; do printf '%s %s ' "$p" "$r"; awk '/^Pss:/{{s+=$2}}END{{print s+0}}' /proc/$p/smaps_rollup 2>/dev/null || echo 0; done
echo '==MEM=='
grep -E '^(MemTotal|MemFree|MemAvailable|Buffers|^Cached|SwapTotal|SwapFree)' /proc/meminfo
echo '==LOAD=='
cat /proc/loadavg
echo '==UPTIME=='
cat /proc/uptime
echo '==NET=='
cat /proc/net/dev
echo '==NETINFO=='
# 每网卡静态+状态：name|operstate|speed|mtu|mac|driver|pci + IPv4（down 卡读 speed 会报错，重定向吞掉）
# driver/pci 走 /sys symlink（不依赖 ethtool）：虚拟口（vmbr0 等）无 device 目录 → 空
for f in /sys/class/net/*; do n=${{f##*/}}; [ "$n" = lo ] && continue; echo "$n|$(cat $f/operstate 2>/dev/null)|$(cat $f/speed 2>/dev/null)|$(cat $f/mtu 2>/dev/null)|$(cat $f/address 2>/dev/null)|$(basename $(readlink $f/device/driver 2>/dev/null) 2>/dev/null)|$(basename $(readlink $f/device 2>/dev/null) 2>/dev/null)"; done
ip -o -4 addr show 2>/dev/null | awk '{{print "IP|" $2 "|" $4}}'
echo '==DISKIO=='
awk '$3 ~ /^(sd|vd|nvme)/ && $3 !~ /p[0-9]+$/ && $3 !~ /^[sv]d[a-z]+[0-9]+$/ {{print}}' /proc/diskstats
echo '==BLKINFO=='
# 每块盘/分区身份：型号/容量(512e)/是否机械。/sys/block 只有整盘，/sys/class/block 才含分区——
# 分区容量是「未分区 vs 已分区未纳入」的账本依据（loop/zram/dm 除外）
for d in /sys/class/block/*; do n=${{d##*/}}; case "$n" in loop*|zram*|dm-*) continue;; esac; m=$(cat $d/device/model 2>/dev/null); s=$(cat $d/size 2>/dev/null); r=$(cat $d/queue/rotational 2>/dev/null); echo "$n|$m|$s|$r"; done
echo '==DF=='
df -B1 --output=source,target,fstype,size,used,avail,pcent,ipcent {df_mounts} 2>/dev/null
echo '==MOUNTS=='
# 挂载项（ro/relatime/zfs compress 等）：device mountpoint fstype options …
cat /proc/mounts 2>/dev/null
echo '==LVM=='
# LVM 归属+空间账：PV→VG + PV 容量/空闲 extent（字节）。/dev/mapper/<vg>-<lv> 经 VG 反查母盘，
# 才能把「已用/可用」归到物理盘行；VG 跨多 PV 时不归属（不编）
pvs --nosuffix --units=b --noheadings -o pv_name,vg_name,pv_size,pv_free 2>/dev/null
echo '==PROC=='
# 进程身份以端口为准：谁监听引擎端口，谁就是引擎进程。
# 表单里手填的进程名/命令行只作兜底（端口反查失败、或引擎不监听本机时才用）。
PID=""
PSRC=""
PORT="{engine_port}"
if [ -n "$PORT" ] && [ "$PORT" != "0" ]; then
  PID=$(ss -ltnp "sport = :$PORT" 2>/dev/null | grep -o 'pid=[0-9]*' | head -n 1 | cut -d= -f2)
  if [ -z "$PID" ]; then
    # 老系统没装 ss、或 ss 不吐 pid：取 LISTEN 行的 socket inode，再反查 /proc/*/fd
    # （成本较高，仅在 ss 不可用时走）
    HEX=$(printf '%04X' "$PORT" 2>/dev/null)
    INO=$(awk -v h=":$HEX" '$2 ~ h && $4 == "0A" {{ print $10; exit }}' /proc/net/tcp /proc/net/tcp6 2>/dev/null)
    if [ -n "$INO" ]; then
      for d in /proc/[0-9]*; do
        for f in "$d"/fd/*; do
          [ "$(readlink "$f" 2>/dev/null)" = "socket:[$INO]" ] && PID=${{d##*/}} && break
        done
        [ -n "$PID" ] && break
      done
    fi
  fi
  [ -n "$PID" ] && PSRC=port
fi
if [ -z "$PID" ] && [ -n {process_name_q} ]; then
  PID=$(pgrep -x {process_name_q} | head -1)
  [ -n "$PID" ] && PSRC=name
fi
if [ -z "$PID" ] && [ -n {process_cmdline_q} ]; then
  # comm 对不上时（如 sglang 主进程是 python3）按 cmdline 固定串匹配。
  # 跳过含 ==PROC== 的条目：本脚本自身经 sh -c 执行，其 cmdline 含整段脚本文本会自匹配
  for d in /proc/[0-9]*; do
    cl=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null)
    [ -n "$cl" ] || continue
    case "$cl" in *==PROC==*) continue ;; esac
    case "$cl" in *{process_cmdline_q}*) PID=${{d##*/}}; PSRC=cmdline; break ;; esac
  done
fi
if [ -z "$PID" ] && [ -n {process_name_q} ]; then
  # comm 被内核截断到 15 字符：长进程名回退 cmdline argv[0] basename 匹配
  # （不用 basename 命令：argv[0] 可能以 - 开头[如 -zsh]会被当选项解析）
  for d in /proc/[0-9]*; do
    a0=$(tr '\0' '\n' < "$d/cmdline" 2>/dev/null | head -n 1)
    [ -n "$a0" ] || continue
    case "$a0" in */*) a0=${{a0##*/}} ;; esac
    [ "$a0" = {process_name_q} ] && PID=${{d##*/}} && PSRC=argv0 && break
  done
fi
if [ -n "$PID" ]; then
  echo P:$PID
  awk '{{print $14, $15, $23}}' /proc/$PID/stat 2>/dev/null
  grep -E '^(VmRSS|VmSize|Threads)' /proc/$PID/status 2>/dev/null
  ps -o pcpu=,pmem=,etime= -p $PID 2>/dev/null
  tr '\0' ' ' < /proc/$PID/cmdline 2>/dev/null; echo
fi
echo '==PS=='
ps -eo pid,comm,pcpu,pmem,rss --no-headers 2>/dev/null
echo '==PSTICKS=='
awk 'FNR==1 {{ n=split(FILENAME, p, "/"); pid=p[n-1]; i=index($0, ") "); if (i > 0) {{ s=substr($0, i+2); m=split(s, a, " "); if (m >= 13) print pid, a[12], a[13] }} }}' /proc/[0-9]*/stat 2>/dev/null
echo '==PROCS=='
ls /proc 2>/dev/null | grep -c '^[0-9]'
echo '==PIDMETA=='
# 进程身份的来历：comm / argv[0] / cgroup 里真正归属的 systemd 单元。
# 单元名不靠表单猜：/proc/<pid>/cgroup 写什么就是什么；表单填了则以表单为准。
SVC={systemd_unit_q}
CG=""
EXE=""
EB=""
MOD=""
if [ -n "$PID" ]; then
  echo "PID:$PID"
  cat /proc/$PID/comm 2>/dev/null
  tr '\0' '\n' < /proc/$PID/cmdline 2>/dev/null | head -n 1
  CG=$(grep -m1 -e '/system.slice/' -e '/system\.scope/' /proc/$PID/cgroup 2>/dev/null)
  # /proc/<pid>/exe 是内核记的绝对路径：argv[0] 可以是相对/被改写，这个不会。
  # 新建服务向导要往 ExecStart 填绝对路径，只有这个可靠。
  EXE=$(readlink /proc/$PID/exe 2>/dev/null || true)
  # 引擎自证的两条 cmdline 线索（basalt 的 python 壳、sglang/vllm 的 python -m 壳）：
  # 完整 cmdline 可能带 --api-key，绝不整条回传，只在远端抠出要用的那个 token。
  EB=$(tr '\0' '\n' < /proc/$PID/cmdline 2>/dev/null | grep -A1 -x -- '--engine-bin' | head -n 2 | tail -n 1 | sed 's#.*/##')
  MOD=$(tr '\0' '\n' < /proc/$PID/cmdline 2>/dev/null | grep -A1 -x -- '-m' | head -n 2 | tail -n 1)
fi
if [ -z "$SVC" ]; then
  SVC=${{CG##*/}}
fi
printf 'EXE:%s\n' "$EXE"
printf 'EB:%s\n' "$EB"
printf 'MOD:%s\n' "$MOD"
printf 'CG:%s\n' "$CG"
printf 'SVC:%s\n' "$SVC"
printf 'PSRC:%s\n' "$PSRC"
echo '==SERVICE=='
if [ -n "$SVC" ]; then
  printf 'Unit=%s\n' "$SVC"
  systemctl show "$SVC" -p Description,ActiveState,SubState,ExecMainStartTimestamp,CPUUsageNSec,MemoryCurrent,MemoryPeak,NTasks 2>/dev/null
fi
echo '==ALLSERVICES=='
# 全部服务状态（单次 list-units，供 /api/services/state 复用，零额外 SSH）：unit=ActiveState=SubState
systemctl list-units --type=service --all --no-legend --no-pager --full 2>/dev/null | awk 'NF>=4 {{print $1"="$3"="$4}}'
echo '==MODELS=='
if [ -n "$PID" ]; then
  tr '\0' '\n' < /proc/$PID/cmdline 2>/dev/null | awk 'p=="--model"||p=="-m"||p=="--mmproj"{{print; p=""; next}}{{p=$0}}' | xargs -r -d '\n' ls -l 2>/dev/null
fi
echo '==WHO=='
who 2>/dev/null
echo '==END=='
"""

STATIC_CMD = r"""
# shell 防炸声明：zsh 对未引号 `=x` 做 equals 展开、对无匹配 glob(nomatch) 直接
# 中断整个脚本（dev.lan zsh 实踩两处：未引号段标记全蒸发、hwmon glob 截断后段）。
# bash/dash 里 setopt 不存在，`|| :` 吸收报错无副作用。
setopt NULL_GLOB NO_EQUALS NO_NOMATCH 2>/dev/null || :
echo '==HOSTNAME=='
hostname
echo '==KERNEL=='
uname -r
echo '==OS=='
. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME"
echo '==CPUMODEL=='
grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | sed 's/^ *//'
echo '==CORES=='
grep -c '^processor' /proc/cpuinfo
echo '==MHZ=='
grep -m1 'cpu MHz' /proc/cpuinfo | awk '{print $4}'
echo '==MICROCODE=='
# 微码修订：lscpu 在不少发行版不打印这行，/proc/cpuinfo 恒有（root 亦无权限问题）
grep -m1 -w microcode /proc/cpuinfo | awk '{print $3}'
echo '==CUDA=='
# CUDA 版本静态（驱动不升级不变）：一次性采集，避免每 2s 渲染整张 nvidia-smi 表
nvidia-smi 2>/dev/null | sed -n 3p
echo '==MEMDMID=='
# 内存条明细（dmidecode，root 才能读完整 SMBIOS）：S<槽位号>|字段: 值
# 全部槽位保留（含 Size: No Module Installed 空槽）：卡片按「槽位全展示、空槽
# 只标未插」呈现内存拓扑；型号/编号/位宽用于展示
dmidecode -t memory 2>/dev/null | awk '
/^Memory Device/ { s++; next }
/^[ \t]+(Size|Type|Speed|Manufacturer|Locator|Form Factor|Part Number|Serial Number|Data Width|Configured Memory (Clock )?Speed):/ && s {
  f = $0; sub(/[ \t]+$/, "", f); sub(/^[ \t]+/, "", f);
  print "S" s "|" f
}'
echo '==BOOTID=='
# 内核启动标识（每次开机必变）：变化 = 对端重启过（含 WOL 唤醒、挂起后的下次开机）。
# 事件触发缓存失效的依据（services_cache 等），2026-11-18 用户实报「重启了还是旧数据」。
cat /proc/sys/kernel/random/boot_id 2>/dev/null
echo '==LSCPU=='
# CPU 静态明细（lscpu，util-linux 自带零安装）：家族/型号/步进/微码/缓存/
# 拓扑/指令集/虚拟化——CPU-Z「规格」页的关键项。LC_ALL=C 锁英文键名；
# 只取所需行（Flags 一行全回传，Python 侧蒸馏成标签，metrics 不存原始串）。
LC_ALL=C lscpu 2>/dev/null | grep -E '^(Architecture|Vendor ID|CPU family|Model:|Stepping|Microcode|Thread\(s\)|Core\(s\)|Socket\(s\)|L1d|L1i|L2 cache|L3 cache|Flags|Virtualization)'
echo '==END=='
"""


def _f(x, default=None):
    """安全转 float。"""
    try:
        return float(x)
    except (ValueError, TypeError):
        return default


def _i(x, default=None):
    """安全转 int。"""
    try:
        return int(float(x))
    except (ValueError, TypeError):
        return default


# ---------------------------------------------------------------------------
# 分段解析
# ---------------------------------------------------------------------------

def split_sections(output: str) -> Dict[str, str]:
    """把 ==SECTION== 分隔的输出切成 {section: content}。"""
    sections: Dict[str, str] = {}
    current = None
    buf: List[str] = []
    for line in output.splitlines():
        s = line.strip()
        if s.startswith("==") and s.endswith("==") and len(s) > 4:
            if current is not None:
                sections[current] = "\n".join(buf).strip("\n")
            current = s[2:-2]
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip("\n")
    return sections


def _parse_throttle(raw) -> int:
    """clocks_throttle_reasons.active：'Not Active'/十进制/0x 十六进制 → 位掩码 int（0=无降频）。"""
    s = (raw or "").strip()
    if not s or s.upper().startswith("NOT"):
        return 0
    try:
        return int(s, 16) if s.lower().startswith("0x") else int(s)
    except ValueError:
        return 0


RE_SMI_CUDA = re.compile(r"CUDA Version:?\s*(\d+\.\d+)")


def parse_smi_cuda(section: str) -> Optional[str]:
    """nvidia-smi 表头行（第 3 行）→ CUDA 版本（如 '13.0'），无匹配 None。

    cuda_version 查询字段部分驱动不支持（580.x 报 not a valid field，整条查询失败），
    改从表头行解析。
    """
    m = RE_SMI_CUDA.search(section or "")
    return m.group(1) if m else None


# 显存位宽（bit）按公开规格查表；表外型号理论带宽显示「—」，不猜。
# 匹配顺序：带后缀的变体必须排在其基础型号之前（"2080 ti" 先于 "2080"）。
_GPU_BUS_BITS = (
    ("3090", 384), ("3080 ti", 384), ("3080", 320), ("3070 ti", 256), ("3070", 256),
    ("3060 ti", 256), ("3060", 192), ("3050", 128),
    ("5090", 512), ("5080", 256), ("5070 ti", 256), ("5070", 192),
    ("5060 ti", 128), ("5060", 128), ("5050", 128),
    ("4090", 384), ("4080 super", 256), ("4080", 256), ("4070 ti super", 192),
    ("4070 ti", 192), ("4070 super", 192), ("4070", 192), ("4060 ti", 128), ("4060", 128),
    ("2080 ti", 352), ("2080 super", 256), ("2080", 320), ("2070 super", 256),
    ("2070", 256), ("2060 super", 256), ("2060", 192),
    ("1080 ti", 352), ("1080", 256), ("1070", 256),
)

# 内存条 SPD 额定档查表（curated，自家已知型号）。存在的原因：部分消费级 BIOS 把
# SMBIOS "Speed" 字段写成 Configured 值（tvai HMAA4GU6AFR8N 额定 2666，Speed 和
# Configured 都报 2533），SPD 直读又被 DDR4 MR0 hub 分页挡住（sysfs eeprom 读出
# 字节与 JEDEC 对不上，实测弃路）。额定档按购买规格钉死（BOSS 自述 + SK hynix
# 公开规格同族 PC4-21300 档）；表外型号不猜——额定列退回 SMBIOS Speed 原值。
_DIMM_RATED_MTPS = {
    "HMAA4GU6AFR8N": 2666,  # SK hynix 32GB DDR4 UDIMM（tvai 在插）
}

# 物理槽位总数查表（同 _DIMM_RATED_MTPS 性质：BIOS 撒谎时的 curated 兜底）。
# 2080ai：dmidecode 报 4 array × 6 devices=24、空槽全是无名 "NO DIMM" 幽灵记录——
# BOSS 实测物理 8 槽（E5 v4 四通道 ×2），20 条空槽记录是 BIOS 编造，不能拿来计数。
# 命中型号 → 空槽数 = 8 - 实插，不取记录差。
_DIMM_SLOTS_TOTAL = {
    "M392B4G70BEB-YH9": 8,  # X99 魔改卡（DDR3L 4Rx4 LRDIMM），物理 8 槽
}


def _gpu_bus_bits(name: str) -> Optional[int]:
    n = (name or "").lower()
    for key, bits in _GPU_BUS_BITS:
        if key in n:
            return bits
    return None


def parse_gpu(section: str) -> List[Dict[str, Any]]:
    gpus = []
    for line in section.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 21:
            continue
        fan = _f(parts[11])
        gpus.append({
            "index": _i(parts[0], 0),
            "name": parts[1],
            "driver": parts[2],
            "mem_total_mb": _i(parts[3]),
            "mem_used_mb": _i(parts[4]),
            "mem_free_mb": _i(parts[5]),
            "util_pct": _f(parts[6], 0.0),
            "mem_util_pct": _f(parts[7], 0.0),
            "temp_c": _f(parts[8]),
            "power_w": _f(parts[9]),
            "power_limit_w": _f(parts[10]),
            "fan_pct": None if (fan is None or fan < 0) else fan,
            "clock_mhz": _i(parts[12]),
            "mem_clock_mhz": _i(parts[13]),
            "pcie_gen": _i(parts[14]),
            "pcie_width": _i(parts[15]),
            "pstate": parts[16],
            "temp_mem_c": _f(parts[17]),
            "ecc_corrected": _i(parts[18]),
            "ecc_uncorrected": _i(parts[19]),
            "throttle": _parse_throttle(parts[20]),
            "mem_clock_max_mhz": _i(parts[21]) if len(parts) > 21 else None,
            "apps": [],
        })
    for g in gpus:
        # 理论显存带宽 = 有效显存时钟(MT/s) × 位宽 / 8。nvidia-smi 的 mem clock 是
        # DDR 实钟，有效值 = 2×（ai 实测 3080 max 9501→19002 MT/s×320/8=760 ✓；
        # 2080 Ti 7000→14000×352/8=616 ✓）。必须用 clocks.max.memory：
        # 空闲 clocks.current.memory 会掉到 405 MHz（P8），按它算出 16 GB/s 垃圾。
        bits = _gpu_bus_bits(g["name"])
        mc = g.get("mem_clock_max_mhz")
        g["bw_theoretical_gbps"] = round(2.0 * mc * bits / 8.0 / 1000.0, 1) if bits and mc else None
    return gpus


def parse_gpu_exit(section: str) -> Optional[int]:
    """GPU 段末尾的 `EXIT:<code>` 行 → nvidia-smi 退出码。

    供功耗空闲判定区分"无 GPU"（127 命令不存在）与"驱动异常读数失败"
    （其他非 0 → 按 busy 防误挂起）。无该行（旧命令/解析失败）返回 None。
    """
    for line in section.splitlines():
        line = line.strip()
        if line.startswith("EXIT:"):
            return _i(line[5:])
    return None


def parse_sessions(section: str) -> Dict[str, Any]:
    """==WHO== 段：`who` 输出 → {count, peers:[peer,...]}。

    每行末列形如 `(10.0.0.11)` 为来源 IP；本地终端无括号 → peer 为空串。
    功耗调度器据此排除监控器自身连接（见 power/idle.py）。
    """
    peers = []
    for line in section.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.search(r"\(([^)]*)\)\s*$", line)
        peers.append(m.group(1) if m else "")
    return {"count": len(peers), "peers": peers}


def parse_apps(section: str) -> List[Dict[str, Any]]:
    apps = []
    for line in section.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        pid = _i(parts[0])
        mem = _i(parts[-1])
        name = ",".join(parts[1:-1]).strip()
        if name:
            name = name.rsplit("/", 1)[-1]
        apps.append({"pid": pid, "name": name, "mem_mb": mem})
    return apps


def parse_stat(section: str) -> Dict[str, Any]:
    """解析 /proc/stat。返回 {total, idle, cores: {i: (total, idle)}}。"""
    result = {"total": 0, "idle": 0, "cores": {}}
    for line in section.splitlines():
        if not line.startswith("cpu"):
            continue
        fields = line.split()
        name = fields[0]
        nums = fields[1:]
        if len(nums) < 4:
            continue
        total = sum(_i(x, 0) for x in nums)
        idle = _i(nums[3], 0) + (_i(nums[4], 0) if len(nums) > 4 else 0)
        if name == "cpu":
            result["total"] = total
            result["idle"] = idle
        elif name.startswith("cpu"):
            try:
                idx = int(name[3:])
                result["cores"][idx] = (total, idle)
            except ValueError:
                pass
    return result


def parse_meminfo(section: str) -> Dict[str, Any]:
    kv = {}
    for line in section.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            v = v.strip()
            kv[k.strip()] = _i(v.split()[0] if v else 0, 0)
    total = kv.get("MemTotal", 0)
    free = kv.get("MemFree", 0)
    avail = kv.get("MemAvailable", 0)
    buff_cache = kv.get("Buffers", 0) + kv.get("Cached", 0)
    swap_total = kv.get("SwapTotal", 0)
    swap_free = kv.get("SwapFree", 0)
    return {
        "total_mb": total // 1024,
        "used_mb": (total - free - buff_cache) // 1024,
        "free_mb": free // 1024,
        "buff_cache_mb": buff_cache // 1024,
        "available_mb": avail // 1024,
        "swap_total_mb": swap_total // 1024,
        "swap_used_mb": (swap_total - swap_free) // 1024,
    }


def parse_loadavg(section: str) -> List[float]:
    fields = section.split()
    return [_f(x, 0.0) for x in fields[:3]]


def parse_uptime(section: str) -> Optional[float]:
    fields = section.split()
    return _f(fields[0]) if fields else None


def parse_cpufreq(section: str) -> Tuple[Optional[float], Optional[float]]:
    """==CPUFREQ== 段：`CUR <MHz>` 全核当前最高频率，`MAX <MHz>` boost 上限（各可缺）。

    带标签而非按行序：CUR 为空（arm64/部分 VM 无 cpu MHz）时不会把 MAX 误当当前值。
    """
    cur = mx = None
    for line in section.splitlines():
        line = line.strip()
        if line.startswith("CUR "):
            cur = _f(line[4:])
        elif line.startswith("MAX "):
            mx = _f(line[4:])
    return cur, mx


def parse_cpufreq_cores(section: str) -> List[float]:
    """==CPUFREQ== 段 `CORES <MHz> <MHz> …`：逐核实时频率（cpu0..N 序）。

    无 cpufreq sysfs（容器/部分 VM）→ 空列表，前端不渲染频率条。"""
    for line in section.splitlines():
        line = line.strip()
        if line.startswith("CORES "):
            out: List[float] = []
            for tok in line[6:].split():
                v = _f(tok)
                if v is not None:
                    out.append(v)
            return out
    return []


def parse_cpuidle(section: str) -> List[Dict[str, object]]:
    """==CPUIDLE== 段行 `S <name> <latency_us> <time_us 累计驻留>`。

    空段（LXC 容器看不到 cpuidle）返回 []。time_us 是单调累计计数器，
    由 poller 差分后算驻留占比。"""
    states: List[Dict[str, object]] = []
    for line in section.splitlines():
        p = line.split()
        if len(p) == 4 and p[0] == "S":
            lat, t = _f(p[2]), _f(p[3])
            if t is not None:
                states.append({"name": p[1], "latency_us": lat or 0.0, "time_us": t})
    return states


def parse_cpu_temp(section: str) -> Dict[str, object]:
    """==CPUTEMP== 段：行格式 `label|milli°C`。

    返回 {"package": 多 socket 时取最高 package 温度, "cores": [各核温度°C]}。
    Intel coretemp 认 "Package" 标签；AMD k10temp/zenpower 认 Tctl（BIOS 显示的 CPU 温度，
    =Tdie+热偏移）优先、Tdie 兜底；两者皆无才退最高核温。无任何传感器时 None/[]。
    """
    package: Optional[float] = None
    tctl: Optional[float] = None
    tdie: Optional[float] = None
    cores: List[float] = []
    for line in section.splitlines():
        if "|" not in line:
            continue
        label, _, raw = line.partition("|")
        mv = _f(raw)
        if mv is None:
            continue
        v = mv / 1000.0
        low = label.strip().lower()
        if "package" in low:
            package = v if package is None else max(package, v)
        elif low == "tctl":
            tctl = v if tctl is None else max(tctl, v)
        elif low == "tdie":
            tdie = v if tdie is None else max(tdie, v)
        elif "core" in low or low.isdigit() or low.startswith("core"):
            cores.append(v)
    if package is None:
        package = tctl if tctl is not None else tdie
    if package is None and cores:
        # 个别平台 coretemp 只暴露 per-core（无 Package 传感器）：退化为最高核温
        package = max(cores)
    return {"package": package, "cores": cores}


def parse_rapl(section: str) -> Dict[str, object]:
    """==RAPL== 段：`D <dev> <energy_uj> <range_uj>` 每能量域一行；LIMIT=package 功耗限制 µW。

    按层级分两组：pkg=package 域（intel-rapl:N），sub=子域（intel-rapl:N:M）。
    多 socket 时各域独立差分，由 poller 求和/择优。"""
    pkg: list = []
    sub: list = []
    limit_w: Optional[float] = None
    for line in section.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("LIMIT "):
            uw = _f(line[6:].strip())
            limit_w = uw / 1e6 if uw is not None else None
        elif line.startswith("D "):
            p = line.split()
            if len(p) < 3:
                continue
            e = _f(p[2])
            if e is None:
                continue
            r = _f(p[3]) if len(p) > 3 else None
            (sub if p[1].count(":") >= 2 else pkg).append((p[1], e, r))
    return {"pkg": pkg, "sub": sub, "limit_w": limit_w}


def parse_memdmi(section: str) -> Dict[str, object]:
    """==MEMDMID== 段：行格式 `S<槽位号>|字段: 值`。

    返回 {"dimms": [{locator, size, type, speed, configured_speed, manufacturer,
          form, empty}...全部槽位], "channels": 启发式通道数, "summary": 展示摘要文本}。
    空槽保留并标 empty=True（展示全拓扑）；通道/带宽/摘要统计只算实插。
    """
    slots: Dict[int, Dict[str, str]] = {}
    for line in section.splitlines():
        line = line.strip()
        if "|" not in line or not line.startswith("S"):
            continue
        head, _, field = line.partition("|")
        try:
            idx = int(head[1:])
        except ValueError:
            continue
        if ":" not in field:
            continue
        k, _, v = field.partition(":")
        k, v = k.strip(), v.strip()
        slot = slots.setdefault(idx, {})
        if k == "Size":
            slot["size"] = v
        elif k == "Type":
            slot["type"] = v
        elif k == "Speed":
            slot["speed"] = v
        elif k in ("Configured Memory Clock Speed", "Configured Memory Speed"):
            # 老 dmidecode 字段叫 Configured Memory Clock Speed，新版去掉了 Clock
            slot["configured_speed"] = v
        elif k == "Part Number":
            slot["part"] = v.strip()  # dmidecode 尾部补空格
        elif k == "Serial Number":
            slot["serial"] = v.strip()
        elif k == "Data Width":
            slot["data_width"] = v
        elif k == "Manufacturer":
            slot["manufacturer"] = v
        elif k == "Form Factor":
            slot["form"] = v
        elif k == "Locator":
            slot["locator"] = v
    dimms: list = []
    populated: list = []
    unnamed_empty = 0
    for i in sorted(slots):
        d = slots[i]
        if not d:
            continue
        d["empty"] = (not d.get("size")) or d["size"] == "No Module Installed"
        if d["empty"] and str(d.get("locator", "")).strip().upper() in ("", "NO DIMM", "UNKNOWN"):
            # 服务器 BIOS 的幽灵空槽（2080ai 实测 20 条）：Locator 本身就是 "NO DIMM"，
            # 没有槽位名也没有拓扑信息——不逐条刷屏，计数折叠给前端一行呈现
            unnamed_empty += 1
            continue
        rated = _DIMM_RATED_MTPS.get(d.get("part", "").strip())
        if rated and not d["empty"]:
            # SPD 额定档（查表补充源）：见 _DIMM_RATED_MTPS 注释；不覆盖 speed/configured，
            # 理论带宽仍按实际运行档位算
            d["rated_mtps"] = rated
        dimms.append(d)
        if not d["empty"]:
            populated.append(d)
    if unnamed_empty:
        # 空槽计数：垃圾记录数不等于物理空槽。按在插型号的 curated 总槽数反推
        # （2080ai BIOS 编出 20 条无名记录，物理空槽其实 8-4=4）；表外退回记录数。
        fold_count = unnamed_empty
        for d in populated:
            total = _DIMM_SLOTS_TOTAL.get(d.get("part", "").strip())
            if total and total >= len(populated):
                fold_count = total - len(populated)
                break
        dimms.append({"empty": True, "unnamed": True, "count": fold_count})
    n_pop = len(populated)
    if n_pop == 0:
        channels: Optional[int] = None
        summary = "未读取到内存条信息（dmidecode 不可用或无权限）"
    else:
        # 通道数启发式：x86 上 DIMM 按通道对插，偶数槽即双/四通道（非严格，VM 里可能失真）
        channels = 1 if n_pop == 1 else (2 if n_pop == 2 else 4 if n_pop >= 4 else None)
        types = sorted({d.get("type") for d in populated if d.get("type") and d["type"] != "Unknown"})
        speeds = sorted({d.get("configured_speed") or d.get("speed") for d in populated if d.get("configured_speed") or d.get("speed")})
        mfrs = sorted({d.get("manufacturer") for d in populated if d.get("manufacturer") and d["manufacturer"] != "Unknown"})
        total_size = " + ".join(d["size"] for d in populated)
        bits = []
        if types:
            bits.append("/".join(types))
        if speeds:
            bits.append(speeds[-1])
        if mfrs:
            bits.append(mfrs[0] + (" 等" if len(mfrs) > 1 else ""))
        summary = "%d 条实插（%s）" % (n_pop, total_size)
        if bits:
            summary += " · " + " · ".join(bits)
    return {"dimms": dimms, "channels": channels, "summary": summary,
            "bandwidth_gbps": _mem_bandwidth(populated, channels)}


def _mem_bandwidth(dimms, channels):
    """理论峰值带宽 GB/s = 通道数 × 有效 MT/s × 每通道数据位宽/8。
    频率优先 Configured（实际运行档位），退回 Speed（SPD 额定）；位宽 Unknown 按 64bit。"""
    if not channels:
        return None
    spd = None
    for d in dimms:
        m = re.search(r"\d+", d.get("configured_speed") or d.get("speed") or "")
        if m:
            v = int(m.group())
            if spd is None or v > spd:
                spd = v
    if not spd:
        return None
    dw = 64
    for d in dimms:
        m = re.search(r"(\d+)\s*bit", d.get("data_width") or "")
        if m:
            dw = int(m.group(1))
            break
    # ECC 条 BIOS 常把 Data Width 报成 72/96（含校验位）；可用数据带宽按 64 计
    dw = min(dw, 64)
    return round(channels * spd * dw / 8.0 / 1000.0, 1)


def parse_cpu_voltage(section: str) -> Optional[float]:
    """==CPUVOLT== 段：行格式 `chip inN_input mV`。取第一个 >0 读数换算成 V；
    无传感器（多数消费级主板）返回 None。"""
    for line in section.splitlines():
        p = line.split()
        if len(p) == 3:
            mv = _f(p[2])
            if mv and mv > 0:
                return round(mv / 1000.0, 3)
    return None


def parse_lscpu(section: str) -> Dict[str, Any]:
    """==LSCPU== 段（LC_ALL=C lscpu 关键行）→ cpu 静态块。lscpu 缺失/段空返回
    {}（不编造：界面按字段缺失隐藏对应行）。Flags 全量入库（cpu.flags）——
    用户口径「写全」，界面逐位渲染不做挑选；仅虚拟化用 vmx/svm 兜底。"""
    out: Dict[str, Any] = {}
    flags: List[str] = []
    for line in (section or "").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        kl = k.lower()
        if kl == "vendor id":
            out["vendor"] = v
        elif kl == "cpu family":
            out["family"] = v
        elif kl == "model":          # 注意：不是 Model name（已被 grep 排除）
            out["cpumodel"] = v
        elif kl == "stepping":
            out["stepping"] = v
        elif kl == "microcode":
            out["microcode"] = v
        elif kl == "architecture":
            out["arch"] = v
        elif kl == "virtualization":
            out["virt"] = v
        elif kl.startswith("thread(s)"):
            out["threads_per_core"] = _i(v)
        elif kl.startswith("core(s)"):
            out["cores_per_socket"] = _i(v)
        elif kl.startswith("socket"):
            out["sockets"] = _i(v)
        elif kl in ("l1d cache", "l1i cache", "l2 cache", "l3 cache"):
            out.setdefault("cache", {})[kl.split()[0]] = v
        elif kl == "flags":
            flags = v.split()
    if flags:
        out["flags"] = flags
        # 老/精简 lscpu 无 Virtualization 行时用 flags 兜底
        if not out.get("virt"):
            if "vmx" in flags:
                out["virt"] = "VT-x"
            elif "svm" in flags:
                out["virt"] = "AMD-V"
    return out


# 虚拟接口前缀（docker 网桥/veth 等，避免流量重复计数）。
# PVE 实报 33 网卡刷屏：fwbr/fwln/fwpr 是容器/VM veth 的防火墙 tap 对（与 veth 同
# 一流量三处计数）、vnet 是 VM 侧 tap——与已排除的 veth/virbr 同理，全部滤掉；
# vmbr0（上联桥）保留——它是宿主逻辑口，人要看。
_NET_EXCLUDE_PREFIXES = ("docker", "br-", "veth", "virbr", "kube", "cni", "cali", "fla", "tun", "tap",
                         "fwbr", "fwln", "fwpr", "vnet")


def is_real_iface(name: str) -> bool:
    return not any(name.startswith(pfx) for pfx in _NET_EXCLUDE_PREFIXES)


def parse_netdev(section: str) -> List[Dict[str, Any]]:
    ifaces = []
    for line in section.splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.strip()
        if name == "lo" or not is_real_iface(name):
            continue
        fields = rest.split()
        if len(fields) < 12:
            continue
        ifaces.append({
            "name": name,
            "rx_bytes": _i(fields[0], 0),
            "tx_bytes": _i(fields[8], 0),
            # 累计错误/丢包：rx 段 errs=2 drop=3；tx 段 errs=10 drop=11（/proc/net/dev）
            "rx_errs": _i(fields[2], 0),
            "rx_drop": _i(fields[3], 0),
            "tx_errs": _i(fields[10], 0),
            "tx_drop": _i(fields[11], 0),
        })
    return ifaces


def parse_netinfo(section: str) -> Dict[str, Dict[str, Any]]:
    """==NETINFO== 段：`name|operstate|speed|mtu|mac|driver|pci` 与 `IP|iface|cidr` →
    {name: {state, speed_mbps, mtu, mac, driver, pci, ips}}。
    down 网卡 speed 读不到=None（不编）；虚拟口（vmbr0/br-…）无 device 目录 → driver/pci=None。"""
    out: Dict[str, Dict[str, Any]] = {}
    for line in (section or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("IP|"):
            p = line.split("|")
            if len(p) == 3:
                out.setdefault(p[1], {}).setdefault("ips", []).append(p[2])
            continue
        p = line.split("|")
        if len(p) < 4:
            continue
        d = out.setdefault(p[0], {})
        d["state"] = p[1] or None
        sp = _i(p[2]) if p[2].strip().lstrip("-").isdigit() else None
        d["speed_mbps"] = sp if sp and sp > 0 else None
        d["mtu"] = _i(p[3]) if p[3].strip().isdigit() else None
        if len(p) > 6:
            d["mac"] = p[4].strip() or None
            d["driver"] = p[5].strip() or None
            d["pci"] = p[6].strip() or None
    for d in out.values():
        d.setdefault("ips", [])
    return out


def parse_diskstats(section: str) -> Dict[str, Any]:
    """汇总所有块设备的扇区读/写（近似总速率）+ 每设备原始计数器
    （reads/writes 完成数、扇区、io_ticks——cycle 侧做差分算 MB/s/IOPS/util）。"""
    sectors_read = 0
    sectors_written = 0
    devices: List[Dict[str, Any]] = []
    for line in section.splitlines():
        fields = line.split()
        if len(fields) < 10:
            continue
        sectors_read += _i(fields[5], 0)
        sectors_written += _i(fields[9], 0)
        devices.append({
            "name": fields[2],
            "reads": _i(fields[3], 0),
            "writes": _i(fields[7], 0),
            "r_sect": _i(fields[5], 0),
            "w_sect": _i(fields[9], 0),
            "ticks": _i(fields[12], 0) if len(fields) > 12 else 0,
        })
    return {"sectors_read": sectors_read, "sectors_written": sectors_written, "devices": devices}


def parse_blkinfo(section: str) -> Dict[str, Dict[str, Any]]:
    """==BLKINFO== 段：name|model|size(512e)|rotational → {name: {...}}。"""
    out: Dict[str, Dict[str, Any]] = {}
    for line in (section or "").splitlines():
        p = line.split("|")
        if len(p) != 4:
            continue
        size_gb = round((_i(p[2], 0) or 0) * 512 / 1024 ** 3, 1)
        out[p[0].strip()] = {"model": (p[1] or "").strip() or None,
                             "size_gb": size_gb or None,
                             "rotational": p[3].strip() == "1"}
    return out


def parse_df(section: str) -> List[Dict[str, Any]]:
    mounts = []
    seen = set()
    lines = [l for l in section.splitlines() if l.strip()]
    for line in lines[1:]:  # 跳过表头
        fields = line.split()
        if len(fields) < 6:
            continue
        source = fields[0]
        if source in seen:
            continue
        seen.add(source)
        # df -PT 列序：source target fstype size used avail pcent [ipcent]
        m = {
            "mount": fields[1],
            "device": source,
            "fs_type": fields[2],
            "size_gb": _i(fields[3], 0) / (1024 ** 3),
            "used_gb": _i(fields[4], 0) / (1024 ** 3),
            "avail_gb": _i(fields[5], 0) / (1024 ** 3),
            "use_pct": _f(fields[6].rstrip("%"), 0.0),
        }
        if len(fields) > 7 and fields[7].rstrip("%").isdigit():
            m["inode_pct"] = float(fields[7].rstrip("%"))   # tmpfs 等显示 "-" → 无此字段
        mounts.append(m)
    return mounts


def parse_mount_opts(section: str) -> Dict[str, str]:
    """==MOUNTS==（/proc/mounts）：`device mountpoint fstype options …` → {mountpoint: options}。
    ro/relatime/zfs compress=… 等挂载项，tooltip 用。"""
    out: Dict[str, str] = {}
    for line in (section or "").splitlines():
        p = line.split()
        if len(p) >= 4:
            out[p[1]] = p[3]
    return out


def _parent_blk(dev: str) -> str:
    """分区反查母盘：nvme0n1p2→nvme0n1；sda1→sda；mmcblk0p1→mmcblk0；vda→vda。
    LVM(/dev/mapper/…)、ZFS(pool/…) 无法在此映射 → 原样返回，查不到 blk 即不标（不编）。"""
    n = dev.rsplit("/", 1)[-1]
    m = re.match(r"^(nvme\d+n\d+|mmcblk\d+|[svx]d[a-z]+)", n)
    return m.group(1) if m else n


def parse_lvm(section: str) -> Dict[str, Dict[str, Any]]:
    """==LVM==（pvs 字节单位）：`pv_name vg_name pv_size pv_free` →
    {vg: {parents:[母盘…], pv_bytes, free_bytes}}。无 pvs/无 PV → 空 dict。"""
    out: Dict[str, Dict[str, Any]] = {}
    for line in (section or "").splitlines():
        p = line.split()
        if len(p) >= 4 and p[0].startswith("/dev/"):
            par = _parent_blk(p[0])
            d = out.setdefault(p[1], {"parents": [], "pv_bytes": 0, "free_bytes": 0})
            if par not in d["parents"]:
                d["parents"].append(par)
            d["pv_bytes"] += _i(p[2], 0) or 0
            d["free_bytes"] += _i(p[3], 0) or 0
    return out



def parse_proc(section: str, diff: DiffEngine, ts: float, host_id: str) -> Dict[str, Any]:
    proc = {"found": False}
    lines = [l for l in section.splitlines() if l.strip()]
    if not lines or not lines[0].startswith("P:"):
        return proc
    pid = _i(lines[0][2:])
    proc["found"] = True
    proc["pid"] = pid
    idx = 1
    # utime stime vsize
    if idx < len(lines):
        f = lines[idx].split()
        if len(f) >= 3:
            utime = _i(f[0], 0)
            stime = _i(f[1], 0)
            vsize = _i(f[2], 0)
            proc["vsz_mb"] = vsize // (1024 * 1024)
            proc["cpu_pct_realtime"] = diff.process_cpu_pct(
                "proc:%s:%s" % (host_id, pid), ts, utime + stime)
        idx += 1
    # VmRSS / VmSize / Threads
    while idx < len(lines) and lines[idx].startswith(("VmRSS", "VmSize", "Threads")):
        l = lines[idx]
        if l.startswith("VmRSS"):
            proc["rss_mb"] = _i(l.split()[1], 0) // 1024
        elif l.startswith("VmSize"):
            proc["vsz_mb"] = _i(l.split()[1], 0) // 1024
        elif l.startswith("Threads"):
            proc["threads"] = _i(l.split()[1], 0)
        idx += 1
    # ps pcpu pmem etime
    if idx < len(lines):
        f = lines[idx].split()
        if len(f) >= 3:
            proc["cpu_pct_lifetime"] = _f(f[0])
            proc["mem_pct"] = _f(f[1])
            proc["elapsed"] = f[2]
        idx += 1
    # cmdline（剩余行合并）
    if idx < len(lines):
        proc["cmdline"] = " ".join(l.strip() for l in lines[idx:]).strip()
    return proc


def parse_pss(text: str) -> Dict[int, float]:
    """BW 段之外的 PSS 段：`pid rss_kb pss_kb`（远端 smaps_rollup 汇总）→ pss MB。"""
    out: Dict[int, float] = {}
    for ln in text.splitlines():
        f = ln.split()
        if len(f) == 3 and f[0].isdigit() and f[2].isdigit():
            out[int(f[0])] = round(int(f[2]) / 1024.0, 1)
    return out


def parse_bw(text: str, unit: Optional[str]) -> Dict[str, Any]:
    """perf IMC 1s 窗口输出 → bw_read/bw_write MiB/s。两种格式：
    server: `5,228.49 MiB  uncore_imc/cas_count_read/`（已 64B 缩放）
    client: `3,784,478      uncore_imc_0/unc_m_cas_count_rd/`（裸 CAS）"""
    out: Dict[str, Any] = {}
    if not unit:
        out["bw_supported"] = False
        return out
    out["bw_supported"] = True
    if not text.strip():
        return out
    rd = wr = 0.0
    for ln in text.splitlines():
        m = re.match(r"\s*([\d,.]+)\s*(?:MiB)?\s+(\S*cas_count\S*)", ln)
        if not m:
            continue
        val = float(m.group(1).replace(",", ""))
        ev = m.group(2)
        if "read" in ev or "_rd/" in ev:
            rd += val
        elif "write" in ev or "_wr/" in ev:
            wr += val
    if unit == "cas64":
        rd *= 64.0 / (1 << 20)
        wr *= 64.0 / (1 << 20)
    out["bw_read_mib_s"] = round(rd, 1)
    out["bw_write_mib_s"] = round(wr, 1)
    return out


def parse_ps_ticks(section: str) -> Dict[int, int]:
    """解析 ==PSTICKS== 段（每行 `pid utime stime`，来自 /proc/<pid>/stat，时钟滴答）。

    相比 ps 的 time 列（1s 粒度），/proc 的 utime/stime 为 10ms 粒度，
    2s 采样窗口下进程 CPU% 不再被量化成 0/50/100/150 的台阶值。
    """
    ticks: Dict[int, int] = {}
    for line in section.splitlines():
        f = line.split()
        if len(f) < 3:
            continue
        try:
            pid = int(f[0])
            utime = int(f[1])
            stime = int(f[2])
        except ValueError:
            continue
        ticks[pid] = utime + stime
    return ticks


def parse_ps(section: str) -> List[Dict[str, Any]]:
    """解析 `ps -eo pid,comm,pcpu,pmem,rss`。

    comm 可能含空格：pid 取首列，pcpu/pmem/rss 取末 3 列，中间为进程名。
    进程 CPU 滴答不在此处（ps time 列仅 1s 粒度），由 ==PSTICKS== 段按 PID 关联。
    """
    procs = []
    for line in section.splitlines():
        f = line.split()
        if len(f) < 5:
            continue
        try:
            pid = int(f[0])
        except ValueError:
            continue
        procs.append({
            "pid": pid,
            "name": " ".join(f[1:-3]),
            "cpu_pct_lifetime": _f(f[-3], 0.0),
            "mem_pct": _f(f[-2], 0.0),
            "rss_mb": _i(f[-1], 0) // 1024,
        })
    return procs


def parse_pidmeta(section: str) -> Dict[str, Any]:
    """解析 ==PIDMETA==：引擎进程身份的**来源**。

    身份不由表单猜，而是 OS 侧按引擎端口反查得到：
      pid / psrc（port|name|cmdline|argv0，怎么找到这个 pid 的）
      comm / argv0 / exe（内核进程名、argv[0]、/proc/<pid>/exe 的绝对路径）
      cgroup / unit（该进程真正归属的 systemd 单元）

    exe 与 argv0 的差别：argv[0] 是进程自己写的（可以是 ./foo、也可以被改名），
    exe 是内核记录的绝对路径，且已解析符号链接。二者不等价：venv 启动时
    argv0=/share/AI/basalt/.venv/bin/python，而 exe=/usr/bin/python3.12——照 exe 起服务会丢 venv。
    所以新建服务向导优先照 argv0（绝对路径时），只有它是相对/被改名时才退回 exe。
    """
    out: Dict[str, Any] = {"pid": None, "psrc": "", "comm": "", "argv0": "",
                           "exe": "", "engine_bin": "", "module": "",
                           "cgroup": "", "unit": ""}
    bare: List[str] = []
    for line in section.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("PID:"):
            out["pid"] = _i(s[4:], None)
        elif s.startswith("EXE:"):
            out["exe"] = s[4:].strip()
        elif s.startswith("EB:"):
            out["engine_bin"] = s[3:].strip()
        elif s.startswith("MOD:"):
            out["module"] = s[4:].strip()
        elif s.startswith("CG:"):
            out["cgroup"] = s[3:].strip()
        elif s.startswith("SVC:"):
            out["unit"] = s[4:].strip()
        elif s.startswith("PSRC:"):
            out["psrc"] = s[5:].strip()
        else:
            bare.append(s)
    if bare:
        out["comm"] = bare[0]
    if len(bare) > 1:
        out["argv0"] = bare[1]
    if out["cgroup"]:
        out["unit_source"] = "cgroup"
    elif out["unit"]:
        out["unit_source"] = "config"
    else:
        out["unit_source"] = ""
    return out


def parse_service(section: str) -> Dict[str, Any]:
    kv = {}
    for line in section.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    svc = {}
    # 查的是哪个 unit（可能来自 /proc/<pid>/cgroup 反查），报告与界面都要能对上号
    svc["unit"] = kv.get("Unit", "")
    svc["description"] = kv.get("Description", "")
    active = kv.get("ActiveState", "")
    sub = kv.get("SubState", "")
    svc["active"] = "%s (%s)" % (active, sub) if active else ""
    svc["since"] = kv.get("ExecMainStartTimestamp", "")
    cpu_ns = _i(kv.get("CPUUsageNSec"), 0)
    svc["cpu_total"] = _fmt_seconds(cpu_ns / 1e9) if cpu_ns else ""
    mem_cur = _i(kv.get("MemoryCurrent"), 0)
    mem_peak = _i(kv.get("MemoryPeak"), 0)
    svc["memory"] = _fmt_bytes(mem_cur) if mem_cur else ""
    svc["memory_peak"] = _fmt_bytes(mem_peak) if mem_peak else ""
    svc["tasks"] = _i(kv.get("NTasks"), 0)
    return svc


def parse_all_services(section: str) -> Dict[str, Dict[str, str]]:
    """==ALLSERVICES== 段：每行 unit=ActiveState=SubState → {unit: {active_state, sub_state}}。

    供 /api/services/state 复用监控快照（零额外 SSH）；systemctl 不可用时返回空。
    """
    result: Dict[str, Dict[str, str]] = {}
    for line in section.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("=")
        if len(parts) < 3:
            continue
        unit = parts[0].strip()
        if not unit:
            continue
        result[unit] = {
            "active_state": parts[1].strip(),
            "sub_state": parts[2].strip(),
        }
    return result


def parse_models(section: str) -> Dict[str, int]:
    """返回 {path: size_bytes}。"""
    result = {}
    for line in section.splitlines():
        line = line.strip()
        if not line or not line.startswith("-"):
            continue
        f = line.split()
        if len(f) < 5:
            continue
        result[f[-1]] = _i(f[4], 0)
    return result


def _fmt_seconds(total_s: float) -> str:
    m = int(total_s // 60)
    s = total_s % 60
    return "%dmin %.3fs" % (m, s)


def _fmt_bytes(n: int) -> str:
    if n >= 1024 ** 3:
        return "%.1fG" % (n / 1024 ** 3)
    if n >= 1024 ** 2:
        return "%.1fM" % (n / 1024 ** 2)
    return "%dB" % n



# ---------------------------------------------------------------------------
# SshPoller
# ---------------------------------------------------------------------------

class SshPoller:
    """每主机一个 SSH 采集器：静态信息每连接代一次（断线重连后重采）+ 周期批量采集。"""

    def __init__(self, host_cfg: HostConfig, ssh: SshConnection, diff: DiffEngine,
                 ring: RingBuffer, events: EventDetector):
        self.cfg = host_cfg
        self.ssh = ssh
        self.diff = diff
        self.ring = ring
        self.events = events
        self.host_id = host_cfg.id
        # 共享输出（HostMonitor.snapshot 读取）
        self.metrics: Dict[str, Any] = {
            "reachable": False,
            "sys": {}, "cpu": {}, "mem": {}, "disk": {}, "net": {},
            "gpus": [], "process": {"found": False}, "service": {},
            "process_identity": {},
            "all_services": {},
            "top": {"cpu": [], "mem": []},
        }
        # 最近一次采集得到的进程身份（port 反查优先），monitor 用它回填配置留空的字段
        self.identity: Dict[str, Any] = {}
        self._static_done = False
        # 静态段是否对应当前连接代：断线后对端可能重启（BIOS/内核/内存频率都可能变），
        # 重连成功后的首次周期必须重采，否则 dmidecode 等静态值一直报重启前的旧值。
        # 2026-11-17 tvai 实锤：重启后内存实际 2533→2400 MT/s，面板仍显 2533。
        self._static_fresh = False
        self._cuda_ver: Optional[str] = None
        self._mem_dmi: Optional[Dict[str, object]] = None
        # 内存带宽（IMC）：每连接代探测一次。_bw_cmd 空=不支持；_bw_unit: mib|cas64
        self._bw_cmd: str = ""
        self._bw_unit: Optional[str] = None
        self._last_ts: Optional[float] = None
        self._stopped = False

    def _build_batch_cmd(self) -> str:
        mounts = self.cfg.disk_mounts or ["/"]
        # 参数全部 shlex.quote：即使配置被绕过校验写入脏值，也无法注入命令。
        # 空串经 shlex.quote → ''，模板里 [ -n {xxx_q} ] 才能正确判空（写 "{xxx}" 会变成 "''" 恒为真）。
        return BATCH_CMD.format(
            engine_port=int(self.cfg.engine.port or 0),
            process_name_q=shlex.quote(self.cfg.process_name or ""),
            process_cmdline_q=shlex.quote(self.cfg.process_cmdline or ""),
            systemd_unit_q=shlex.quote(self.cfg.systemd_unit or ""),
            df_mounts=" ".join(shlex.quote(m) for m in mounts),
            bw_cmd=self._bw_cmd,
        )

    async def _collect_static(self) -> None:
        out = await self.ssh.exec_command(STATIC_CMD)
        if out is None:
            return
        sec = split_sections(out)
        sysinfo = self.metrics["sys"]
        sysinfo["hostname"] = sec.get("HOSTNAME", "").strip()
        sysinfo["kernel"] = sec.get("KERNEL", "").strip()
        sysinfo["os"] = sec.get("OS", "").strip()
        cpu = self.metrics["cpu"]
        cpu["model"] = sec.get("CPUMODEL", "").strip()
        cpu["cores"] = _i(sec.get("CORES", "").strip(), 0)
        cpu["mhz"] = _f(sec.get("MHZ", "").strip())
        # CPU 静态明细（lscpu）：字段缺失就不写——界面按缺失隐藏对应行，不编造
        for k, v in parse_lscpu(sec.get("LSCPU", "")).items():
            if v not in (None, "", [], {}):
                cpu[k] = v
        if not cpu.get("microcode"):
            cpu["microcode"] = sec.get("MICROCODE", "").strip()
        self._cuda_ver = parse_smi_cuda(sec.get("CUDA", ""))
        # 内存条明细（静态：换内存条/重装系统才会变）。
        # 存实例属性而不是直接写 metrics：_cycle 每周期用 parse_meminfo 整体重建 mem dict
        self._mem_dmi = parse_memdmi(sec.get("MEMDMID", ""))
        # 开机事件检测：boot_id 每次开机必变。变了 = 对端重启过（含 WOL 唤醒、
        # 挂起/关机后的下次开机）→ 清 ctl 侧 services_cache 行：重启后服务页首屏
        # 就是新扫描，不再吃 45s SWR 旧数据（2026-11-18 用户实报「重启了还显旧的」）。
        bid = (sec.get("BOOTID", "") or "").strip()
        if bid:
            old = self.metrics["sys"].get("boot_id")
            if old and old != bid:
                log.info("[%s] 开机变化 %s… → %s…，失效服务缓存",
                         self.host_id, old[:8], bid[:8])
                self._invalidate_host_caches()
            self.metrics["sys"]["boot_id"] = bid
        self._static_done = True
        self._static_fresh = True
        log.info("[%s] 静态信息: %s", self.host_id, sysinfo)
        await self._detect_bw()

    BW_PROBE_CMD = ("ls /sys/bus/event_source/devices 2>/dev/null | grep '^uncore_imc' | tr '\\n' ' '; "
                    "echo '##'; perf list 2>/dev/null | grep -oE 'cas_count_read|unc_m_cas_count_rd' | sort -u | tr '\\n' ' '")

    async def _detect_bw(self) -> None:
        """探测本机的 DRAM 带宽计数器形态（每连接代一次，重启后频率/平台变了会重探）。
        - Intel 服务器（Xeon E5/v3+ 等）：uncore_imc/cas_count_read/，perf 输出已按 64B CAS 缩放成 MiB
        - Intel 客户端（ADL/RPL 等）：uncore_imc_N/unc_m_cas_count_rd/，输出裸 CAS 计数（×64B）
        - AMD Zen 等无对应事件：置空，周期命令里 BW 段留空（曲线断点，前端显示不支持原因）"""
        self._bw_cmd, self._bw_unit = "", None
        out = await self.ssh.exec_command(self.BW_PROBE_CMD)
        if not out:
            return
        pmu_part, _, ev_part = out.partition("##")
        pmus = set(pmu_part.split())
        markers = set(ev_part.split())
        perf_ev = "perf stat -a -e %s sleep 1 2>&1 | grep -i cas_count"
        has_imc = any(p == "uncore_imc" or p.startswith("uncore_imc_") for p in pmus)
        if has_imc and "cas_count_read" in markers:
            self._bw_cmd = perf_ev % "'uncore_imc/cas_count_read/,uncore_imc/cas_count_write/'"
            self._bw_unit = "mib"
        else:
            imcs = sorted(p for p in pmus if re.fullmatch(r"uncore_imc_[0-9]+", p))
            if imcs and "unc_m_cas_count_rd" in markers:
                evs = ",".join("%s/unc_m_cas_count_%s/" % (p, d) for p in imcs for d in ("rd", "wr"))
                self._bw_cmd = perf_ev % ("'" + evs + "'")
                self._bw_unit = "cas64"
        log.info("[%s] 内存带宽计数器: %s", self.host_id, self._bw_unit or "不支持（无 IMC 事件）")

    def _invalidate_host_caches(self) -> None:
        """开机事件后清掉 ctl 侧与该主机相关的辅助缓存（现仅 services_cache）。
        mid → ctl 库整数 id；失败容忍：缓存是辅助设施，砸不了采集主业（最坏旧数据多活一个 TTL）。"""
        try:
            from ..ctl import database as ctl_db
            row = ctl_db.query_one("SELECT id FROM hosts WHERE mid=?", (self.host_id,))
            if row:
                ctl_db.execute("DELETE FROM services_cache WHERE host_id=?", (row["id"],))
        except Exception:
            log.warning("[%s] 开机事件失效服务缓存失败", self.host_id, exc_info=True)

    async def start(self) -> None:
        log.info("[%s] SshPoller 启动（间隔 %.1fs）", self.host_id, self.cfg.ssh.interval)
        while not self._stopped:
            try:
                if not self._static_done:
                    await self._collect_static()
                await self._cycle()
            except Exception:
                # 单周期异常（命令构造/解析错误）不能杀死整个 poller 任务，
                # 否则主机将永久停在"SSH 断开"且无任何日志痕迹
                log.exception("[%s] 采集周期异常", self.host_id)
                self.metrics["reachable"] = False
            await asyncio.sleep(self.cfg.ssh.interval)

    def stop(self) -> None:
        self._stopped = True

    async def _cycle(self) -> None:
        ts = time.time()
        out = await self.ssh.exec_command(self._build_batch_cmd())
        if out is None:
            self.metrics["reachable"] = False
            self._static_fresh = False  # 断线：静态段可能已失效，重连后必须重采
            return
        if not self._static_fresh:
            # 重连恢复（或启动时静态采集尚未成功）：对端可能刚重启，静态段重采一次
            await self._collect_static()
        self.metrics["reachable"] = True
        sec = split_sections(out)
        self._parse_cycle(sec, ts)

    def _parse_cycle(self, sec: Dict[str, str], ts: float) -> None:
        m = self.metrics
        # GPU + APPS
        gpus = parse_gpu(sec.get("GPU", ""))
        apps = parse_apps(sec.get("APPS", ""))
        cuda_ver = self._cuda_ver
        for g in gpus:
            g["apps"] = apps
            g["cuda"] = cuda_ver
        m["gpus"] = gpus
        # nvidia-smi 退出码：功耗空闲判定区分"无 GPU"与"驱动异常"
        m["gpu_exit"] = parse_gpu_exit(sec.get("GPU", ""))

        # CPU（整机 + 每核差分）
        stat = parse_stat(sec.get("STAT", ""))
        cpu = m["cpu"]
        cpu["usage_pct"] = self.diff.cpu_pct("cpu:%s" % self.host_id, ts, stat["total"], stat["idle"])
        per_core = []
        for i in sorted(stat["cores"].keys()):
            total, idle = stat["cores"][i]
            per_core.append(self.diff.cpu_pct("cpu:%s:%d" % (self.host_id, i), ts, total, idle))
        cpu["per_core_pct"] = per_core
        cpu["load"] = parse_loadavg(sec.get("LOAD", ""))
        # 频率动态化：每次周期取全核最高当前频率 + boost 上限。
        # 静态采集的 mhz 仅作首屏兜底（CPUFREQ 段缺失/解析失败时保留旧值）
        cur, mx = parse_cpufreq(sec.get("CPUFREQ", ""))
        if cur is not None:
            cpu["mhz"] = cur
        if mx is not None:
            cpu["mhz_max"] = mx
        core_mhz = parse_cpufreq_cores(sec.get("CPUFREQ", ""))
        if core_mhz:
            cpu["mhz_cores"] = core_mhz

        # 温度（coretemp）与 package 功耗（RAPL 能量计数器差分值）
        ct = parse_cpu_temp(sec.get("CPUTEMP", ""))
        if ct["package"] is not None:
            cpu["temp_c"] = ct["package"]
        if ct["cores"]:
            cpu["temp_cores"] = ct["cores"]
        rp = parse_rapl(sec.get("RAPL", ""))
        # 各域差分求和成候选；防呆：package 计数器冻结（E5 v4 实锤：40 核满载
        # 显示 1W）时读数远低于物理下限，判不可信 → None（前端显示「—」）。
        usage = cpu.get("usage_pct") or 0.0
        cores = int(cpu.get("cores") or 0)
        if usage < 30:
            # 空闲下限按核数：40 核服务器 package 不可能 <4W（E5 v4 冻结计数器
            # 空闲就报 0.8~2W）；12 核桌面下限 1.2W，tvai 实测空闲 8.3W 不受影响
            floor_w = min(5.0, max(0.5, cores * 0.1))
        else:
            floor_w = max(1.0, cores * 0.15 * usage / 100.0)
        cands: list = []
        for group in (rp["pkg"], rp["sub"]):
            ws = [self.diff.energy_watts("rapl:%s:%s" % (self.host_id, dev), ts, e, r)
                  for dev, e, r in group]
            known = [w for w in ws if w is not None]
            if known:
                cands.append(sum(known))
        cands = [w for w in cands if w >= floor_w]
        cpu["power_w"] = round(max(cands), 1) if cands else None
        if rp["limit_w"] is not None:
            cpu["power_limit_w"] = rp["limit_w"]
        # 电压：hwmon 有 in*_input 才有（消费级主板普遍不暴露 Vcore，无传感器则无此字段）
        v = parse_cpu_voltage(sec.get("CPUVOLT", ""))
        if v is not None:
            cpu["voltage_v"] = v
        # C6 级及更深睡眠驻留占比：cpuidle time_us 计数器差分（µs/秒 → %）。
        # 深睡按 latency≥100µs 划档（tuned deep_states 口径）：POLL/C1/C1E 是
        # 「准备接活」的浅睡不计。客户端 CPU 的 C6 只有 220µs 级（tvai 实测），
        # 早期用 10ms 阈值会把全部档排除——客户端根本没有 10ms 级 C-state。
        deep: Optional[float] = None
        for st in parse_cpuidle(sec.get("CPUIDLE", "")):
            if float(st["latency_us"]) < 100:
                continue
            rate = self.diff.bytes_rate("idle:%s:%s" % (self.host_id, st["name"]),
                                        ts, float(st["time_us"]))
            if rate is not None:
                deep = (deep or 0.0) + rate
        if deep is not None:
            cpu["deep_idle_pct"] = round(max(0.0, min(100.0, deep / 1e4)), 1)

        # 活跃登录会话（who）：功耗空闲判定的"真人在线"条件
        m["sessions"] = parse_sessions(sec.get("WHO", ""))

        # 内存（parse_meminfo 整体重建 dict，静态 dmi 明细要从实例属性补回去）
        meminfo = parse_meminfo(sec.get("MEM", ""))
        if self._mem_dmi is not None:
            meminfo["dmi"] = self._mem_dmi
        m["mem"] = meminfo

        # 磁盘（df + diskstats 差分；每物理盘细分——汇总值曾把 4 块盘糊成一个数，
        # ZFS 宿主上「读 0」看着像错其实是 ARC 吞读，按盘拆开才可核对）
        diskio = parse_diskstats(sec.get("DISKIO", ""))
        blk = parse_blkinfo(sec.get("BLKINFO", ""))
        devices = []
        for dv in diskio["devices"]:
            nm = dv["name"]
            k = "dsk:%s:%s" % (self.host_id, nm)
            rmb = (self.diff.bytes_rate(k + ":r", ts, dv["r_sect"]) or 0) * 512 / 1024 / 1024
            wmb = (self.diff.bytes_rate(k + ":w", ts, dv["w_sect"]) or 0) * 512 / 1024 / 1024
            riops = self.diff.bytes_rate(k + ":ri", ts, dv["reads"]) or 0
            wiops = self.diff.bytes_rate(k + ":wi", ts, dv["writes"]) or 0
            # io_ticks 差分(ms/s)=忙毫秒每秒=util%
            util = (self.diff.bytes_rate(k + ":t", ts, dv["ticks"]) or 0) / 10.0
            b = blk.get(nm) or {}
            devices.append({
                "name": nm,
                "model": b.get("model"),
                "size_gb": b.get("size_gb"),
                "rotational": b.get("rotational"),
                "read_mb_s": round(rmb, 2),
                "write_mb_s": round(wmb, 2),
                "r_iops": round(riops, 1),
                "w_iops": round(wiops, 1),
                "util_pct": round(min(100.0, util), 1),
            })
        # 挂载点补全：挂载项（/proc/mounts）+ 母盘归属——分区直接反查；
        # LVM(/dev/mapper/<vg>-<lv>) 经 pvs 的 VG→PV 反查（单 PV 才归，跨盘不编）
        mounts = parse_df(sec.get("DF", ""))
        mopts = parse_mount_opts(sec.get("MOUNTS", ""))
        lvm = parse_lvm(sec.get("LVM", ""))
        for mt in mounts:
            o = mopts.get(mt["mount"])
            if o:
                mt["opts"] = o
            dev = mt.get("device") or ""
            if dev.startswith("/dev/"):
                par = None
                if dev.startswith("/dev/mapper/"):
                    bname = dev.rsplit("/", 1)[-1]
                    vg = next((v for v in sorted(lvm, key=len, reverse=True)
                               if bname.startswith(v + "-")), None)
                    if vg and len(lvm[vg]["parents"]) == 1:
                        par = lvm[vg]["parents"][0]
                else:
                    p = _parent_blk(dev)
                    if blk.get(p):
                        par = p
                if par:
                    b = blk.get(par)
                    if b:
                        mt["blk"] = par
                        mt["model"] = b.get("model")
                        mt["rotational"] = b.get("rotational")
                        mt["blk_size_gb"] = b.get("size_gb")
        # 空间账（每物理盘）：已用=归属 FS 实际写入 + LVM 已分配无 FS 的 LV（lv 比 fs 大的差额）；
        # 可用=FS 空闲 + LVM 空闲 extent + 未分区——「未分配」是可用，不是空白；
        # 差额（EFI/boot/lv 超额）悬停标「已分区未纳入」；VG 跨多 PV 不归属（不编）
        GB = 1024 ** 3
        lvm_alloc: Dict[str, float] = {}
        lvm_free: Dict[str, float] = {}
        for info in lvm.values():
            if len(info["parents"]) != 1:
                continue
            par = info["parents"][0]
            lvm_alloc[par] = lvm_alloc.get(par, 0.0) + (info["pv_bytes"] - info["free_bytes"])
            lvm_free[par] = lvm_free.get(par, 0.0) + info["free_bytes"]
        agg: Dict[str, Dict[str, Any]] = {}
        for mt in mounts:
            par = mt.get("blk")
            if not par:
                continue
            a = agg.setdefault(par, {"used": 0.0, "fs_size": 0.0,
                                     "avail": 0.0, "mounts": []})
            a["used"] += mt["used_gb"]
            a["fs_size"] += mt["size_gb"]
            a["avail"] += mt["avail_gb"]
            a["mounts"].append(mt["mount"])
        for d in devices:
            nm = d["name"]
            a = agg.get(nm, {"used": 0.0, "fs_size": 0.0, "avail": 0.0, "mounts": []})
            raw = d.get("size_gb") or 0.0
            part_sum = sum((b.get("size_gb") or 0.0) for bn, b in blk.items()
                           if bn != nm and _parent_blk(bn) == nm)
            la = lvm_alloc.get(nm, 0.0) / GB
            lf = lvm_free.get(nm, 0.0) / GB
            unpart = max(0.0, raw - part_sum)
            used = min(raw, a["used"] + max(0.0, la - a["fs_size"]))
            free = min(raw - used, a["avail"] + lf + unpart)
            reserved = raw - used - free
            d["used_gb"] = round(used, 1)
            d["free_gb"] = round(free, 1)
            d["lvm_free_gb"] = round(lf, 1) or None
            d["unpart_gb"] = round(unpart, 1) or None
            d["reserved_gb"] = round(reserved, 1) if reserved > 2 else None
            if a["mounts"]:
                d["fs_mounts"] = a["mounts"]
        m["disk"] = {
            "mounts": mounts,
            "read_mb_s": (self.diff.bytes_rate("diskr:%s" % self.host_id, ts, diskio["sectors_read"]) or 0) * 512 / 1024 / 1024,
            "write_mb_s": (self.diff.bytes_rate("diskw:%s" % self.host_id, ts, diskio["sectors_written"]) or 0) * 512 / 1024 / 1024,
            "devices": devices,
        }

        # 网络（差分 + NETINFO 静态/状态合并）
        ifaces = parse_netdev(sec.get("NET", ""))
        ninfo = parse_netinfo(sec.get("NETINFO", ""))
        net_out = []
        for itf in ifaces:
            rx_rate = self.diff.bytes_rate("netrx:%s:%s" % (self.host_id, itf["name"]), ts, itf["rx_bytes"])
            tx_rate = self.diff.bytes_rate("nettx:%s:%s" % (self.host_id, itf["name"]), ts, itf["tx_bytes"])
            extra = ninfo.get(itf["name"]) or {}
            net_out.append({
                "name": itf["name"],
                "rx_mb_s": (rx_rate or 0) / 1024 / 1024,
                "tx_mb_s": (tx_rate or 0) / 1024 / 1024,
                "rx_total_mb": itf["rx_bytes"] / 1024 / 1024,
                "tx_total_mb": itf["tx_bytes"] / 1024 / 1024,
                "state": extra.get("state"),
                "speed_mbps": extra.get("speed_mbps"),
                "mtu": extra.get("mtu"),
                "mac": extra.get("mac"),
                "driver": extra.get("driver"),
                "pci": extra.get("pci"),
                "rx_errs": itf["rx_errs"],
                "rx_drop": itf["rx_drop"],
                "tx_errs": itf["tx_errs"],
                "tx_drop": itf["tx_drop"],
                "ips": extra.get("ips") or [],
            })
        m["net"] = {"ifaces": net_out}

        # 进程
        m["process"] = parse_proc(sec.get("PROC", ""), self.diff, ts, self.host_id)

        # 进程身份来源（谁监听引擎端口 → pid/comm/unit），供快照与「写死值」解耦使用
        ident = parse_pidmeta(sec.get("PIDMETA", ""))
        ident["port"] = int(self.cfg.engine.port or 0)
        if self.cfg.systemd_unit:
            ident["unit_source"] = "config"      # 表单显式填了单元，反查结果只作对照
        self.identity = ident
        m["process_identity"] = ident

        # Top 进程（实时 CPU% = Δ(utime+stime)/Δt；Top CPU 按实时排序，Top 内存按 RSS 排序）
        procs = parse_ps(sec.get("PS", ""))
        ps_ticks = parse_ps_ticks(sec.get("PSTICKS", ""))
        ps_rows = []
        for p in procs:
            cpu_ticks = ps_ticks.get(p["pid"], 0)
            rt = self.diff.process_cpu_pct(
                "ps:%s:%d" % (self.host_id, p["pid"]), ts, cpu_ticks)
            ps_rows.append({
                "pid": p["pid"],
                "name": p["name"],
                "engine": p["pid"] == ident["pid"],   # 端口反查到的引擎进程，前端据此高亮
                "cpu_pct": rt if rt is not None else 0.0,
                "mem_pct": p["mem_pct"],
                "rss_mb": p["rss_mb"],
                "_ticks": cpu_ticks,
            })
        self.diff.prune("ps:%s:" % self.host_id, {p["pid"] for p in procs})
        # Pss（共享按比例去重的真实物理足迹）合入进程行，供内存页进程表
        pss_map = parse_pss(sec.get("PSS", ""))
        for r in ps_rows:
            r["pss_mb"] = pss_map.get(r["pid"])
        # Top CPU：实时 CPU% 并列时（如系统空闲全 0.0）按累计 CPU 时间兜底，
        # 避免列表退化为 Top 内存的副本（RSS 序）看起来"数据是假的"
        top_cpu = sorted(ps_rows, key=lambda r: (-r["cpu_pct"], -r["_ticks"], -r["rss_mb"]))[:8]
        # Top 内存按 PSS（真实物理足迹）排；内核无 smaps_rollup 时 pss=None 退按 RSS
        top_mem = sorted(ps_rows, key=lambda r: (
            -(r["pss_mb"] if r["pss_mb"] is not None else r["rss_mb"]), -r["rss_mb"], -r["cpu_pct"]))[:8]
        for r in top_cpu + top_mem:
            r.pop("_ticks", None)
        m["top"] = {"cpu": top_cpu, "mem": top_mem}

        # 内存带宽（IMC）：进 mem 块随 WS 快照直达内存页；无计数器=不支持标记
        m["mem"].update(parse_bw(sec.get("BW", ""), self._bw_unit))

        # 系统（uptime + procs，合并静态信息）
        m["sys"]["uptime_s"] = parse_uptime(sec.get("UPTIME", ""))
        m["sys"]["procs"] = _i(sec.get("PROCS", "").strip(), 0)

        # 服务
        m["service"] = parse_service(sec.get("SERVICE", ""))
        # 显示脚本实际查的那个 unit（可能来自 /proc/<pid>/cgroup 反查），配置值只作兜底。
        # 反过来写会让界面显示一个没被查过的名字（配置留空时更是直接显示空）。
        m["service"]["unit"] = m["service"].get("unit") or self.cfg.systemd_unit
        m["all_services"] = parse_all_services(sec.get("ALLSERVICES", ""))

        # 模型文件体积
        m["_model_sizes"] = parse_models(sec.get("MODELS", ""))

        self._push_ring(ts)

    def _push_ring(self, ts: float) -> None:
        m = self.metrics
        cpu = m.get("cpu", {})
        mem = m.get("mem", {})
        disk = m.get("disk", {})
        net = m.get("net", {})
        proc = m.get("process", {})
        self.ring.push("cpu", ts, cpu.get("usage_pct"))
        self.ring.push("cpu_temp", ts, cpu.get("temp_c"))
        load = cpu.get("load") or []
        for i, name in enumerate(("load_1", "load_5", "load_15")):
            self.ring.push(name, ts, load[i] if i < len(load) else None)
        self.ring.push("mem_used", ts, mem.get("used_mb"))
        self.ring.push("mem_buff_cache", ts, mem.get("buff_cache_mb"))
        self.ring.push("swap_used", ts, mem.get("swap_used_mb"))
        self.ring.push("bw_read", ts, mem.get("bw_read_mib_s"))
        self.ring.push("bw_write", ts, mem.get("bw_write_mib_s"))
        self.ring.push("disk_read", ts, disk.get("read_mb_s"))
        self.ring.push("disk_write", ts, disk.get("write_mb_s"))
        ifaces = net.get("ifaces", [])
        self.ring.push("net_rx", ts, sum(i.get("rx_mb_s", 0) for i in ifaces))
        self.ring.push("net_tx", ts, sum(i.get("tx_mb_s", 0) for i in ifaces))
        self.ring.push("proc_cpu", ts, proc.get("cpu_pct_realtime"))
        for g in m.get("gpus", []):
            idx = g.get("index", 0)
            self.ring.push("gpu_util_%d" % idx, ts, g.get("util_pct"))
            self.ring.push("gpu_mem_%d" % idx, ts, g.get("mem_used_mb"))
            self.ring.push("gpu_temp_%d" % idx, ts, g.get("temp_c"))
            self.ring.push("gpu_power_%d" % idx, ts, g.get("power_w"))
        self._last_ts = ts
