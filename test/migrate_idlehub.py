# -*- coding: utf-8 -*-
"""idlehub → LLMLens 功耗模块 数据迁移脚本（一次性工具）。

来源（只读，绝不修改）：
  /opt/idlehub/data/idlehub.db        hosts / policy 表
  /opt/idlehub/data/reports/*.md      历史夜间报告

目标：
  data/power.db                       power_policy / power_host_config / power_reports

映射规则：
  hosts:    按 IP 匹配 LLMLens 主机库（data/llama_ctl.db）→ 取 mid；
            idlehub name 的 .lan 前缀应等于 LLMLens alias（不一致则跳过并提示）。
            已存在的 power_host_config 行不覆盖，只报告差异（actions_allowed 永不迁移）。
  policy:   逐字段对比现有 power_policy，--apply 时整行按 idlehub 值更新。
            idlehub 的 check_interval 无对应字段（LLMLens 固定 20s tick），忽略。
  reports:  report-YYYY-MM-DD.md → power_reports(date, content)；已存在日期跳过。
            generated_at 取文件 mtime。

用法：
  python3 test/migrate_idlehub.py            # dry-run，只打印将执行的变更
  python3 test/migrate_idlehub.py --apply    # 实际写入 data/power.db
  （可选 --idlehub-db / --idlehub-reports 覆盖来源路径）

安全：
  - 来源库以 URI mode=ro 打开，任何写操作都不可能落到 idlehub 数据上。
  - dry-run 默认；--apply 前会先完整打印变更清单。
"""
import argparse
import os
import re
import sqlite3
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_IDLEHUB_DB = "/opt/idlehub/data/idlehub.db"
DEFAULT_IDLEHUB_REPORTS = "/opt/idlehub/data/reports"
POWER_DB = os.path.join(REPO, "data", "power.db")
CTL_DB = os.path.join(REPO, "data", "llama_ctl.db")

# 迁移的功率参数（idlehub 列 → power_host_config 列，一一对应同名）
CFG_FIELDS = ("mac", "broadcast", "base_w", "cpu_idle_w", "cpu_max_w",
              "gpu_power_w", "gpu_util_pct", "cpu_pct", "note")
POLICY_FIELDS = ("enabled", "window_start", "window_end", "idle_minutes",
                 "action", "check_sessions", "report_at")
RE_REPORT = re.compile(r"^report-(\d{4}-\d{2}-\d{2})\.md$")


def open_idlehub_ro(path):
    if not os.path.exists(path):
        print("!! 找不到 idlehub 库: %s" % path)
        sys.exit(1)
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


def open_power_rw(path):
    """打开 power.db 并保证 schema 存在（幂等，与 PowerStore 相同 DDL）。"""
    sys.path.insert(0, REPO)
    from backend.power.store import SCHEMA
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def fetch_idlehub(ihub):
    cur = ihub.execute("SELECT * FROM hosts")
    cols = [c[0] for c in cur.description]
    hosts = [dict(zip(cols, r)) for r in cur.fetchall()]
    pol = ihub.execute("SELECT * FROM policy WHERE id=1").fetchone()
    policy = dict(zip(["id", "enabled", "window_start", "window_end",
                       "idle_minutes", "check_interval", "action",
                       "check_sessions", "report_at"], pol)) if pol else None
    return hosts, policy


def resolve_mid(ctl, host_row):
    """按 IP 匹配 LLMLens 主机 → mid；不匹配返回 (None, 原因)。"""
    rows = ctl.execute("SELECT mid, alias, host FROM hosts").fetchall()
    for mid, _alias, ip in rows:
        if ip == host_row["host"]:
            return mid, None
    # IP 全不匹配：退回按 alias 匹配（name 去掉 .lan）
    short = host_row["name"].split(".")[0]
    for mid, alias, _ip in rows:
        if alias == short:
            return mid, None
    return None, "无 IP/alias 匹配（idlehub name=%s ip=%s；LLMLens 主机=%s）" % (
        host_row["name"], host_row["host"], [(m, a) for m, a, _ in rows])


def diff_host_cfg(existing, src):
    """返回 [(字段, 现值, 迁移值)] 仅列不同的字段。"""
    out = []
    for f in CFG_FIELDS:
        cur = existing.get(f)
        new = src[f]
        if cur != new:
            out.append((f, cur, new))
    return out


