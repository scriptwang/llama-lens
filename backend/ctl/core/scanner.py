import json
import re
import shlex
from datetime import datetime, timezone
from typing import Optional

from .unitfile import find_execstart_span, join_continuation
from ..errors import ApiError, validate_unit_name
from ..ssh_pool import exec_cmd

UNIT_DIRS = ["/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system"]


def _safe_pattern(p: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "", p or "")


def _enumerate_units(client) -> set:
    """枚举全部 .service 单元（systemctl 不可用时自动降级为仅文件枚举）"""
    names = set()
    code, out, _ = exec_cmd(client, "systemctl list-unit-files --type=service --no-legend --no-pager 2>/dev/null")
    if code == 0:
        for line in out.splitlines():
            parts = line.split()
            if parts and parts[0].endswith(".service"):
                names.add(parts[0])
    code, out, _ = exec_cmd(client, "ls /etc/systemd/system/*.service 2>/dev/null")
    for line in out.splitlines():
        base = line.strip().rsplit("/", 1)[-1]
        if base.endswith(".service"):
            names.add(base)
    return names


def _content_match_units(client, rules: dict) -> set:
    """内容探测：grep 三个单元目录，命中文件 basename 即单元名

    - binary_names：只在 ExecStart 行内按整词匹配（避免 main 命中 domain 等子串误报）
    - content_markers：全文件子串匹配（如 .gguf 可能出现在 Environment= 行）
    """
    patterns = []
    for b in rules.get("binary_names", []):
        b = _safe_pattern(b)
        if b:
            patterns.append(rf"^ExecStart=(.*[^A-Za-z0-9_-])?{re.escape(b)}([^A-Za-z0-9_-]|$)")
    for m in rules.get("content_markers", []):
        m = _safe_pattern(m)
        if m:
            patterns.append(re.escape(m))
    if not patterns:
        return set()
    dirs = " ".join(d + "/*.service" for d in UNIT_DIRS)
    pattern = "|".join(patterns)
    code, out, _ = exec_cmd(client, f"grep -lE '{pattern}' {dirs} 2>/dev/null")
    matched = set()
    for line in out.splitlines():
        base = line.strip().rsplit("/", 1)[-1]
        if base.endswith(".service"):
            matched.add(base)
    return matched


# systemctl 格式化时间戳（已用 TZ=UTC 钉成 UTC）→ epoch 秒
_TS_FORMATS = ("%a %Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S")


