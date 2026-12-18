#!/usr/bin/env python3
"""本仓库的 Git Hook 校验逻辑（仅依赖标准库）。

三个入口：
    pre-commit   校验暂存区里的 README 是否按约定追加了本轮对话记录；
    pre-push     逐提交复核本次要推送的新提交，防止 --no-verify 绕过；
    post-commit  提交成功后自动快进推送到当前分支的 upstream。

约定原文见 v2026/12/README.md 的「对话记录约定」与「Git Hooks（硬性约束）」。
"""
from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from typing import Optional

README_PATH = "v2026/12/README.md"
DIALOGUE_SECTION_RE = re.compile(r"(?m)^##[ \t]+对话记录[ \t]*$")
NEXT_SECTION_RE = re.compile(r"(?m)^##[ \t]+\S")
ROUND_HEADING_RE = re.compile(r"(?m)^### (\d{4}-\d{2}-\d{2}) · 第 (\d+) 轮[ \t]*$")
H3_RE = re.compile(r"(?m)^###[ \t]")


class HookError(Exception):
    """校验未通过；消息直接展示给提交者。"""


@dataclass(frozen=True)
class RoundRecord:
    number: int
    date_text: str
    body: str


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def split_dialogue(text: str) -> str:
    """取出「## 对话记录」到下一个二级标题（或文末）之间的原始内容。"""
    normalized = _normalize(text)
    match = DIALOGUE_SECTION_RE.search(normalized)
    if match is None:
        raise HookError(f"{README_PATH} 中找不到「## 对话记录」一节")
    rest = normalized[match.end():]
    next_heading = NEXT_SECTION_RE.search(rest)
    return rest[: next_heading.start()] if next_heading else rest


def parse_rounds(section_body: str) -> list[RoundRecord]:
    matches = list(ROUND_HEADING_RE.finditer(section_body))
    records: list[RoundRecord] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section_body)
        records.append(
            RoundRecord(
                number=int(match.group(2)),
                date_text=match.group(1),
                body=section_body[match.end():end].strip(),
            )
        )
    return records


def validate_append(
    old_text: Optional[str],
    new_text: Optional[str],
    *,
    today: Optional[date] = None,
) -> list[RoundRecord]:
    """校验 new_text 相对 old_text 只在对话记录末尾追加了合规条目。

    返回本次新增的条目；today 不为 None 时要求新条目的日期就是当天。
    pre-commit 传当天日期；pre-push 复核历史提交时不比较“今天”。
    """
    if not new_text:
        raise HookError(f"缺少新的 {README_PATH}（暂存区或提交中没有该文件）")

    new_body = split_dialogue(new_text)
    if old_text is None:
        old_body = ""
        old_rounds: list[RoundRecord] = []
    else:
        old_body = split_dialogue(old_text)
        old_rounds = parse_rounds(old_body)

    if not new_body.startswith(old_body):
        raise HookError(
            "「对话记录」里已有的内容被修改或删除了；只允许在末尾追加，不得覆盖历史记录"
        )

    tail = new_body[len(old_body):]
    if not tail.strip():
        raise HookError(
            f"没有在 {README_PATH} 的「对话记录」末尾追加新条目；请先记录本轮再提交"
        )

    first_line = next(line for line in tail.splitlines() if line.strip())
    if ROUND_HEADING_RE.match(first_line) is None:
        raise HookError(
            "追加内容必须以 `### YYYY-MM-DD · 第 N 轮` 标题开头，"
            "并且写在「对话记录」一节内、下一个 `##` 标题之前"
        )

    new_rounds = parse_rounds(new_body)
    appended = new_rounds[len(old_rounds):]
    raw_h3 = [line for line in tail.splitlines() if H3_RE.match(line)]
    if len(raw_h3) != len(appended) or not appended:
        raise HookError(
            "新增条目里有格式不正确的三级标题；正确格式：`### YYYY-MM-DD · 第 N 轮`"
        )

    expected = old_rounds[-1].number + 1 if old_rounds else 1
    previous_day: Optional[date] = None
    if old_rounds:
        try:
            previous_day = date.fromisoformat(old_rounds[-1].date_text)
        except ValueError as exc:
            raise HookError(
                f"历史记录中第 {old_rounds[-1].number} 轮的日期格式无效：{old_rounds[-1].date_text}"
            ) from exc

    for record in appended:
        try:
            day = date.fromisoformat(record.date_text)
        except ValueError as exc:
            raise HookError(f"第 {record.number} 轮的日期不是有效日期：{record.date_text}") from exc

        if record.number != expected:
            raise HookError(
                f"轮次必须连续：上一条为第 {expected - 1} 轮，新条目应为第 {expected} 轮，"
                f"实际写的是第 {record.number} 轮"
            )
        if not record.body:
            raise HookError(f"第 {record.number} 轮只有标题，正文为空；请写清要求、处理与结果")
        if previous_day is not None and day < previous_day:
            raise HookError(
                f"第 {record.number} 轮的日期 {record.date_text} 早于上一条的 {previous_day.isoformat()}，"
                "记录须按时间顺序追加"
            )
        if today is not None and day != today:
            raise HookError(
                f"第 {record.number} 轮的日期必须是提交当天 {today.isoformat()}，"
                f"实际写的是 {record.date_text}"
            )

        expected += 1
        previous_day = day

    return appended


