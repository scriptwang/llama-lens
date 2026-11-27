from backend.pollers.ssh_host import (
    _gpu_bus_bits, _parent_blk, _parse_throttle, parse_apps, parse_blkinfo, parse_cpu_temp, parse_cpu_voltage,
    parse_cpufreq, parse_cpufreq_cores, parse_cpuidle,
    parse_df, parse_mount_opts, parse_lvm,
    parse_diskstats, parse_gpu, parse_loadavg, parse_lscpu, parse_memdmi, parse_meminfo,
    parse_models, parse_netdev, parse_netinfo, parse_proc, parse_ps, parse_ps_ticks,
    parse_rapl, parse_service, parse_smi_cuda, parse_stat, parse_uptime,
    split_sections,
)

GPU_LINE = ("0, NVIDIA GeForce RTX 3080, 550.54.15, 10240, 8000, 2240, 95, 80, "
            "72, 250.5, 350.0, 45, 1440, 405, 3, 11, P0, 80, 100, 0, Not Active, 9501")


def test_split_sections():
    out = split_sections("==A==\nx1\n==B==\nx2\nx3\n")
    assert out == {"A": "x1", "B": "x2\nx3"}


def test_parse_gpu():
    gpus = parse_gpu(GPU_LINE)
    assert len(gpus) == 1
    g = gpus[0]
    assert g["index"] == 0
    assert g["name"] == "NVIDIA GeForce RTX 3080"
    assert g["mem_total_mb"] == 10240
    assert g["mem_used_mb"] == 8000
    assert g["util_pct"] == 95.0
    assert g["temp_c"] == 72.0
    assert g["power_w"] == 250.5
    assert g["fan_pct"] == 45
    assert g["throttle"] == 0
    assert g["apps"] == []
    # 理论显存带宽用 clocks.max.memory（末列 9501）：DDR 实钟 2× → 19002 MT/s×320/8
    # = 760.1 GB/s；current 405 是空闲 P8 档，用它算会得 16 GB/s 垃圾（线上实锤）
    assert g["mem_clock_mhz"] == 405
    assert g["mem_clock_max_mhz"] == 9501
    assert g["bw_theoretical_gbps"] == 760.1
    assert parse_gpu("") == []
    assert parse_gpu("short, line") == []


def test_parse_gpu_bw_theoretical_2080ti_and_unknown():
    line = GPU_LINE.replace("RTX 3080", "RTX 2080 Ti").replace("9501", "7000")
    g = parse_gpu(line)[0]
    assert g["bw_theoretical_gbps"] == 616.0     # 2×7000 × 352 ÷ 8（2080 Ti 实机 max 档）
    unk = parse_gpu(GPU_LINE.replace("RTX 3080", "RTX 9999"))[0]
    assert unk["bw_theoretical_gbps"] is None    # 表外型号不猜


def test_parse_throttle():
    assert _parse_throttle("Not Active") == 0
    assert _parse_throttle("0x0000000000000001") == 1
    assert _parse_throttle("3") == 3
    assert _parse_throttle("") == 0
    assert _parse_throttle("garbage") == 0


def test_parse_smi_cuda():
    assert parse_smi_cuda("| NVIDIA-SMI 550.54.15   KMD 550.54.15    CUDA Version 12.4 |") == "12.4"
    assert parse_smi_cuda("") is None


def test_parse_apps():
    apps = parse_apps("1234, /usr/bin/llama-server, 8000")
    assert apps == [{"pid": 1234, "name": "llama-server", "mem_mb": 8000}]


def test_parse_stat():
    stat = parse_stat("cpu  1000 0 500 5000 100 0 50 0 0 0\ncpu0 500 0 250 2500 50 0 25 0 0 0\nintr 123")
    assert stat["total"] == 6650
    assert stat["idle"] == 5100  # idle + iowait
    assert stat["cores"] == {0: (3325, 2550)}


