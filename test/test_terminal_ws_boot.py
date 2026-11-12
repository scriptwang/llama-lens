"""终端 attach 准备命令：滚轮可滚（mouse 会话级开启）+ 命令面不许跑偏。

2026-11-12 用户报「命令行窗口没办法滚动」。根因在 tmux mouse 默认 off 且 attach
带不了尾巴；修法是独立通道先 new -d + set -t mouse on，再 attach -D。
这里锁住命令形状：谁以后把 set -g（污染用户全局）或把 mouse 配置删了，测试先叫。
"""
import pytest

from backend.ctl.routers.terminal import _TMUX_NAME_RE, _tmux_boot_cmds


def test_boot_cmds_enable_mouse_per_session_only():
    pre, attach = _tmux_boot_cmds("llama-abc123")
    assert "tmux new-session -d -s llama-abc123" in pre
    assert "tmux set -t llama-abc123 mouse on" in pre
    assert "set -g" not in pre and "set -g" not in attach, "禁止动用户 tmux 全局"
    assert attach == "tmux attach -D -t llama-abc123"


def test_session_name_whitelist_still_gates_shell_metachars():
    for bad in ("llama-a;touch /tmp/x", "llama a", "llama`id`", ""):
        assert not _TMUX_NAME_RE.match(bad)
    assert _TMUX_NAME_RE.match("llama-abc_123")
