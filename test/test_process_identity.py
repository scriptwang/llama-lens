"""进程身份以引擎端口为准：ss 反查 pid、cgroup 反查 unit、留空字段由运行时回填。

这套机制取代的是「把 process_name / systemd_unit / log_unit 写死在主机表里」——
写死的值会随引擎更换、服务改名而过期，表现为进程卡找不到进程、日志 Tab 查别人的单元。
"""
import os
import shutil
import socket
import subprocess
import types

import pytest

from backend.config import HostConfig, LogCfg, LlamaCfg, SshCfg, EngineCfg
from backend.monitor import HostMonitor
from backend.pollers.log_poller import LogPoller
from backend.pollers.ssh_host import BATCH_CMD, parse_pidmeta, split_sections


def _cfg(**kw):
    base = dict(
        id="h1", name="H1",
        llama=LlamaCfg(),
        ssh=SshCfg(host="10.0.0.1", user="root", password="x"),
        engine=EngineCfg(type="auto", host="10.0.0.1", port=8080),
        process_name="", process_cmdline="", systemd_unit="",
        log=LogCfg(source="journal", unit=""),
    )
    base.update(kw)
    return HostConfig(**base)


# ---- parse_pidmeta ----

PIDMETA = """PID:4242
strata-host
/opt/strata/bin/strata-host
EXE:/opt/strata/bin/strata-host
CG:0::/system.slice/strata-iq3-2p.service
SVC:strata-iq3-2p.service
PSRC:port"""


def test_parse_pidmeta_reads_where_identity_came_from():
    ident = parse_pidmeta(PIDMETA)
    assert ident["pid"] == 4242
    assert ident["comm"] == "strata-host"
    assert ident["argv0"] == "/opt/strata/bin/strata-host"
    # exe 来自 /proc/<pid>/exe：内核记的绝对路径，新建服务向导的 ExecStart 用它
    assert ident["exe"] == "/opt/strata/bin/strata-host"
    assert ident["unit"] == "strata-iq3-2p.service"
    assert ident["psrc"] == "port"
    assert ident["unit_source"] == "cgroup"


def test_parse_pidmeta_relative_argv0_is_not_mistaken_for_a_path():
    """argv[0] 可以是 ./foo 或被改名；exe 才是绝对路径。二者不能混用。"""
    ident = parse_pidmeta("PID:7\nbasalt\n./basalt-host\nEXE:/share/AI/basalt/bin/basalt-host\n")
    assert ident["argv0"] == "./basalt-host"
    assert ident["exe"] == "/share/AI/basalt/bin/basalt-host"


def test_parse_pidmeta_missing_exe_is_harmless():
    """无权限读 /proc/<pid>/exe（非属主）时不能编造路径。"""
    ident = parse_pidmeta("PID:7\nbasalt\n./basalt-host\nEXE:\n")
    assert ident["exe"] == ""


def test_parse_pidmeta_empty_section_is_harmless():
    """引擎没在监听 / systemctl 不可用：不能抛错，也不能编造身份。"""
    ident = parse_pidmeta("")
    assert ident["pid"] is None and ident["unit"] == "" and ident["comm"] == ""


# ---- BATCH_CMD 占位符与空值 ----

def test_batch_cmd_formats_with_empty_identity():
    """字段留空必须能拼出脚本，且空值判断走 shlex.quote 后的 ''（不是 "''"）。"""
    import shlex
    cmd = BATCH_CMD.format(
        engine_port=8080,
        process_name_q=shlex.quote(""),
        process_cmdline_q=shlex.quote(""),
        systemd_unit_q=shlex.quote(""),
        df_mounts="/",
        bw_cmd="",                 # 内存带宽段由 _detect_bw 按平台注入；无 IMC 则空
    )
    assert "PORT=\"8080\"" in cmd
    assert "[ -n '' ]" in cmd                       # 判空走这里，恒为假 → 不做名字匹配
    assert 'pgrep -x \'\'' not in cmd.split("echo '==PROC=='")[0]
    assert "ss -ltnp" in cmd                        # 端口优先
    assert "/proc/$PID/cgroup" in cmd               # unit 来自 cgroup，不靠表单