def test_parse_meminfo():
    mem = parse_meminfo(
        "MemTotal:       32768000 kB\nMemFree:         2048000 kB\n"
        "MemAvailable:   16384000 kB\nBuffers:          512000 kB\n"
        "Cached:          8192000 kB\nSwapTotal:       4096000 kB\nSwapFree:        4096000 kB\n")
    assert mem["total_mb"] == 32000
    assert mem["used_mb"] == 21500
    assert mem["swap_used_mb"] == 0


def test_parse_loadavg_uptime():
    assert parse_loadavg("0.52 1.01 1.76 2/310 12345") == [0.52, 1.01, 1.76]
    assert parse_uptime("123456.78 999999.0") == 123456.78
    assert parse_uptime("") is None


def test_parse_netdev_excludes_virtual():
    net = parse_netdev(
        "Inter-|   Receive\n"
        "  eth0: 123456789 0 3 5 0 0 0 0 987654321 0 1 7 0 0 0 0 0 0\n"
        "    lo: 1000 0 0 0 0 0 0 0 1000 0 0 0 0 0 0 0 0 0\n"
        " docker0: 500 0 0 0 0 0 0 0 600 0 0 0 0 0 0 0 0 0\n"
        "   fwbr1000i0: 500 0 0 0 0 0 0 0 600 0 0 0 0 0 0 0 0 0\n"
        "   fwln1000i0: 500 0 0 0 0 0 0 0 600 0 0 0 0 0 0 0 0 0\n"
        "   fwpr1000p0: 500 0 0 0 0 0 0 0 600 0 0 0 0 0 0 0 0 0\n"
        "   vnet0: 500 0 0 0 0 0 0 0 600 0 0 0 0 0 0 0 0 0\n"
        "   vmbr0: 700 0 0 0 0 0 0 0 800 0 0 0 0 0 0 0 0 0\n")
    # PVE 防火墙 tap 对（fwbr/fwln/fwpr）与 vnet 全滤；vmbr0 桥保留（宿主逻辑口）
    assert [i["name"] for i in net] == ["eth0", "vmbr0"]
    assert net[0]["rx_bytes"] == 123456789
    assert net[0]["tx_bytes"] == 987654321
    # 累计错误/丢包（/proc/net/dev rx errs=2 drop=3 · tx errs=10 drop=11）
    assert (net[0]["rx_errs"], net[0]["rx_drop"]) == (3, 5)
    assert (net[0]["tx_errs"], net[0]["tx_drop"]) == (1, 7)
    assert net[1]["rx_errs"] == 0


def test_parse_netinfo():
    r = parse_netinfo(
        "eth0|up|1000|1500|f0:de:bc:9a:78:56|e1000e|0000:00:1f.6\n"
        "vmbr0|up||1500|aa:bb:cc:dd:ee:ff||\n"
        "eth1|down|-1|1500|f0:de:bc:9a:78:57||\n"
        "IP|eth0|10.0.0.20/24\n"
        "IP|eth0|10.0.0.21/24\n"
        "IP|vmbr0|10.0.0.10/24\n")
    assert r["eth0"]["speed_mbps"] == 1000 and r["eth0"]["state"] == "up"
    assert r["eth0"]["mac"] == "f0:de:bc:9a:78:56"
    assert r["eth0"]["driver"] == "e1000e" and r["eth0"]["pci"] == "0000:00:1f.6"
    assert r["eth0"]["ips"] == ["10.0.0.20/24", "10.0.0.21/24"]
    assert r["vmbr0"]["speed_mbps"] is None      # 桥无 speed：不编
    assert r["vmbr0"]["driver"] is None          # 虚拟口无 device：不编驱动
    assert r["eth1"]["speed_mbps"] is None       # down 卡报 -1：钳掉
    assert r["vmbr0"]["ips"] == ["10.0.0.10/24"]
    assert r["eth1"]["ips"] == []


