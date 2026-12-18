#!/usr/bin/env python3
"""启用受版本控制的 Git Hooks。

把当前仓库的本地配置 core.hooksPath 指向 v2026/12/hooks。
该配置只写入 .git/config，不会入库；新克隆的工作区需要运行一次本脚本。

用法（任意目录均可）：
    python v2026/12/hooks/install_hooks.py
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

HOOKS_REL = "v2026/12/hooks"
HOOK_NAMES = ("pre-commit", "pre-push", "post-commit")


def _force_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    _force_utf8_console()
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if top.returncode != 0:
        print("错误：当前目录不在 Git 仓库中。", file=sys.stderr)
        return 2

    root = Path(top.stdout.decode("utf-8", errors="replace").strip())
    hooks_dir = root / HOOKS_REL
    missing = [name for name in HOOK_NAMES if not (hooks_dir / name).is_file()]
    if not (hooks_dir / "git_hooks.py").is_file() or missing:
        detail = ", ".join(missing) if missing else "git_hooks.py"
        print(f"错误：{HOOKS_REL} 中缺少 hook 文件：{detail}。", file=sys.stderr)
        return 2

    if os.name != "nt":
        # 非 Windows 平台确保三个入口带可执行位（受版本控制的模式下通常已经带）。
        for name in HOOK_NAMES:
            target = hooks_dir / name
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    configured = subprocess.run(
        ["git", "-C", str(root), "config", "--local", "core.hooksPath", HOOKS_REL],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if configured.returncode != 0:
        detail = configured.stderr.decode("utf-8", errors="replace").strip()
        print(f"错误：写入 core.hooksPath 失败：{detail}", file=sys.stderr)
        return 1

    print(f"已启用 Git Hooks：core.hooksPath={HOOKS_REL}（仅当前仓库，写入本地 .git/config）。")
    print("生效：pre-commit 校验记录追加；pre-push 逐提交复核；post-commit 自动推送 upstream。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
