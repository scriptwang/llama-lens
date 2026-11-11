"""空闲 tmux 终端会话自动回收（backend/ctl/terminal_reaper.py）。

风险方向很清楚：这是自动跑的**远程删除**操作，判错一次的代价是杀掉别人还在用的会话
（连带它的前台进程）。所以测试的重点不是「能杀掉」，而是「什么情况下绝不杀」。
tmux 输出用 2080ai 2026-11-11 实抓样本。
"""
import asyncio
import shlex
import time

import pytest

from backend.ctl import config as ctl_config
from backend.ctl import database as db
from backend.ctl import terminal_reaper as tr

# 2026-11-11 10:0x 在 2080ai.lan 实抓（6 个会话全部 attached=0；pane 里有 btop/watch）
LS_2080AI = """llama-27iix4|0|1794273417
llama-5rdjje|0|1794273933
llama-nqjrsv|0|1794320646
llama-ogam26|0|1794273417
llama-w5k0d2|0|1794320634
llama-zo5n43|0|1794275694"""
PANES_2080AI = """llama-27iix4|btop
llama-5rdjje|bash
llama-nqjrsv|watch
llama-ogam26|watch
llama-w5k0d2|bash
llama-zo5n43|bash"""


@pytest.fixture()
def ctl_db(tmp_path, monkeypatch):
    path = tmp_path / "llama_ctl.db"
    original = db._conn
    monkeypatch.setattr(ctl_config.settings, "db_path", str(path))
    db._conn = None
    try:
        yield path
    finally:
        mine = db._conn
        db._conn = original
        if mine is not None and mine is not original:
            mine.close()


def test_parses_real_tmux_output():
    sessions = tr.parse_sessions(LS_2080AI)
    assert len(sessions) == 6
    assert sessions[0] == {"name": "llama-27iix4", "attached": 0, "created": 1794273417}
    panes = tr.parse_panes(PANES_2080AI)
    assert panes["llama-27iix4"] == ["btop"]
    assert panes["llama-5rdjje"] == ["bash"]


def test_malformed_rows_are_dropped_not_guessed():
    """老 tmux 可能给不出 session_created：不能把「不知道」当成「很久以前」。"""
    out = "llama-a|0|\nllama-b||100\nllama-c|0|100\ngarbage line\nllama-d|0|abc"
    assert [s["name"] for s in tr.parse_sessions(out)] == ["llama-c"]


def test_only_stale_detached_shell_sessions_are_candidates():
    now = 1794360000.0
    week = 7 * 86400
    old = now - week - 3600
    sessions = [
        {"name": "llama-old-shell", "attached": 0, "created": old},
        {"name": "llama-old-but-attached", "attached": 1, "created": old},
        {"name": "llama-young-shell", "attached": 0, "created": now - week + 3600},
        {"name": "other-prefix", "attached": 0, "created": old},
        {"name": "llama-old-tui", "attached": 0, "created": old},
        {"name": "llama-old-engine", "attached": 0, "created": old},
        {"name": "llama-old-nopane", "attached": 0, "created": old},
        {"name": "llama-login-shell", "attached": 0, "created": old},
        {"name": "llama-multpane", "attached": 0, "created": old},
    ]
    panes = {
        "llama-old-shell": ["bash"],
        "llama-old-but-attached": ["bash"],
        "llama-young-shell": ["bash"],
        "other-prefix": ["bash"],
        "llama-old-tui": ["btop"],                  # 2080ai 实抓里就有 btop/watch
        "llama-old-engine": ["llama-server"],       # 有人在 tmux 里起引擎：杀会话 = 杀引擎
        "llama-multpane": ["bash", "vim"],          # 多 pane：任一个不是 shell 就不动
        "llama-login-shell": ["-bash"],             # 登录 shell 会以 -bash 出现
    }
    got = {c["name"]: c for c in tr.select_reap_candidates(sessions, panes, now, 7)}
    assert set(got) == {"llama-old-shell", "llama-login-shell"}
    assert got["llama-old-shell"]["age_days"] == pytest.approx(7.04, abs=0.05)
    assert got["llama-login-shell"]["panes"] == ["bash"]


def test_2080ai_snapshot_is_not_reaped_yet():
    """实抓那一刻这些会话都才 1–2 天：一条都不能选（判定不是「无挂载就杀」）。"""
    now = 1794362400.0
    assert tr.select_reap_candidates(tr.parse_sessions(LS_2080AI),
                                     tr.parse_panes(PANES_2080AI), now, 7) == []