def test_parse_blkinfo():
    # /sys/class/block：整盘+分区都在（分区无 device/model）
    r = parse_blkinfo(
        "nvme0n1|Samsung SSD 980 PRO |2000409264|0\n"
        "nvme0n1p2||1907849216|0\n"
        "sda|WDC WD40EFRX-68N |7814037168|1\n")
    assert r["nvme0n1"]["model"] == "Samsung SSD 980 PRO"
    assert r["nvme0n1"]["rotational"] is False
    assert abs(r["nvme0n1"]["size_gb"] - 953.9) < 1   # 2TB 裸容量 953.9 GiB（931 是可用分区口径）
    assert r["nvme0n1p2"]["model"] is None            # 分区进账本（未分区 vs 已分区的依据）
    assert r["sda"]["rotational"] is True


def test_parse_diskstats():
    d = parse_diskstats(
        " 259       0 nvme0n1 1000 0 50000 200 2000 0 80000 400 0 600 0 0 0\n"
        "   8       0 sda 100 0 5000 20 2000 0 8000 40 0 60 0 0 0 0\n")
    assert d["sectors_read"] == 55000 and d["sectors_written"] == 88000
    by = {x["name"]: x for x in d["devices"]}
    assert by["nvme0n1"]["r_sect"] == 50000 and by["nvme0n1"]["ticks"] == 600
    assert by["sda"]["reads"] == 100 and by["sda"]["writes"] == 2000


def test_parse_df():
    # df -B1 --output=source,target,fstype,size,used,avail,pcent,ipcent 的真实列序
    mounts = parse_df(
        "Filesystem     Target     Type  Size  Used Avail Use% IUse%\n"
        "/dev/nvme0n1p2 /          ext4  100000000000 50000000000 50000000000  50% 5%\n"
        "tmpfs          /dev/shm   tmpfs 64000000 1000 63999000  1% -\n")
    assert len(mounts) == 2
    assert mounts[0]["mount"] == "/"
    assert mounts[0]["device"] == "/dev/nvme0n1p2"
    assert mounts[0]["fs_type"] == "ext4"
    assert mounts[0]["use_pct"] == 50.0
    assert mounts[0]["inode_pct"] == 5.0
    assert abs(mounts[0]["size_gb"] - 93.1) < 0.1
    # tmpfs 的 ipcent 是 "-"：无 inode_pct 字段，不编 0
    assert "inode_pct" not in mounts[1]


def test_parse_mount_opts():
    opts = parse_mount_opts(
        "/dev/nvme0n1p2 / ext4 rw,relatime 0 0\n"
        "proc /proc proc rw,nosuid 0 0\n"
        "pool/data /pool zfs rw,xattr,posixacl 0 0\n")
    assert opts["/"] == "rw,relatime"
    assert opts["/pool"] == "rw,xattr,posixacl"


def test_parent_blk():
    assert _parent_blk("/dev/nvme0n1p2") == "nvme0n1"
    assert _parent_blk("/dev/sda1") == "sda"
    assert _parent_blk("/dev/mmcblk0p1") == "mmcblk0"
    assert _parent_blk("/dev/vdb") == "vdb"
    # LVM/ZFS 映射不了：原样返回（cycle 侧查不到 blk 就不标，不编）
    assert _parent_blk("/dev/mapper/pve-root") == "pve-root"


def test_parse_lvm():
    # pve 实形（--nosuffix --units=b）：单 PV VG 可归属；跨盘 VG parents 两个，cycle 侧不归属
    r = parse_lvm(
        "  /dev/nvme0n1p3 pve    966367641600 21474836480\n"
        "  /dev/sdd1      vg_hdd 2000325779968 2000325779968\n"
        "  /dev/sdb1      bigvg  12000000000000 6000000000000\n"
        "  /dev/sdc1      bigvg  11000000000000 5500000000000\n")
    assert r["pve"]["parents"] == ["nvme0n1"]
    assert r["pve"]["pv_bytes"] == 966367641600
    assert r["pve"]["free_bytes"] == 21474836480
    assert r["vg_hdd"]["parents"] == ["sdd"]          # 全空闲 PV：alloc=0
    assert r["bigvg"]["parents"] == ["sdb", "sdc"]    # 跨盘 VG
    assert r["bigvg"]["free_bytes"] == 11500000000000
    assert parse_lvm("") == {}                        # 无 LVM/无 pvs：空段
    assert parse_lvm("  WARNING: foo\n") == {}


