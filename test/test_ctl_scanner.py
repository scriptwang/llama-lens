"""ctl scanner：批量单元扫描（服务卡数据源）与时间戳解析。

2026-11-17 性能重构：旧实现每单元 5 次 SSH 往返（15 单元 ≈ 90+ 次，页面 ~9.6s），
现全详情合并为 1 条分段批量脚本（==U/==S/==C/==J），SFTP 取消。
"""
from datetime import datetime, timezone

from backend.ctl.core.scanner import parse_detail_batch, parse_unit_timestamp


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
# 批量脚本渲染（%Y 曾被 Python % 格式化吃掉 → 500，两次踩坑，钉死）
# ---------------------------------------------------------------------------

def test_detail_script_renders_literal_pct_y():
    from backend.ctl.core import scanner
    script = scanner._detail_script(["a b.service", "c.service"])
    assert "stat -c %Y" in script          # 渲染后必须是 shell 的 %Y，不能被 Python 吃掉/转义
    assert "head -c 131072" in script
    assert "'a b.service'" in script       # 单元名 shlex.quote
    # journalctl 合并为一次多单元查询（15 进程启动 → 1），MESSAGE_ID 索引过滤代替 -g 正则
    assert "journalctl -u 'a b.service' -u c.service MESSAGE_ID=39f53479d3a045ac8e11786248231fbf -b all -o json --reverse" in script
    assert " -g " not in script             # -g 正则对多单元全扫 = 13s，禁用
    assert "TZ=UTC systemctl show" in script


# ---------------------------------------------------------------------------
# 分段输出解析
# ---------------------------------------------------------------------------

_BATCH_OUT = """==U nginx.service
ActiveState=active
SubState=running
UnitFileState=enabled
FragmentPath=/etc/systemd/system/nginx.service
ExecMainStartTimestamp=Sat 2026-11-15 02:00:00 UTC
==S
1765300800
==C
[Unit]
Description=nginx
[Service]
ExecStart=/usr/sbin/nginx -g 'daemon off;' \\
 --noreload
==U deadx.service
ActiveState=inactive
SubState=dead
UnitFileState=disabled
FragmentPath=/etc/systemd/system/deadx.service
==J
{"__REALTIME_TIMESTAMP":"1794837999000000","UNIT":"nginx.service","_SYSTEMD_UNIT":"init.scope","JOB_TYPE":"stop","MESSAGE":"Stopped nginx.service - nginx web server"}
{"__REALTIME_TIMESTAMP":"1794837719123456","UNIT":"nginx.service","_SYSTEMD_UNIT":"init.scope","JOB_TYPE":"start","MESSAGE":"Started nginx.service - nginx web server"}
{"__REALTIME_TIMESTAMP":"1794837000000000","UNIT":"nginx.service","_SYSTEMD_UNIT":"init.scope","JOB_TYPE":"start","MESSAGE":"Started nginx.service - older"}
{"__REALTIME_TIMESTAMP":"1794837555000000","_SYSTEMD_UNIT":"vllm.service","MESSAGE":"Started server process [999]"}
"""


def test_parse_detail_batch_full():
    out = parse_detail_batch(_BATCH_OUT, {"nginx.service": "name", "deadx.service": "content"})
    assert set(out) == {"nginx.service", "deadx.service"}
    n = out["nginx.service"]
    assert n["active_state"] == "active"
    assert n["created_at"] == 1765300800
    assert n["match_type"] == "name"
    # ExecStart 续行合并
    # join_continuation 合并整行（含 ExecStart= 前缀），续行反斜杠折成空格
    assert n["execstart"] == "ExecStart=/usr/sbin/nginx -g 'daemon off;' --noreload"
    # journal「Started」优先于 ExecMainStartTimestamp（跨重启真相）
    # json 行 reverse 首见即最近；MESSAGE 不以 "Started <unit>" 开头的（应用日志
    # "Started server process"）不算数；同 unit 多条只取第一条
    assert n["last_started_at"] == 1794837719
    # 无 ==S/==C 段：created None；无 journal 且无 ExecMain → None（诚实「–」）
    d = out["deadx.service"]
    assert d["created_at"] is None
    assert d["last_started_at"] is None
    assert d["match_type"] == "content"


def test_parse_detail_batch_falls_back_to_execmain():
    out = parse_detail_batch(
        "==U x.service\nActiveState=active\nSubState=running\n"
        "ExecMainStartTimestamp=Sat 2026-11-15 02:00:00 UTC\n==J\n"
        '{"_SYSTEMD_UNIT":"other.service","MESSAGE":"Started other.service - x"}\n',
        {"x.service": "name"})
    assert out["x.service"]["last_started_at"] == parse_unit_timestamp("Sat 2026-11-15 02:00:00 UTC")


def test_parse_detail_batch_empty_output():
    assert parse_detail_batch("", {"a.service": "name"}) == {}


# ---------------------------------------------------------------------------
# scan_services：全扫描往返数钉死（枚举 2 + 内容 grep(有规则时) + 详情批量 1）
# ---------------------------------------------------------------------------

class _FakeClient:
    pass


def test_scan_services_batch_roundtrips(monkeypatch):
    from backend.ctl.core import scanner

    cmds = []

    def fake_exec_cmd(client, command, timeout=None):
        cmds.append(command)
        if "list-unit-files" in command:
            return 0, "nginx.service enabled\nsystemd-udevd.service static\n", ""
        if command.startswith("ls /etc"):
            return 0, "/etc/systemd/system/nginx.service\n", ""
        if "grep -lE" in command:
            return 1, "", ""
        if command.startswith("for u in"):
            assert "journalctl" in command and "stat -c %Y" in command
            return 0, _BATCH_OUT.split("==U deadx")[0], ""
        raise AssertionError("意外的额外往返: %s" % command[:60])

    monkeypatch.setattr(scanner, "exec_cmd", fake_exec_cmd)
    services = scanner.scan_services(_FakeClient(), {"name_keywords": ["nginx"],
                                                     "binary_names": [], "content_markers": []})
    assert len(cmds) == 3   # 枚举2 + 详情1（无 content 规则不跑 grep）
    assert [x["name"] for x in services] == ["nginx.service"]
    assert services[0]["created_at"] == 1765300800