# ---------------------------------------------------------------------------
# Git 命令与各 hook 入口
# ---------------------------------------------------------------------------

def _run_git(*args: str, input_bytes: Optional[bytes] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise HookError("找不到 git 命令") from exc


def _read_git_text(spec: str) -> Optional[str]:
    """读取 git 对象文本；对象不存在返回 None。"""
    proc = _run_git("show", spec)
    if proc.returncode != 0:
        return None
    try:
        return proc.stdout.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HookError(f"{README_PATH} 不是有效的 UTF-8 文本") from exc


def _git_config(key: str) -> Optional[str]:
    proc = _run_git("config", "--get", key)
    if proc.returncode != 0:
        return None
    value = proc.stdout.decode("utf-8", errors="replace").strip()
    return value or None


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").strip()


def _reject(hook: str, message: str, hint: Optional[str] = None) -> int:
    print(f"[{hook}] 拒绝：{message}", file=sys.stderr)
    if hint:
        print(hint, file=sys.stderr)
    return 1


def cmd_pre_commit() -> int:
    try:
        old_text = _read_git_text("HEAD:" + README_PATH)
        new_text = _read_git_text(":" + README_PATH)
        appended = validate_append(old_text, new_text, today=date.today())
    except HookError as exc:
        return _reject(
            "pre-commit",
            str(exc),
            "提示：请按 README 的「对话记录约定」在本 README 的「对话记录」末尾追加本轮记录，"
            "并把改动一起提交；不要用 --no-verify 绕过。",
        )
    rounds = "、".join(str(record.number) for record in appended)
    print(f"[pre-commit] 通过：已追加对话记录（第 {rounds} 轮）。")
    return 0


def _validate_commit(sha: str) -> Optional[str]:
    """按提交内容复核：相对第一个父提交，必须合规追加对话记录。"""
    parents_proc = _run_git("show", "-s", "--format=%P", sha)
    if parents_proc.returncode != 0:
        return f"无法读取提交元数据：{_decode(parents_proc.stderr)}"
    parents = _decode(parents_proc.stdout).split()
    try:
        old_text = _read_git_text(f"{parents[0]}:{README_PATH}") if parents else None
        new_text = _read_git_text(f"{sha}:{README_PATH}")
        validate_append(old_text, new_text)
    except HookError as exc:
        return str(exc)
    return None


def cmd_pre_push() -> int:
    data = sys.stdin.buffer.read()
    checked = 0
    failures: list[tuple[str, str]] = []

    for raw_line in _decode(data).splitlines():
        parts = raw_line.split()
        if len(parts) != 4:
            continue
        _local_ref, local_sha, remote_ref, remote_sha = parts
        if not local_sha.strip("0"):
            continue  # 删除远端引用，没有新提交
        # 按远端目标判断是否分支更新：post-commit 以 HEAD:refs/heads/xxx 推送时，
        # local_ref 是 "HEAD" 而不是 "refs/heads/xxx"，不能用 local_ref 过滤。
        if not remote_ref.startswith("refs/heads/"):
            continue  # 只约束分支；推标签不引入新的分支提交

        if not remote_sha.strip("0"):
            # 新建远端分支：只需复核尚未被任何远端跟踪分支包含的提交
            rev = _run_git("rev-list", "--reverse", local_sha, "--not", "--remotes")
        else:
            rev = _run_git("rev-list", "--reverse", f"{remote_sha}..{local_sha}")
        if rev.returncode != 0:
            failures.append((local_sha, f"无法计算待推送提交范围：{_decode(rev.stderr)}"))
            continue

        for sha in _decode(rev.stdout).split():
            checked += 1
            error = _validate_commit(sha)
            if error is not None:
                failures.append((sha, error))

    if failures:
        print("[pre-push] 拒绝推送：以下待推送提交没有通过对话记录硬校验：", file=sys.stderr)
        for sha, error in failures:
            print(f"  - {sha[:7]}：{error}", file=sys.stderr)
        print(
            "提示：请在 README 的「对话记录」末尾追加对应轮次的记录并重新提交；"
            "不要用 git push --no-verify 绕过。",
            file=sys.stderr,
        )
        return 1

    if checked:
        print(f"[pre-push] 通过：{checked} 个待推送提交均已合规追加对话记录。")
    return 0


def cmd_post_commit() -> int:
    branch_proc = _run_git("symbolic-ref", "--quiet", "--short", "HEAD")
    if branch_proc.returncode != 0:
        print(
            "[post-commit] 警告：当前处于游离 HEAD，不属于任何分支，无法自动推送；本次提交仍在本地。",
            file=sys.stderr,
        )
        return 1

    branch = _decode(branch_proc.stdout)
    remote = _git_config(f"branch.{branch}.remote")
    merge = _git_config(f"branch.{branch}.merge")
    if not remote or not merge:
        print(
            f"[post-commit] 警告：当前分支 {branch} 没有配置 upstream，无法自动推送。\n"
            f"请执行 git push -u origin {branch} 并确认推送成功。",
            file=sys.stderr,
        )
        return 1

    try:
        proc = _run_git("push", remote, f"HEAD:{merge}")
    except HookError as exc:
        print(f"[post-commit] 警告：自动推送失败：{exc}", file=sys.stderr)
        return 1

    if proc.returncode != 0:
        print(
            "[post-commit] 警告：提交已生成，但自动推送失败；提交仍保留在本地，尚未推送成功。\n"
            + _decode(proc.stderr)
            + "\n恢复网络或权限后请手动执行 git push，并确认成功后再汇报。",
            file=sys.stderr,
        )
        return 1

    head = _run_git("rev-parse", "--short", "HEAD")
    short_sha = _decode(head.stdout) if head.returncode == 0 else "(未知)"
    print(f"[post-commit] 已自动推送 {short_sha} 到 {remote} 的 {merge}。")
    return 0


def _force_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    _force_utf8_console()
    commands = {
        "pre-commit": cmd_pre_commit,
        "pre-push": cmd_pre_push,
        "post-commit": cmd_post_commit,
    }
    if len(sys.argv) < 2 or sys.argv[1] not in commands:
        print("用法：git_hooks.py {pre-commit|pre-push|post-commit}", file=sys.stderr)
        return 2
    try:
        return commands[sys.argv[1]]()
    except HookError as exc:
        print(f"[git-hook] 错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