def test_parse_proc():
    from backend.diff import DiffEngine
    diff = DiffEngine()
    diff.process_cpu_pct("proc:h:1234", 1.0, 0)  # 建立基线
    proc = parse_proc(
        "P:1234\n100 50 2000000\nVmRSS:\t 102400 kB\nVmSize:\t 2048000 kB\n"
        "Threads:\t32\n12.5 3.2 01:02:03\n/usr/bin/llama-server -m /models/qwen.gguf\n",
        diff, 2.0, "h")
    assert proc["found"] is True
    assert proc["pid"] == 1234
    assert proc["rss_mb"] == 100
    assert proc["vsz_mb"] == 2000
    assert proc["threads"] == 32
    assert proc["cpu_pct_lifetime"] == 12.5
    assert proc["elapsed"] == "01:02:03"
    assert proc["cmdline"] == "/usr/bin/llama-server -m /models/qwen.gguf"
    assert parse_proc("", diff, 2.0, "h") == {"found": False}


def test_parse_ps_with_space_name():
    procs = parse_ps("1234 llama-server 12.5 3.2 102400\n5678 my proc 1.0 0.5 51200")
    assert procs[0] == {"pid": 1234, "name": "llama-server", "cpu_pct_lifetime": 12.5,
                        "mem_pct": 3.2, "rss_mb": 100}
    assert procs[1]["name"] == "my proc"


def test_parse_ps_ticks():
    ticks = parse_ps_ticks("1234 100 50\n5678 10 5\nbad line")
    assert ticks == {1234: 150, 5678: 15}


def test_parse_service():
    svc = parse_service(
        "Description=llama server\nActiveState=active\nSubState=running\n"
        "CPUUsageNSec=123456789012345\nMemoryCurrent=1073741824\n"
        "MemoryPeak=2147483648\nNTasks=32\n")
    assert svc["active"] == "active (running)"
    assert svc["memory"] == "1.0G"
    assert svc["memory_peak"] == "2.0G"
    assert svc["tasks"] == 32


def test_parse_models():
    m = parse_models("-rw-r--r-- 1 root root 27320000000 Sep  1 10:00 /models/qwen.gguf")
    assert m == {"/models/qwen.gguf": 27320000000}


def test_parse_cpufreq():
    # CUR=全核当前最高频，MAX=boost 上限
    assert parse_cpufreq("CUR 3500.000\nMAX 4400\n") == (3500.0, 4400.0)
    # CUR 缺失（arm64/部分 VM 无 cpu MHz）→ 不把 MAX 误当 CUR
    assert parse_cpufreq("CUR \nMAX 4400\n") == (None, 4400.0)
    # MAX 缺失（容器/VM 无 cpufreq sysfs）
    assert parse_cpufreq("CUR 800.000\nMAX \n") == (800.0, None)
    # 空段 / 空行：两项都缺
    assert parse_cpufreq("") == (None, None)
    assert parse_cpufreq("\n\n") == (None, None)
    # 脏行（非数字）→ None，不抛错
    assert parse_cpufreq("CUR N/A\nMAX bad\n") == (None, None)
    # split_sections 集成：段间串扰正确
    secs = split_sections("==CPUFREQ==\nCUR 3300.000\nMAX 4400\n==MEM==\nMemTotal: 1\n")
    assert parse_cpufreq(secs["CPUFREQ"]) == (3300.0, 4400.0)


def test_parse_cpu_temp():
    out = parse_cpu_temp("Package id 0|58000\nCore 0|55000\nCore 1|61000\n")
    assert out["package"] == 58.0
    assert out["cores"] == [55.0, 61.0]