def main():
    ap = argparse.ArgumentParser(description="idlehub → LLMLens 功耗数据迁移")
    ap.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    ap.add_argument("--idlehub-db", default=DEFAULT_IDLEHUB_DB)
    ap.add_argument("--idlehub-reports", default=DEFAULT_IDLEHUB_REPORTS)
    args = ap.parse_args()

    ihub = open_idlehub_ro(args.idlehub_db)
    hosts, policy = fetch_idlehub(ihub)
    ctl = sqlite3.connect("file:%s?mode=ro" % CTL_DB, uri=True)

    if args.apply:
        power = open_power_rw(POWER_DB)
        mode = "APPLY"
    else:
        power = sqlite3.connect("file:%s?mode=ro" % POWER_DB, uri=True)
        mode = "DRY-RUN"
    print("=== idlehub 迁移 %s ===" % mode)
    print("来源: %s (%d hosts, policy=%s)" % (args.idlehub_db, len(hosts), bool(policy)))

    # ---- 1) hosts → power_host_config ----
    n_host = 0
    for h in hosts:
        mid, alias = resolve_mid(ctl, h)
        if mid is None:
            print("[skip ] %-10s %s" % (h["name"], alias))
            continue
        existing = power.execute(
            "SELECT mac, broadcast, base_w, cpu_idle_w, cpu_max_w, gpu_power_w,"
            " gpu_util_pct, cpu_pct, note, actions_allowed FROM power_host_config WHERE mid=?",
            (mid,)).fetchone()
        src = {f: h[f] for f in CFG_FIELDS}
        if existing is None:
            print("[+%s] %-10s → mid=%s 新增配置 %s" %
                  ("INSERT" if args.apply else "insert", h["name"], mid,
                   {k: v for k, v in src.items() if v not in (None, "", 0)}))
            if args.apply:
                power.execute(
                    "INSERT INTO power_host_config (mid, mac, broadcast, base_w, cpu_idle_w,"
                    " cpu_max_w, gpu_power_w, gpu_util_pct, cpu_pct, actions_allowed, note)"
                    " VALUES (?,?,?,?,?,?,?,?,?,0,?)",
                    (mid, h["mac"], h["broadcast"], h["base_w"], h["cpu_idle_w"],
                     h["cpu_max_w"], h["gpu_power_w"], h["gpu_util_pct"], h["cpu_pct"], h["note"]))
                n_host += 1
        else:
            diffs = diff_host_cfg(dict(zip(CFG_FIELDS + ("actions_allowed",), existing)), src)
            if diffs:
                desc = ", ".join("%s: %r→%r" % (f, c, n) for f, c, n in diffs)
                print("[~%s] %-10s mid=%s %s" % ("UPDATE" if args.apply else "update",
                                                 h["name"], mid, desc))
                if args.apply:
                    for f, _, n in diffs:
                        power.execute("UPDATE power_host_config SET %s=? WHERE mid=?" % f, (n, mid))
                    n_host += 1
            else:
                print("[=skip] %-10s mid=%s 已一致（actions_allowed=%s 永不迁移）" %
                      (h["name"], mid, existing[9]))

    # ---- 2) policy → power_policy ----
    if policy:
        cur = power.execute("SELECT %s FROM power_policy WHERE id=1" %
                            ", ".join(POLICY_FIELDS)).fetchone()
        if cur is None:
            print("[+insert] policy ← idlehub %s" % policy)
            if args.apply:
                power.execute(
                    "INSERT INTO power_policy (id, enabled, window_start, window_end,"
                    " idle_minutes, action, check_sessions, report_at)"
                    " VALUES (1,?,?,?,?,?,?,?)",
                    (policy["enabled"], policy["window_start"], policy["window_end"],
                     policy["idle_minutes"], policy["action"],
                     policy["check_sessions"], policy["report_at"]))
        else:
            cur = dict(zip(POLICY_FIELDS, cur))
            diffs = [(f, cur[f], policy[f]) for f in POLICY_FIELDS if cur[f] != policy[f]]
            if diffs:
                desc = ", ".join("%s: %r→%r" % (f, c, n) for f, c, n in diffs)
                print("[~%s] policy %s" % ("UPDATE" if args.apply else "update", desc))
                if args.apply:
                    power.execute(
                        "UPDATE power_policy SET enabled=?, window_start=?, window_end=?,"
                        " idle_minutes=?, action=?, check_sessions=?, report_at=? WHERE id=1",
                        (policy["enabled"], policy["window_start"], policy["window_end"],
                         policy["idle_minutes"], policy["action"],
                         policy["check_sessions"], policy["report_at"]))
            else:
                print("[=skip] policy 已一致")
    else:
        print("[skip ] idlehub 无 policy 行")

    # ---- 3) reports → power_reports ----
    n_rep = 0
    if os.path.isdir(args.idlehub_reports):
        for fn in sorted(os.listdir(args.idlehub_reports)):
            m = RE_REPORT.match(fn)
            if not m:
                continue
            date = m.group(1)
            exists = power.execute("SELECT id FROM power_reports WHERE date=?", (date,)).fetchone()
            if exists:
                print("[=skip] report %s 已存在（id=%s，保留 LLMLens 版本）" % (date, exists[0]))
                continue
            path = os.path.join(args.idlehub_reports, fn)
            content = open(path, encoding="utf-8").read()
            print("[%s] report %s（%d 字符）" % ("INSERT" if args.apply else "insert", date, len(content)))
            if args.apply:
                power.execute("INSERT INTO power_reports (date, generated_at, content)"
                              " VALUES (?,?,?)", (date, int(os.path.getmtime(path)), content))
                n_rep += 1
    else:
        print("[skip ] 报告目录不存在: %s" % args.idlehub_reports)

    if args.apply:
        power.commit()
        print("\n已提交: power_host_config %d 行变更, power_reports %d 行新增。" % (n_host, n_rep))
        print("提示: 若修改了 policy，dev 模式 watchfiles 会自动重启后端；"
              "生产环境重启后生效。")
    else:
        print("\ndry-run 结束，未写入。确认无误后加 --apply 执行。")


if __name__ == "__main__":
    main()
