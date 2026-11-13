"""终端 attach 准备命令：钉会话 prefix、不开 tmux mouse、attach flag 不翻车。

2026-11-12 一天的教训全锁在这：
- mouse on 会让 tmux 吃掉左键拖拽，xterm.js 拿不到选区（高亮松手即消失、复制
  失效，用户点名撤回）→ 滚轮由前端合成 C-b [ + PgUp/PgDn，pre_cmd 只钉 prefix。
- set -t 会话级，绝不 set -g（用户自己 tmux 的全局偏好，面板无权改）。
- attach -d（0.x→3.6 通用）；-D 是 tmux 3.6 才加的 flag、-k 从来没进过
  attach-session——两者都实锤把终端秒断成「会话已结束」。
"""
from backend.ctl.routers.terminal import _TMUX_NAME_RE, _tmux_boot_cmds


def test_boot_cmds_pin_prefix_and_never_touch_mouse_or_global():
    pre, attach = _tmux_boot_cmds("llama-abc123")
    assert "tmux new-session -d -s llama-abc123" in pre
    assert "tmux set -t llama-abc123 prefix C-b" in pre
    assert "mouse" not in pre, "tmux mouse 会劫持左键选区，2026-11-12 已撤回，别再塞回来"
    assert "set -g" not in pre and "set -g" not in attach, "禁止动用户 tmux 全局"
    assert attach == "tmux attach -d -t llama-abc123"
    assert "-D" not in attach and "-k" not in attach, "3.4 unknown flag，实锤秒断"


def test_session_name_whitelist_still_gates_shell_metachars():
    for bad in ("llama-a;touch /tmp/x", "llama a", "llama`id`", ""):
        assert not _TMUX_NAME_RE.match(bad)
    assert _TMUX_NAME_RE.match("llama-abc_123")