def test_parse_cpu_temp_multi_socket_takes_max_package():
    out = parse_cpu_temp("Package id 0|58000\nPackage id 1|63000\nCore 0|50000\n")
    assert out["package"] == 63.0


def test_parse_cpu_temp_amd_tctl_priority_and_fallbacks():
    # AMD（0723348）：Tctl = BIOS 显示温度（=Tdie+热偏移）优先，Tdie 兜底
    assert parse_cpu_temp("Tdie|71000\nTctl|69000\n")["package"] == 69.0
    assert parse_cpu_temp("Tdie|71000\n")["package"] == 71.0
    # 无任何汇总传感器才退最高核温
    assert parse_cpu_temp("Core 0|55000\nCore 1|61000\n")["package"] == 61.0


def test_parse_cpu_temp_empty():
    out = parse_cpu_temp("")
    assert out["package"] is None
    assert out["cores"] == []


def test_parse_rapl():
    out = parse_rapl("D intel-rapl:0 1000000000 2147483648\nLIMIT 65000000\n")
    assert out["pkg"] == [("intel-rapl:0", 1000000000.0, 2147483648.0)]
    assert out["sub"] == []
    assert out["limit_w"] == 65.0


def test_parse_rapl_multi_socket_and_subdomains():
    # package 域（intel-rapl:N）与子域（intel-rapl:N:M）分组；多 socket 各自成条
    out = parse_rapl(
        "D intel-rapl:0 100 999\nD intel-rapl:1 200 999\nD intel-rapl:0:0 50 999\nLIMIT 1000\n")
    assert [d[0] for d in out["pkg"]] == ["intel-rapl:0", "intel-rapl:1"]
    assert [d[0] for d in out["sub"]] == ["intel-rapl:0:0"]
    assert out["limit_w"] == 0.001


def test_parse_rapl_empty_lines_tolerated():
    # 无 RAPL 的平台：LIMIT 空值行、无 D 行
    out = parse_rapl("\nLIMIT \n")
    assert out["pkg"] == []
    assert out["sub"] == []
    assert out["limit_w"] is None


def test_parse_memdmi():
    section = (
        "S2|Size: 32 GB\nS2|Type: DDR4\nS2|Speed: 2533 MT/s\n"
        "S2|Manufacturer: SK Hynix\nS2|Locator: DIMM_A1\nS2|Form Factor: DIMM\n"
        "S2|Configured Memory Clock Speed: 2533 MT/s\n"
        "S4|Size: 32 GB\nS4|Type: DDR4\nS4|Speed: 2533 MT/s\n"
        "S4|Manufacturer: Samsung\nS4|Locator: DIMM_B1\nS4|Form Factor: DIMM\n"
    )
    out = parse_memdmi(section)
    assert len(out["dimms"]) == 2
    assert out["channels"] == 2
    d0 = out["dimms"][0]
    assert d0["size"] == "32 GB" and d0["type"] == "DDR4"
    assert d0["locator"] == "DIMM_A1"
    assert d0["configured_speed"] == "2533 MT/s"


def test_parse_memdmi_named_empty_kept_unnamed_folded():
    # 有空槽位名的空槽保留（展示拓扑）；BIOS 不给槽名的（无 Locator / "NO DIMM"）
    # 折叠为一条 unnamed 计数记录——2080ai 实测 20 条 "Locator: NO DIMM" 幽灵刷屏
    sec = ("S1|Size: No Module Installed\nS1|Type: Unknown\nS1|Locator: Ch0-A0\n"
           "S2|Size: No Module Installed\nS2|Locator: NO DIMM\n"
           "S3|Size: No Module Installed\nS3|Locator: NO DIMM\n"
           "S4|Size: No Module Installed\nS4|Locator: NO DIMM\n"
           "S5|Size: 32 GB\nS5|Type: DDR4\nS5|Speed: 2533 MT/s\nS5|Locator: DIMM_A1\n")
    out = parse_memdmi(sec)
    assert len(out["dimms"]) == 3            # 命名空槽 + 实插 + 折叠行
    assert out["dimms"][0]["empty"] is True and out["dimms"][0]["locator"] == "Ch0-A0"
    assert out["dimms"][1]["empty"] is False
    fold = out["dimms"][2]
    assert fold["empty"] and fold["unnamed"] and fold["count"] == 3
    assert out["channels"] == 1
    assert "1 条实插" in out["summary"]