@pytest.mark.skipif(shutil.which("ss") is None, reason="被测脚本依赖 ss")
def test_port_lookup_finds_the_process_listening_on_the_port():
    """真跑一段 PROC 段：谁监听端口就该被认出来（pid 是本测试进程）。

    这是对机制的直接验证，不是对字符串的验证：脚本、ss、/proc 三者都要成立。
    """
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        import shlex
        # 跑的是生产同一份模板（不是抄一份），并用生产同款解析：
        # 脚本、ss、/proc、split_sections、parse_pidmeta 一条链都要成立
        script = BATCH_CMD.format(
            engine_port=port, process_name_q=shlex.quote(""),
            process_cmdline_q=shlex.quote(""), systemd_unit_q=shlex.quote(""),
            df_mounts="/", bw_cmd="")
        out = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                             timeout=60).stdout
        sec = split_sections(out)
        assert "PIDMETA" in sec, out[:400]
        ident = parse_pidmeta(sec["PIDMETA"])
        assert ident["pid"] == os.getpid(), sec["PIDMETA"]
        assert ident["psrc"] == "port"
        assert ident["comm"]                                    # 本进程名
        # exe 是内核记的绝对路径（新建服务向导把它写进 ExecStart）：这里就是跑测试的 python
        assert ident["exe"].startswith("/") and os.path.exists(ident["exe"])
        assert "python" in os.path.basename(ident["exe"])
        # 同一个 pid 也喂给了进程指标段（P:<pid>），不是只喂给身份段
        assert sec["PROC"].strip().startswith("P:%d" % os.getpid())
    finally:
        srv.close()


# ---- HostMonitor 回填 journal unit ----

class _SpyLogPoller:
    def __init__(self):
        self.got = []

    def set_unit(self, unit):
        self.got.append(unit)
        return True


def _fake_monitor(cfg, identity, engine=None):
    m = types.SimpleNamespace()
    m.cfg = cfg
    m.ssh_poller = types.SimpleNamespace(identity=identity)
    m.engine = engine or types.SimpleNamespace()
    m._identity_key = None
    return m


def test_journal_unit_follows_discovered_unit():
    cfg = _cfg()
    lp = _SpyLogPoller()
    m = _fake_monitor(cfg, {"pid": 1, "unit": "strata-iq3-2p.service", "psrc": "port",
                            "comm": "strata-host", "unit_source": "cgroup"},
                      engine=types.SimpleNamespace(log_poller=lp))
    HostMonitor._apply_process_identity(m)
    assert lp.got == ["strata-iq3-2p"]      # journalctl -u 用不带 .service 的名字


def test_configured_unit_is_never_overwritten():
    """人显式填了 unit 就以人为准，反查结果只用于体检对照。"""
    cfg = _cfg(log=LogCfg(source="journal", unit="my-unit"))
    lp = _SpyLogPoller()
    m = _fake_monitor(cfg, {"pid": 1, "unit": "other.service", "psrc": "port",
                            "unit_source": "config"},
                      engine=types.SimpleNamespace(log_poller=lp))
    HostMonitor._apply_process_identity(m)
    assert lp.got == []
    assert cfg.log.unit == "my-unit"


def test_no_unit_no_change():
    """端口上没进程（引擎没起）：什么都不动，也不能清空已有配置。"""
    cfg = _cfg()
    lp = _SpyLogPoller()
    m = _fake_monitor(cfg, {}, engine=types.SimpleNamespace(log_poller=lp))
    HostMonitor._apply_process_identity(m)
    assert lp.got == [] and cfg.log.unit == ""


def test_non_systemd_process_leaves_journal_alone():
    """进程不在 systemd 里（裸跑）：cgroup 反查不到 unit，就什么都不改。"""
    cfg = _cfg()
    lp = _SpyLogPoller()
    m = _fake_monitor(cfg, {"pid": 7, "comm": "python3", "psrc": "port", "unit": ""},
                      engine=types.SimpleNamespace(log_poller=lp))
    HostMonitor._apply_process_identity(m)
    assert lp.got == [] and cfg.log.unit == ""


# ---- LogPoller 换 unit 要重连 ----

def test_log_poller_set_unit_updates_cfg_and_is_idempotent():
    cfg = _cfg()
    lp = LogPoller(cfg, ssh=None, events=None, ring=None)
    assert lp.set_unit("strata-iq3-2p") is True
    assert cfg.log.unit == "strata-iq3-2p"
    assert lp.set_unit("strata-iq3-2p") is False   # 同值不重连
    assert lp.set_unit("") is False                # 空值不改任何东西
    assert cfg.log.unit == "strata-iq3-2p"
