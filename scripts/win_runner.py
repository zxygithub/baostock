#!/usr/bin/env python3
"""Windows 版启动脚本：替代 start.sh，提供 init/full/update/status 等命令。

用法（在项目根目录）:
    python scripts/win_runner.py <command> [options]

命令:
    init          初始化数据库(建表)
    full          全量下载(等价 download_all.py)
    update        每日增量更新(等价 update_daily.py)
    check         数据完整性检查(等价 check_data_integrity.py)
    status        查看数据库状态与各表行数
    logs          列出最近日志文件
    help          显示帮助

说明:
    - 本脚本只是把 Unix start.sh 的命令映射到对应的 scripts/*.py，
      核心下载逻辑与 Linux 完全一致。
    - Python 解释器用当前 shell 的 python(可通过 --python 指定)。
    - 日志写入项目根 logs/ 目录(与 start.sh 约定一致)。

示例:
    python scripts/win_runner.py full
    python scripts/win_runner.py full --skip-financial --skip-minute
    python scripts/win_runner.py update
    python scripts/win_runner.py status
"""

from __future__ import annotations

import argparse
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# 项目根目录 = 本文件上一级的上一级
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_FILE = DATA_DIR / "baostock.db"
LOG_DIR = ROOT / "logs"


def get_python(override: str | None) -> str:
    """返回要用的 python 解释器路径(优先 --python 指定,否则当前解释器)。"""
    if override:
        return override
    return sys.executable


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)


def run_script(python: str, script: str, *args: str) -> int:
    """运行一个 scripts/*.py，把 stdout/stderr 同时打印并追加到日志文件。"""
    ensure_dirs()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = LOG_DIR / f"{ts}.log"
    script_path = ROOT / "scripts" / script

    cmd = [python, str(script_path), *args]
    print(f"[cmd] {' '.join(cmd)}")
    print(f"[log] {log_file}")

    with log_file.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] START: {script} {' '.join(args)}\n")
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            f.write(line)
        proc.wait()
        end_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        status = "DONE" if proc.returncode == 0 else f"FAILED (exit {proc.returncode})"
        f.write(f"[{end_ts}] {status}: {script}\n")
    return proc.returncode


def cmd_init(python: str) -> int:
    return run_script(python, "init_db.py")


def cmd_full(python: str, extra: list[str]) -> int:
    return run_script(python, "download_all.py", *extra)


def cmd_update(python: str, extra: list[str]) -> int:
    return run_script(python, "update_daily.py", *extra)


def cmd_check(python: str, extra: list[str]) -> int:
    return run_script(python, "check_data_integrity.py", *extra)


def cmd_status() -> int:
    if not DB_FILE.exists():
        print(f"数据库不存在: {DB_FILE}")
        return 1
    size_mb = DB_FILE.stat().st_size / 1024 / 1024
    print(f"数据库: {DB_FILE} ({size_mb:.1f} MB)")
    print()
    conn = sqlite3.connect(str(DB_FILE))
    try:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        for (t,) in tables:
            try:
                cnt = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:
                continue
            if cnt > 0:
                print(f"  {t:<30s} {cnt:,} rows")
    finally:
        conn.close()
    return 0


def cmd_logs() -> int:
    if not LOG_DIR.exists():
        print("(暂无日志)")
        return 0
    files = sorted(LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    print(f"日志文件数: {len(files)}")
    for p in files[:10]:
        size = p.stat().st_size
        print(f"  {p.name}  ({size:,} bytes)")
    return 0


def cmd_help() -> int:
    print(__doc__)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="BaoStock Windows 启动脚本(替代 start.sh)",
        add_help=False,
    )
    parser.add_argument("command", nargs="?", default="help")
    parser.add_argument("--python", default=None, help="指定 python 解释器路径")
    # 其余参数原样透传给底层脚本
    args, extra = parser.parse_known_args()

    cmd = args.command.lower()
    if cmd in ("help", "-h", "--help"):
        return cmd_help()
    if cmd == "status":
        return cmd_status()
    if cmd == "logs":
        return cmd_logs()

    py = get_python(args.python)

    if cmd == "init":
        return cmd_init(py)
    if cmd == "full":
        return cmd_full(py, extra)
    if cmd == "update":
        return cmd_update(py, extra)
    if cmd == "check":
        return cmd_check(py, extra)

    print(f"未知命令: {cmd}\n")
    cmd_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
