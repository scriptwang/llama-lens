"""WOL 魔法包（idlehub 移植 + 事故教训固化）。

- 魔法包严格 102 字节：6×0xFF + MAC×16。
- idlehub 事故复盘：DB 里 MAC 少录一字节（86B 包）时协议要求 102B，
  唤醒包被目标网卡静默丢弃 → 唤醒"永久失败"却无任何报错。
  因此这里：valid_mac 强制 6 字节；唤醒 API 在 MAC 缺失/非法时
  先经 SSH 探测目标网卡真实 MAC 并自动纠正（probe_mac）。
"""
import logging
import re
import socket
from typing import Iterable

log = logging.getLogger("llmlens.power.wol")

WOL_PORT = 9
BROADCAST_DEFAULT = "10.0.0.255"
BROADCAST_GLOBAL = "255.255.255.255"

RE_MAC = re.compile(r"[0-9a-fA-F]{12}")

# 探测目标网卡真实 MAC（默认路由接口；无默认路由回退 eth0）
PROBE_MAC_CMD = (
    "IF=$(ip -o route show default | awk '{print $5; exit}'); "
    "[ -n \"$IF\" ] || IF=eth0; cat /sys/class/net/$IF/address 2>/dev/null"
)

# 默认路由网卡的 IPv4 广播地址（子网路由行的 brd；与 MAC 探测同一块网卡——
# WOL 魔法包从哪块网卡发，广播就往哪个子网打，口径同源。多网卡/网桥环境取默认路由那块）
PROBE_BROADCAST_CMD = '''\
IF=$(ip -o route show default | awk '{print $5; exit}'); \
[ -n "$IF" ] || IF=eth0; \
ip -4 -o addr show dev "$IF" 2>/dev/null | \
awk '$3=="inet"{split($4,a,"/"); split(a[1],o,"."); p=a[2]; s=""; \
for(i=1;i<=4;i++){k=(p>=8*i)?8:((p>8*(i-1))?p-8*(i-1):0); \
h=2^(8-k); b=int(o[i]/h)*h+h-1; s=(s==""?b:s"."b)} print s; exit}' \
|| true'''


def valid_mac(mac) -> bool:
    m = (mac or "").replace(":", "").replace("-", "")
    return len(m) == 12 and bool(RE_MAC.fullmatch(m))


def normalize_mac(mac) -> str:
    """去分隔符 + 小写；不校验长度（校验用 valid_mac）。"""
    return (mac or "").replace(":", "").replace("-", "").strip().lower()


def magic_packet(mac) -> bytes:
    """构造 102 字节魔法包；MAC 不是 6 字节直接抛错（防 86B 包事故）。"""
    macb = bytes.fromhex(normalize_mac(mac))
    if len(macb) != 6:
        raise ValueError("MAC 必须为 6 字节（当前 %d 字节），请核对主机网卡真实 MAC" % len(macb))
    return b"\xff" * 6 + macb * 16


def send_wol(mac, extra_targets: Iterable[str] = ()) -> int:
    """向主广播地址 + 全局广播发送魔法包，返回成功发送的广播目标数。"""
    pkt = magic_packet(mac)
    targets = set(list(extra_targets) + [BROADCAST_DEFAULT, BROADCAST_GLOBAL])
    targets.discard("")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    n = 0
    try:
        for t in targets:
            try:
                s.sendto(pkt, (t, WOL_PORT))
                n += 1
            except Exception:
                log.warning("WOL 广播发送失败: %s", t)
    finally:
        s.close()
    return n