def test_days_zero_or_garbage_disables_reaping():
    sessions = [{"name": "llama-old", "attached": 0, "created": 100}]
    panes = {"llama-old": ["bash"]}
    for days in (0, None, "", "abc", -1):
        assert tr.select_reap_candidates(sessions, panes, 10 ** 9, days) == []


def test_kill_passes_the_name_as_one_argument():
    """会话名由前端生成、可能带引号/分号：必须作为单个参数传给 tmux，不能被 shell 拆开。"""
    name = "llama-x'; touch /tmp/pwned; '"
    ls = "%s|0|100" % name
    panes = "%s|bash" % name
    cmds = []

    def fake_exec(cmd):
        cmds.append(cmd)
        return ls if cmd.startswith("tmux ls") else panes

    killed = tr.reap_host_client(fake_exec, 10 ** 9, 7)
    assert [k["name"] for k in killed] == [name]
    kill = [c for c in cmds if c.startswith("tmux kill-session")]
    assert len(kill) == 1
    assert shlex.split(kill[0]) == ["tmux", "kill-session", "-t", name]


def test_reap_host_client_without_tmux_returns_empty():
    assert tr.reap_host_client(lambda c: None, 10 ** 9, 7) == []
    assert tr.reap_host_client(lambda c: "", 10 ** 9, 7) == []


def test_sweep_once_disabled_makes_no_ssh_calls(monkeypatch):
    """置 0 = 完全不动远程：连主机表都不查。"""
    def boom(*a, **kw):
        raise AssertionError("关闭时不该查主机表")

    monkeypatch.setattr(ctl_config.settings, "terminal_idle_reap_days", 0)
    monkeypatch.setattr(db, "query", boom)
    assert tr.TerminalReaper().sweep_once() == {"days": 0, "hosts": 0, "killed": []}


def test_sweep_once_audits_kills_and_survives_unreachable_host(ctl_db, monkeypatch):
    db.init_db()
    conn = db.get_conn()
    for mid in ("up", "down"):
        conn.execute("INSERT INTO hosts (mid, alias, host, port, username) "
                     "VALUES (?,?,?,22,'root')", (mid, mid, "10.0.0." + mid[:2]))
    conn.commit()

    now = int(time.time())
    ls = "llama-keep|1|%d\nllama-kill|0|%d" % (now, now - 8 * 86400)
    panes = "llama-keep|bash\nllama-kill|zsh"

    class FakePool:
        def checkout(self, d):
            if d["host"] == "down":
                raise RuntimeError("SSH 连不上")
            return object()

        def checkin(self, c):
            pass

    seen = []

    def fake_exec(client, cmd):
        seen.append(cmd)
        if cmd.startswith("tmux ls"):
            return ls
        if cmd.startswith("tmux list-panes"):
            return panes
        return ""

    monkeypatch.setattr(ctl_config.settings, "terminal_idle_reap_days", 7)
    monkeypatch.setattr("backend.ctl.ssh_pool.pool", FakePool())
    monkeypatch.setattr("backend.ctl.routers.terminal._tmux_exec", fake_exec)
    monkeypatch.setattr("backend.ctl.routers.hosts.host_to_conn_dict",
                        lambda row: {"host": row["mid"]})

    out = tr.TerminalReaper().sweep_once()
    assert out["hosts"] == 2
    assert [k["name"] for k in out["killed"]] == ["llama-kill"]
    assert out["killed"][0]["mid"] == "up"
    assert "tmux kill-session -t llama-kill" in seen

    rows = [tuple(r) for r in conn.execute(
        "SELECT host_id, user, action, detail FROM session_logs ORDER BY id").fetchall()]
    acts = [r[2] for r in rows]
    assert "terminal.auto_reap" in acts and "terminal.auto_sweep" in acts
    kill = rows[acts.index("terminal.auto_reap")]
    assert kill[0] is not None and kill[1] == "system"
    assert "llama-kill" in kill[3] and "pane=zsh" in kill[3]
    sweep = rows[acts.index("terminal.auto_sweep")]
    assert sweep[0] is None, "整轮扫描的审计不属于某一台主机"
    assert "阈值 7 天" in sweep[3] and "回收 1 个" in sweep[3]


def test_loop_start_stop_is_clean(monkeypatch):
    """生命周期：能起能停，不留悬挂任务（扫描本身在这条里被替换掉，不碰远程）。"""
    calls = []

    async def run():
        r = tr.TerminalReaper(interval_s=3600)
        r.sweep_once = lambda: calls.append(1)      # 不碰真库真主机
        await r.start()
        assert r._task is not None and not r._task.done()
        await asyncio.sleep(0.05)          # 让循环体先跑完一轮
        await r.stop()
        assert r._task is None

    asyncio.run(run())
    assert calls == [1]