def test_parse_memdmi_empty_section():
    out = parse_memdmi("")
    assert out["dimms"] == []
    assert "未读取到" in out["summary"]


def test_parse_memdmi_part_serial_bandwidth():
    """型号/编号/位宽 + 理论带宽 = 通道 × 有效MT/s × 位宽/8（tvai 真实数据）。"""
    section = (
        "S2|Size: 32 GB\nS2|Type: DDR4\nS2|Speed: 2533 MT/s\nS2|Data Width: 64 bits\n"
        "S2|Manufacturer: SK Hynix\nS2|Locator: Controller0-ChannelA-DIMM1\n"
        "S2|Part Number: HMAA4GU6AFR8N       \nS2|Serial Number: 60DCE9BE\n"
        "S2|Configured Memory Speed: 2533 MT/s\n"
        "S5|Size: 32 GB\nS5|Type: DDR4\nS5|Speed: 2533 MT/s\nS5|Data Width: 64 bits\n"
        "S5|Manufacturer: SK Hynix\nS5|Locator: Controller1-ChannelA-DIMM1\n"
        "S5|Part Number: HMAA4GU6AFR8N       \nS5|Serial Number: 63DCEAF4\n"
        "S5|Configured Memory Speed: 2533 MT/s\n"
    )
    out = parse_memdmi(section)
    d0 = out["dimms"][0]
    assert d0["part"] == "HMAA4GU6AFR8N"  # 尾部空格已 strip
    assert d0["serial"] == "60DCE9BE"
    # SPD 额定查表：该条 BIOS 把 Speed 也写成 2533，表里厂标 2666 补进 rated_mtps
    assert d0["rated_mtps"] == 2666
    # 理论带宽仍按实际运行档位：2 通道 × 2533 MT/s × 8 B = 40.5 GB/s
    assert out["bandwidth_gbps"] == 40.5
    assert "HMAA4GU6AFR8N" not in out["summary"]  # 摘要不带型号（明细走 dimms）


def test_parse_memdmi_bandwidth_downclock():
    """额定 3200 / 实跑 2533：带宽按 Configured（实际档位）算。"""
    section = (
        "S1|Size: 16 GB\nS1|Type: DDR4\nS1|Speed: 3200 MT/s\nS1|Data Width: 64 bits\n"
        "S1|Configured Memory Speed: 2533 MT/s\n"
        "S2|Size: 16 GB\nS2|Type: DDR4\nS2|Speed: 3200 MT/s\nS2|Data Width: 64 bits\n"
        "S2|Configured Memory Speed: 2533 MT/s\n"
    )
    out = parse_memdmi(section)
    assert out["bandwidth_gbps"] == 40.5


def test_parse_memdmi_bandwidth_unknown_width_defaults_64():
    section = (
        "S1|Size: 8 GB\nS1|Type: DDR3\nS1|Speed: 1333 MT/s\nS1|Data Width: Unknown\n"
        "S2|Size: 8 GB\nS2|Type: DDR3\nS2|Speed: 1333 MT/s\nS2|Data Width: Unknown\n"
    )
    out = parse_memdmi(section)
    assert out["bandwidth_gbps"] == 21.3  # 2 × 1333 × 8 / 1000


def test_parse_cpu_voltage():
    assert parse_cpu_voltage("") is None
    assert parse_cpu_voltage("coretemp in1_input 0\n") is None  # 0 视为无读数
    assert parse_cpu_voltage("nct6775 in0_input 1208\nnct6775 in1_input 3312\n") == 1.208


