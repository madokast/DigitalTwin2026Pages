#!/usr/bin/env python3
"""一键刷新词云与支出 HTML（完全从 Obsidian 源数据重新读取与计算）。

用法（仓库根目录）：
    .venv\\Scripts\\python.exe v2026/12/refresh.py

流程：
1. 词云：analyze.py 从 .env 的 OBSIDIAN_VAULT_PATH 下 Reading 目录全量重算，写入
   系统临时目录；render.py 从临时词频 JSON 渲染临时 wordcloud.html。
2. 支出：build.py 不带 --skip-collect 全量读取 Obsidian 的 Privacy/Bills，把明细与
   统计写入系统临时目录，再生成临时支出 index.html。
3. 两个流程都成功后，才把两个 HTML 原子替换进仓库；中间 JSON（含敏感明细与带时间戳的
   统计）只留在临时目录并随退出删除，因此不会改动已跟踪的 wordfreq.json / stats.json。
4. git status 检查：
   - 没有变化：不提交；
   - 所有变化都恰好是两个目标 HTML：绕过 Git Hooks 提交并推送；
   - 出现任何其他变化：打印警告，不提交也不推送（改动保留在工作区，退出码 3）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Sequence


PROJECT_DIR = Path(__file__).resolve().parent  # v2026/12
REPO_ROOT = PROJECT_DIR.parent.parent
ENV_PATH = PROJECT_DIR / ".env"
WORDCLOUD_DIR = PROJECT_DIR / "wordcloud"
EXPENSE_DIR = PROJECT_DIR / "expense_insights"
WORDCLOUD_TARGET = WORDCLOUD_DIR / "wordcloud.html"
EXPENSE_TARGET = EXPENSE_DIR / "index.html"
ALLOWED_PATHS = frozenset(
    path.relative_to(REPO_ROOT).as_posix()
    for path in (WORDCLOUD_TARGET, EXPENSE_TARGET)
)
COMMIT_MESSAGE = "chore: 一键刷新词云与支出页面"


class RefreshError(RuntimeError):
    """刷新流程或 git 执行失败。"""


class GitGuardWarning(RuntimeError):
    """刷新后有 HTML 之外的改动，拒绝提交推送。"""


def _print_stream(text: str, *, error: bool = False) -> None:
    if not text:
        return
    stream = sys.stderr if error else sys.stdout
    print(text.rstrip(), file=stream, flush=True)


def _pipeline_python() -> str:
    """优先用仓库虚拟环境的解释器（jieba 装在那里）；不存在时退回当前解释器。"""
    for candidate in (
        REPO_ROOT / ".venv" / "Scripts" / "python.exe",
        REPO_ROOT / ".venv" / "bin" / "python",
    ):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _choose_temp_parent() -> Path:
    """选一个可写且在仓库之外的临时父目录（无法写系统临时目录时退回 .git）。"""
    candidates: list[Path] = []
    for key in ("TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(key)
        if value:
            candidates.append(Path(value))
    try:
        candidates.append(Path(tempfile.gettempdir()))
    except OSError:
        pass
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
            continue
        try:
            with tempfile.TemporaryDirectory(prefix="dt-refresh-probe-", dir=str(resolved)):
                pass
            return resolved
        except OSError:
            continue
    git_dir = REPO_ROOT / ".git"
    if git_dir.is_dir():
        return git_dir
    raise RefreshError("找不到可用于中间文件的仓库外可写目录")


def _run_command(label: str, command: Sequence[str]) -> None:
    print(f"[refresh] {label} …", flush=True)
    child_env = os.environ.copy()
    child_env["PYTHONUTF8"] = "1"
    child_env["PYTHONIOENCODING"] = "utf-8"
    try:
        result = subprocess.run(
            command,
            cwd=REPO_ROOT,
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise RefreshError(f"{label}无法启动：{exc}") from exc
    _print_stream(result.stdout)
    _print_stream(result.stderr, error=True)
    if result.returncode != 0:
        raise RefreshError(f"{label}失败（退出码 {result.returncode}）")


def _generate_html_outputs(temp_dir: Path, python_exe: str) -> tuple[Path, Path]:
    wordfreq_path = temp_dir / "wordfreq.json"
    wordcloud_html = temp_dir / "wordcloud.html"
    bills_path = temp_dir / "bills.json"
    stats_path = temp_dir / "stats.json"
    expense_html = temp_dir / "expense-index.html"

    _run_command(
        "词云 1/2：从 Obsidian 的 Reading 全量统计词频",
        [
            python_exe,
            "-B",
            str(WORDCLOUD_DIR / "analyze.py"),
            "--env",
            str(ENV_PATH),
            "--dir",
            "Reading",
            "--top",
            "150",
            "--out",
            str(wordfreq_path),
        ],
    )
    _run_command(
        "词云 2/2：渲染 wordcloud.html",
        [
            python_exe,
            "-B",
            str(WORDCLOUD_DIR / "render.py"),
            "--in",
            str(wordfreq_path),
            "--out",
            str(wordcloud_html),
        ],
    )
    _run_command(
        "支出：从 Obsidian 全量收集账单、分析并渲染 index.html",
        [
            python_exe,
            "-B",
            str(EXPENSE_DIR / "build.py"),
            "--env",
            str(ENV_PATH),
            "--bills",
            str(bills_path),
            "--stats",
            str(stats_path),
            "--html",
            str(expense_html),
        ],
    )
    for path in (wordcloud_html, expense_html):
        if not path.is_file() or path.stat().st_size == 0:
            raise RefreshError(f"未生成有效的 HTML 产物：{path.name}")
    return wordcloud_html, expense_html


def _atomic_install(source: Path, target: Path) -> None:
    data = source.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=".refresh-", suffix=".tmp", dir=str(target.parent)
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
        temp_name = None
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def _install_outputs(wordcloud_html: Path, expense_html: Path) -> None:
    original_wordcloud = WORDCLOUD_TARGET.read_bytes() if WORDCLOUD_TARGET.exists() else None
    original_expense = EXPENSE_TARGET.read_bytes() if EXPENSE_TARGET.exists() else None
    installed: list[Path] = []
    try:
        for source, target in ((wordcloud_html, WORDCLOUD_TARGET), (expense_html, EXPENSE_TARGET)):
            _atomic_install(source, target)
            installed.append(target)
    except OSError as exc:
        # 第二个文件写入失败时，尽量恢复已经替换的第一个文件，避免半刷新状态。
        for target, original in (
            (WORDCLOUD_TARGET, original_wordcloud),
            (EXPENSE_TARGET, original_expense),
        ):
            if target not in installed or original is None:
                continue
            try:
                target.write_bytes(original)
            except OSError:
                pass
        raise RefreshError(f"写入 HTML 失败：{exc}") from exc


def _run_git(
    args: Sequence[str], *, hooks_dir: Path | None = None
) -> subprocess.CompletedProcess[str]:
    command = ["git"]
    if hooks_dir is not None:
        command.extend(["-c", f"core.hooksPath={hooks_dir.as_posix()}"])
    command.extend(args)
    try:
        return subprocess.run(
            command,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
        )
    except OSError as exc:
        raise RefreshError(f"无法执行 git：{exc}") from exc


def _parse_status_paths(output: str) -> list[str]:
    tokens = output.split("\0")
    paths: set[str] = set()
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry:
            continue
        if len(entry) < 4:
            raise RefreshError(f"无法解析 git status 输出：{entry!r}")
        status = entry[:2]
        path = entry[3:]
        if status != "!!":
            paths.add(path)
        if "R" in status or "C" in status:
            if index < len(tokens):
                original = tokens[index]
                index += 1
                if original:
                    paths.add(original)
    return sorted(paths)


def _changed_paths() -> list[str]:
    result = _run_git(["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    if result.returncode != 0:
        raise RefreshError(f"git status 失败：{result.stderr.strip()}")
    return _parse_status_paths(result.stdout)


def _upstream_target() -> tuple[str, str, str]:
    branch_result = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"])
    branch = branch_result.stdout.strip()
    if branch_result.returncode != 0 or not branch:
        raise GitGuardWarning("当前处于游离 HEAD，没有可推送分支，未提交")
    remote_result = _run_git(["config", "--get", f"branch.{branch}.remote"])
    merge_result = _run_git(["config", "--get", f"branch.{branch}.merge"])
    remote = remote_result.stdout.strip()
    merge = merge_result.stdout.strip()
    if remote_result.returncode != 0 or merge_result.returncode != 0 or not remote or not merge:
        raise GitGuardWarning(f"分支 {branch} 未配置 upstream，未提交")
    return branch, remote, merge


def _commit_and_push_if_safe(work_dir: Path) -> int:
    changed = _changed_paths()
    if not changed:
        print("[refresh] Git 检查：没有变化，无需提交或推送。", flush=True)
        return 0

    unexpected = [path for path in changed if path not in ALLOWED_PATHS]
    if unexpected:
        listing = "、".join(unexpected)
        raise GitGuardWarning(
            f"刷新后的改动不局限于目标 HTML，检测到其他路径：{listing}；未提交、未推送"
        )

    branch, remote, merge = _upstream_target()
    add_result = _run_git(["add", "--", *changed])
    if add_result.returncode != 0:
        raise RefreshError(f"git add 失败：{add_result.stderr.strip()}")
    staged_result = _run_git(["diff", "--cached", "--name-only", "-z"])
    if staged_result.returncode != 0:
        raise RefreshError(f"无法核对暂存区：{staged_result.stderr.strip()}")
    staged = sorted(path for path in staged_result.stdout.split("\0") if path)
    if not staged or any(path not in ALLOWED_PATHS for path in staged):
        raise GitGuardWarning(
            "暂存区包含目标 HTML 之外的改动，未提交、未推送："
            + "、".join(path for path in staged if path not in ALLOWED_PATHS)
        )

    empty_hooks_dir = work_dir / "disabled-hooks"
    empty_hooks_dir.mkdir(parents=True, exist_ok=True)
    commit_result = _run_git(
        ["commit", "--no-verify", "-m", COMMIT_MESSAGE], hooks_dir=empty_hooks_dir
    )
    if commit_result.returncode != 0:
        _print_stream(commit_result.stdout)
        _print_stream(commit_result.stderr, error=True)
        raise RefreshError("git commit 失败")
    _print_stream(commit_result.stdout)

    head_result = _run_git(["rev-parse", "--short", "HEAD"])
    commit_short = head_result.stdout.strip() if head_result.returncode == 0 else "未知"
    push_result = _run_git(
        ["push", "--no-verify", remote, f"HEAD:{merge}"], hooks_dir=empty_hooks_dir
    )
    if push_result.returncode != 0:
        _print_stream(push_result.stderr, error=True)
        raise RefreshError(
            f"已生成 {branch} 本地提交 {commit_short}，但 git push 失败；尚未推送成功"
        )
    print(
        f"[refresh] 已提交并推送 {commit_short}（{branch} → {remote} {merge}；本次绕过 Git Hooks）。",
        flush=True,
    )
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    try:
        if not ENV_PATH.is_file():
            raise RefreshError("未找到 v2026/12/.env，无法从 Obsidian 读取数据")
        python_exe = _pipeline_python()
        temp_parent = _choose_temp_parent()
        with tempfile.TemporaryDirectory(prefix="dt-refresh-", dir=str(temp_parent)) as temp_name:
            temp_dir = Path(temp_name)
            wordcloud_html, expense_html = _generate_html_outputs(temp_dir, python_exe)
            _install_outputs(wordcloud_html, expense_html)
            print(
                "[refresh] 两个 HTML 已从 Obsidian 源数据全量刷新（中间 JSON 使用临时文件，未改动）。",
                flush=True,
            )
            return _commit_and_push_if_safe(temp_dir)
    except GitGuardWarning as exc:
        print(f"[refresh] 警告：{exc}。", file=sys.stderr, flush=True)
        return 3
    except RefreshError as exc:
        print(f"[refresh] 警告：{exc}；未提交，未推送。", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