def parse_unit_timestamp(value: str) -> Optional[int]:
    """空值/解析失败返回 None，不抛错（服务从未启动过时 ExecMainStartTimestamp 为空）。"""
    v = (value or "").strip()
    if not v:
        return None
    for fmt in _TS_FORMATS:
        try:
            dt = datetime.strptime(v, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


_FRAGMENT_READ_CAP = 131072   # 单元文件正常 <10KB，封顶防失控

# systemd src/core/job.c job_emit_done_message 的 MESSAGE_ID：
# "Started <unit> - <desc>" / "Stopped <unit> - <desc>" 共用，Started/Stopped
# 由 JOB_TYPE 区分。journal 对该字段建有索引，等值过滤远快于 -g 正则全扫。
_MSGID_JOB_DONE = "39f53479d3a045ac8e11786248231fbf"


def _detail_script(names: list) -> str:
    """渲染批量详情脚本。注意：不用 Python % 格式化（stat -c %Y 会被当格式符）。"""
    units = " ".join(shlex.quote(n) for n in names)
    return "\n".join([
        "for u in %s; do" % units,
        'echo "==U $u"',
        # TZ=UTC 钉死时间戳为 UTC（前端转本地时区），避免 %Z 的 CST 歧义（中美各有一个）
        'TZ=UTC systemctl show "$u" -p ActiveState -p SubState -p UnitFileState '
        '-p FragmentPath -p ExecMainStartTimestamp 2>/dev/null',
        'fp=$(systemctl show "$u" -p FragmentPath --value 2>/dev/null)',
        # f-string 拼接：这条串里有 shell 的 stat -c %Y，绝不能用 Python % 格式化
        # （2026-08-30 与 2026-11-17 两次踩过，规则日记有案）
        'if [ -n "$fp" ] && [ -f "$fp" ]; then '
        'echo "==S"; stat -c %Y "$fp" 2>/dev/null; '
        f'echo "==C"; head -c {_FRAGMENT_READ_CAP} "$fp" 2>/dev/null; fi',
        "done",
        # 最近启动跨重启真相：ExecMainStartTimestamp 是本次开机 runtime 属性、重启清零，
        # 持久 journal 倒查 systemd「Started <unit>」事件。**一次** journalctl 查全部单元。
        # 绝不用 -g 正则：15 个 -u 的全量条目（vllm/strata 数万行）逐条跑 PCRE，实测 13s；
        # 改 MESSAGE_ID 字段等值过滤（journal 字段索引，实测 0.04s）：job-done 消息
        # （src/core/job.c job_emit_done_message）Started/Stopped 共用此 MESSAGE_ID，
        # 由 JOB_TYPE/MESSAGE 前缀在解析端区分。注意这类消息的 _SYSTEMD_UNIT 是
        # init.scope（PID 1 自身），目标单元在 UNIT 字段。
        # --reverse 下每单元第一条即最近一次 Started；cap 防 Started 历史过长撑爆 stdout。
        'echo "==J"',
        "journalctl %s MESSAGE_ID=%s -b all -o json --reverse -q "
        "2>/dev/null | head -c 2097152" % (
            " ".join("-u " + shlex.quote(n) for n in names),
            _MSGID_JOB_DONE),
    ])


def parse_detail_batch(out: str, match_types: dict) -> dict:
    """分段输出 → {unit: service dict}。缺段留默认值，不抛错（单元中途消失等）。"""
    result: dict = {}

    def flush(unit, props, created, content, journal_ts):
        if not unit:
            return
        execstart = ""
        if content:
            try:
                span = find_execstart_span(content)
                if span:
                    execstart = join_continuation(content, span[0], span[1])
            except Exception:
                pass
        fragment = props.get("FragmentPath", "")
        result[unit] = {
            "name": unit,
            "active_state": props.get("ActiveState", "unknown"),
            "sub_state": props.get("SubState", ""),
            "unit_file_state": props.get("UnitFileState", ""),
            "fragment_path": fragment,
            "execstart": execstart,
            "match_type": match_types.get(unit, ""),
            "created_at": created,
            "last_started_at": (journal_ts.get(unit)
                                or parse_unit_timestamp(props.get("ExecMainStartTimestamp", ""))),
        }

    unit, section, props, created, content = None, None, {}, None, []
    journal_ts: dict = {}     # unit → epoch 秒（==J 段 json 行，reverse 下首见即最近）
    # 两段式：先收集全部单元原始段，末尾再 flush。==J 在生产脚本里位于所有单元之后，
    # 若遇 ==U 就 flush（旧写法），除最后一个单元外 journal_ts 全是空的——只有测试
    # fixture 把 ==J 放中间时才会暴露顺序耦合，2026-11-17 现场翻过。
    raw: list = []
    for line in (out or "").splitlines():
        if line.startswith("==U "):
            if unit is not None:
                raw.append((unit, props, created, content))
            unit, section = line[4:].strip(), "U"
            props, created, content = {}, None, []
        elif line == "==S":
            section = "S"
        elif line == "==C":
            section = "C"
        elif line == "==J":
            section = "J"
        elif section == "U":
            if "=" in line:
                k, v = line.split("=", 1)
                props[k] = v
        elif section == "S":
            t = line.strip()
            if t.isdigit():
                created = int(t)
        elif section == "C":
            content.append(line)
        elif section == "J" and line.strip():
            _collect_journal_line(line, journal_ts)
    if unit is not None:
        raw.append((unit, props, created, content))
    for unit, props, created, content in raw:
        flush(unit, props, created, content, journal_ts)
    return result


def _collect_journal_line(line: str, journal_ts: dict) -> None:
    """==J 段一行 journalctl -o json → 每单元记最近 Started（首见即得，勿覆盖）。"""
    try:
        obj = json.loads(line)
    except ValueError:
        return
    # job-done 消息由 PID 1 发出，_SYSTEMD_UNIT 是 init.scope；目标单元在 UNIT 字段
    unit = obj.get("UNIT") or obj.get("_SYSTEMD_UNIT") or ""
    if not unit or unit in journal_ts:
        return
    if obj.get("JOB_TYPE") not in (None, "start"):   # 同一 MESSAGE_ID 也覆盖 Stopped
        return
    if not (obj.get("MESSAGE") or "").startswith("Started " + unit):
        return
    try:
        journal_ts[unit] = int(obj["__REALTIME_TIMESTAMP"]) // 1_000_000
    except (KeyError, TypeError, ValueError):
        return


def scan_services(client, rules: dict) -> list:
    names = _enumerate_units(client)
    keywords = [k.lower() for k in rules.get("name_keywords", []) if k]
    matched = {}
    for name in names:
        if any(k in name.lower() for k in keywords):
            matched[name] = "name"
    for name in _content_match_units(client, rules):
        if name not in matched:
            matched[name] = "content"
    if not matched:
        return []
    ordered = sorted(matched)
    for n in ordered:
        validate_unit_name(n)
    _, out, _ = exec_cmd(client, _detail_script(ordered))
    details = parse_detail_batch(out, matched)
    return [details[n] for n in ordered if n in details]
