"""ctl scanner：systemctl 时间戳解析（服务卡片「创建/最近启动」的数据源）。"""
from datetime import datetime, timezone

from backend.ctl.core.scanner import parse_unit_timestamp


def test_empty_is_none():
    assert parse_unit_timestamp("") is None
    assert parse_unit_timestamp(None) is None
    assert parse_unit_timestamp("   ") is None


def test_utc_formattted_string():
    # scanner 用 TZ=UTC 跑 systemctl，输出形如 "Sat 2026-11-15 02:00:00 UTC"
    epoch = parse_unit_timestamp("Sat 2026-11-15 02:00:00 UTC")
    assert epoch == int(datetime(2026, 11, 15, 2, 0, 0, tzinfo=timezone.utc).timestamp())


def test_bare_datetime_falls_back_to_utc():
    epoch = parse_unit_timestamp("2026-11-15 02:00:00")
    assert epoch == int(datetime(2026, 11, 15, 2, 0, 0, tzinfo=timezone.utc).timestamp())


def test_garbage_is_none_not_exception():
    assert parse_unit_timestamp("N/A") is None
    assert parse_unit_timestamp("not a timestamp at all") is None


# ---------------------------------------------------------------------------
# _unit_detail 命令构造回归（stat 的 %Y 曾被 Python % 格式化吃掉 → 500）
# ---------------------------------------------------------------------------

class _FakeClient:
    pass


def test_unit_detail_stat_cmd_renders_literal_pct_y(monkeypatch):
    from backend.ctl.core import scanner

    cmds = []

    def fake_exec_cmd(client, command, timeout=None):
        cmds.append(command)
        if "systemctl show" in command:
            assert "-p ExecMainStartTimestamp" in command
            return 0, ("ActiveState=active\nSubState=running\nUnitFileState=enabled\n"
                       "FragmentPath=/etc/systemd/system/nginx.service\n"
                       "ExecMainStartTimestamp=Sat 2026-11-15 02:00:00 UTC\n"), ""
        if "stat -c" in command:
            # 回归点：渲染后必须是 shell 的 %Y，而不是被 Python 吃掉
            assert "stat -c %Y" in command, command
            return 0, "1765300800\n", ""
        return 1, "", ""

    monkeypatch.setattr(scanner, "exec_cmd", fake_exec_cmd)
    monkeypatch.setattr(scanner, "sftp_exists", lambda c, p: True)
    monkeypatch.setattr(scanner, "sftp_read", lambda c, p: "[Service]\nExecStart=/usr/bin/nginx\n")

    d = scanner._unit_detail(_FakeClient(), "nginx.service", "name")
    assert d["created_at"] == 1765300800
    assert d["last_started_at"] == parse_unit_timestamp("Sat 2026-11-15 02:00:00 UTC")
    stat_cmds = [c for c in cmds if "stat -c" in c]
    assert len(stat_cmds) == 1
    # shlex.quote 对纯安全字符路径不加引号
    assert stat_cmds[0] == "stat -c %Y /etc/systemd/system/nginx.service 2>/dev/null"


def test_unit_detail_last_started_prefers_journal_across_reboot(monkeypatch):
    """重启后 ExecMainStartTimestamp 清零（非自启单元），journal 里的上次真实启动必须顶上。"""
    from backend.ctl.core import scanner

    def fake_exec_cmd(client, command, timeout=None):
        if "systemctl show" in command:
            return 0, ("ActiveState=inactive\nSubState=dead\nUnitFileState=disabled\n"
                       "FragmentPath=/etc/systemd/system/x.service\n"), ""   # 重启后：无 ExecMain
        if "journalctl -u" in command:
            assert "-b all" in command and "--reverse" in command
            return 0, ("2026-11-16T09:21:59+08:00 2080ai systemd[1]: "
                       "Started x.service - demo unit\n"), ""
        return 1, "", ""

    monkeypatch.setattr(scanner, "exec_cmd", fake_exec_cmd)
    monkeypatch.setattr(scanner, "sftp_exists", lambda c, p: False)
    d = scanner._unit_detail(_FakeClient(), "x.service", "name")
    from datetime import datetime
    want = int(datetime.strptime("2026-11-16T09:21:59+08:00", "%Y-%m-%dT%H:%M:%S%z").timestamp())
    assert d["last_started_at"] == want


def test_parse_journal_started_line():
    from backend.ctl.core.scanner import parse_journal_started_line
    assert parse_journal_started_line(
        "2026-11-16T09:21:59+08:00 host systemd[1]: Started x.service - d") is not None
    assert parse_journal_started_line("") is None
    assert parse_journal_started_line("-- No entries --") is None


def test_unit_detail_missing_fragment_skips_stat(monkeypatch):
    from backend.ctl.core import scanner

    cmds = []

    def fake_exec_cmd(client, command, timeout=None):
        cmds.append(command)
        if "systemctl show" in command:
            return 0, "ActiveState=inactive\nSubState=dead\nUnitFileState=static\nFragmentPath=\n", ""
        return 1, "", ""

    monkeypatch.setattr(scanner, "exec_cmd", fake_exec_cmd)
    d = scanner._unit_detail(_FakeClient(), "systemd-udevd.service", "name")
    assert d["created_at"] is None
    assert not any("stat -c" in c for c in cmds)