def test_static_cmd_memdmi_awk_renders():
    """STATIC_CMD 不经 .format，但 awk 正则必须匹配新旧两种 Configured 字段名。"""
    from backend.pollers.ssh_host import STATIC_CMD
    assert "Configured Memory (Clock )?Speed" in STATIC_CMD
    assert "Part Number" in STATIC_CMD and "Serial Number" in STATIC_CMD


def test_batch_cmd_renders_with_cpuvolt():
    """BATCH_CMD 是 .format 模板：新增 CPUVOLT 段不得引入未转义占位符。"""
    from backend.pollers.ssh_host import BATCH_CMD
    rendered = BATCH_CMD.format(df_mounts="/", engine_port=8080,
                                process_cmdline_q="x", process_name_q="x",
                                systemd_unit_q="x", bw_cmd="")
    assert "==CPUVOLT==" in rendered


def test_parse_memdmi_ecc_width_clamped_to_64():
    """2080ai 实测：BIOS 把 ECC 的 Data Width 报成 72 bits；带宽按可用 64 位计。"""
    sec = "".join(
        "S%d|Size: 32 GB\nS%d|Type: DDR3\nS%d|Speed: 1333 MT/s\n"
        "S%d|Data Width: 72 bits\nS%d|Locator: DIMM_%s1\n"
        "S%d|Configured Memory Speed: 1333 MT/s\n" % (
            0x40 + i, 0x40 + i, 0x40 + i, 0x40 + i, 0x40 + i, "ABCD"[i], 0x40 + i)
        for i in range(4))
    d = parse_memdmi(sec)
    assert d["channels"] == 4
    assert d["bandwidth_gbps"] == round(4 * 1333 * 64 / 8 / 1000.0, 1)  # 42.7


def test_parse_gpu_bw_none_without_max_clock():
    # 老驱动/旧查询没有 clocks.max.memory（21 列）：理论带宽 None，不拿空闲 current 凑数
    g = parse_gpu(GPU_LINE.rsplit(", 9501", 1)[0])[0]
    assert g["mem_clock_max_mhz"] is None
    assert g["bw_theoretical_gbps"] is None


def test_parse_memdmi_rated_unknown_part_no_override():
    # 表外型号不猜：无 rated_mtps，额定列退回 SMBIOS Speed 原值
    sec = ("S1|Size: 32 GB\nS1|Type: DDR4\nS1|Speed: 1333 MT/s\n"
           "S1|Locator: DIMM_A1\nS1|Part Number: M392B4G70BEB-YH9\n")
    d0 = parse_memdmi(sec)["dimms"][0]
    assert "rated_mtps" not in d0
    assert d0["speed"] == "1333 MT/s"


def test_parse_memdmi_ghost_empty_count_overridden():
    """2080ai：BIOS 编造 20 条无名空槽记录；物理 8 槽按在插型号查表，
    折叠行计数 = 8-4=4，不取垃圾记录数。"""
    lines = []
    i = 1
    for loc in ("DIMM_A1", "DIMM_B1", "DIMM_C1", "DIMM_D1"):
        lines.append("S%d|Size: 32 GB\nS%d|Type: DDR3\nS%d|Speed: 1333 MT/s\nS%d|Locator: %s\nS%d|Part Number: M392B4G70BEB-YH9\n" % (i, i, i, i, loc, i))
        i += 1
    for _ in range(20):
        lines.append("S%d|Size: No Module Installed\nS%d|Locator: NO DIMM\n" % (i, i))
        i += 1
    out = parse_memdmi("".join(lines))
    fold = [d for d in out["dimms"] if d.get("unnamed")]
    assert len(fold) == 1 and fold[0]["count"] == 4
    assert sum(1 for d in out["dimms"] if not d["empty"]) == 4


