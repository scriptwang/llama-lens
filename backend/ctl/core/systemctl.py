import threading

from ..ssh_pool import exec_cmd

_cache = {}
_lock = threading.Lock()


def cmd_prefix(client, host_id: int) -> str:
    """root 返回 ''，非 root 返回 'sudo -n '（按主机缓存）"""
    with _lock:
        if host_id in _cache:
            return _cache[host_id]
    code, out, _ = exec_cmd(client, "id -u")
    prefix = "" if out.strip() == "0" else "sudo -n "
    with _lock:
        _cache[host_id] = prefix
    return prefix


def forget(host_id: int) -> None:
    """主机凭证变更/删除时清 prefix 缓存：换用户名后 root 判定可能反转，
    旧前缀会让 systemctl 全部以错误权限执行（sudo -n 失败或裸 systemctl 无权限）。"""
    with _lock:
        _cache.pop(host_id, None)


def systemctl(client, host_id: int, verb: str, unit: str = "", timeout: int = None):
    cmd = f"{cmd_prefix(client, host_id)}systemctl {verb}" + (f" {unit}" if unit else "")
    return exec_cmd(client, cmd, timeout=timeout)