def test_echo_markers_quoted_for_zsh():
    """dev.lan 实踩：zsh 对未引号 `==X==` 做 equals 展开并中断命令行，
    所有采集段蒸发。采集命令的 echo 标记必须带引号（bash/sh 无害）。"""
    from backend.pollers import ssh_host as sh
    for name in ("BATCH_CMD", "STATIC_CMD"):
        cmd = getattr(sh, name)
        assert "echo ==" not in cmd, name
        assert cmd.count("echo '==") >= 5, name


# ---- 每核频率 / cpuidle / Blackwell 位宽 ----

def test_parse_cpufreq_cores():
    sec = "CUR 4400\nMAX 4400\nCORES 800 4400 4400 800 \n"
    assert parse_cpufreq_cores(sec) == [800.0, 4400.0, 4400.0, 800.0]
    assert parse_cpufreq_cores("CUR 800\nMAX 4400\n") == []     # 无 cpufreq sysfs
    assert parse_cpufreq_cores("CORES \n") == []
    assert parse_cpufreq_cores("CORES 800 bad 4400\n") == [800.0, 4400.0]


def test_parse_cpuidle():
    sec = "S POLL 0 12345\nS C6 170 999999999\nS bogus 1\n"
    st = parse_cpuidle(sec)
    assert st == [{"name": "POLL", "latency_us": 0.0, "time_us": 12345.0},
                  {"name": "C6", "latency_us": 170.0, "time_us": 999999999.0}]
    assert parse_cpuidle("") == []


def test_gpu_bus_bits_blackwell():
    # 5070 Ti 实测踩点：查表缺 Blackwell 时理论带宽显示「—」
    assert _gpu_bus_bits("NVIDIA GeForce RTX 5070 Ti") == 256
    assert _gpu_bus_bits("NVIDIA GeForce RTX 5090") == 512
    assert _gpu_bus_bits("NVIDIA GeForce RTX 5070") == 192
    assert _gpu_bus_bits("NVIDIA GeForce RTX 5060") == 128
    assert _gpu_bus_bits("NVIDIA GeForce RTX 4070 Ti") == 192   # 后缀匹配不被基础型号截胡


LSCPU_12400F = """Architecture:                            x86_64
Vendor ID:                               GenuineIntel
CPU family:                              6
Model:                                   151
Thread(s) per core:                      2
Core(s) per socket:                      6
Socket(s):                               1
Stepping:                                5
Flags:                                   fpu vme de pse aes avx avx2 fma sse4_2 bmi2 vmx
Virtualization:                          VT-x
L1d cache:                               288 KiB (6 instances)
L1i cache:                               192 KiB (6 instances)
L2 cache:                                7.5 MiB (6 instances)
L3 cache:                                18 MiB (1 instance)
"""


def test_parse_lscpu_static_and_flags_full():
    r = parse_lscpu(LSCPU_12400F)
    assert r["vendor"] == "GenuineIntel" and r["family"] == "6"
    assert r["cpumodel"] == "151" and r["stepping"] == "5"
    assert r["sockets"] == 1 and r["cores_per_socket"] == 6 and r["threads_per_core"] == 2
    assert r["cache"]["l1d"] == "288 KiB (6 instances)" and r["cache"]["l3"] == "18 MiB (1 instance)"
    # Model name 行被 grep 排除；Model: 才是编号——别混
    assert "model name" not in str(r)
    # Flags 全量入库（用户口径「写全」）：原序逐位保留，不做挑选
    assert r["flags"] == ["fpu", "vme", "de", "pse", "aes", "avx", "avx2", "fma", "sse4_2", "bmi2", "vmx"]
    assert r["virt"] == "VT-x"


def test_parse_lscpu_virt_fallback_from_flags():
    r = parse_lscpu("Flags: fpu avx512f svm\n")
    assert r["flags"] == ["fpu", "avx512f", "svm"]
    # 无 Virtualization 行 → flags 兜底（svm → AMD-V）
    assert r["virt"] == "AMD-V"


def test_parse_lscpu_empty_no_fabrication():
    assert parse_lscpu("") == {}
    r = parse_lscpu("Architecture: x86_64\n")
    assert r == {"arch": "x86_64"}
