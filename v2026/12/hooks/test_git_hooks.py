#!/usr/bin/env python3
"""git_hooks.py 的纯标准库单元测试。

运行：
    python -m unittest discover -s v2026/12/hooks -p "test_*.py" -v

只在内存里校验文本，不读写真实仓库；另有一条用例检查当前 README 可被解析。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import git_hooks  # noqa: E402
from git_hooks import HookError, validate_append  # noqa: E402

TODAY = date(2026, 12, 18)
MARKER = "\n## 目录结构"

OLD = (
    "# 演示\n\n"
    "## 对话记录\n\n"
    "### 2026-12-16 · 第 1 轮\n\n"
    "- 要求：建立目录。\n"
    "- 结果：完成。\n\n"
    "### 2026-12-17 · 第 2 轮\n\n"
    "- 要求：追加记录。\n"
    "- 结果：完成。\n\n"
    "## 目录结构\n\n"
    "```\n演示\n```\n"
)


def entry(number: int, day: str = "2026-12-18", body: str = "- 要求：本轮要求。\n- 结果：完成。") -> str:
    return f"### {day} · 第 {number} 轮\n\n{body}\n\n"


def append_entries(base: str, *entries: str) -> str:
    index = base.index(MARKER)
    added = "\n".join(item.rstrip("\n") for item in entries)
    return base[:index].rstrip("\n") + "\n\n" + added + "\n" + base[index:]


class ValidateAppendTests(unittest.TestCase):
    def test_valid_single_append(self):
        new = append_entries(OLD, entry(3))
        added = validate_append(OLD, new, today=TODAY)
        self.assertEqual([r.number for r in added], [3])
        self.assertEqual(added[0].date_text, "2026-12-18")
        self.assertIn("本轮要求", added[0].body)

    def test_valid_multiple_entries_in_one_commit(self):
        new = append_entries(OLD, entry(3), entry(4))
        added = validate_append(OLD, new, today=TODAY)
        self.assertEqual([r.number for r in added], [3, 4])

    def test_valid_crlf_is_normalized(self):
        new = append_entries(OLD, entry(3)).replace("\n", "\r\n")
        added = validate_append(OLD.replace("\n", "\r\n"), new, today=TODAY)
        self.assertEqual([r.number for r in added], [3])

    def test_new_document_must_start_at_round_one(self):
        with self.assertRaisesRegex(HookError, "第 1 轮"):
            validate_append(None, append_entries(OLD, entry(3)), today=TODAY)

    def test_reject_unchanged_readme(self):
        with self.assertRaisesRegex(HookError, "没有在.*追加新条目"):
            validate_append(OLD, OLD, today=TODAY)

    def test_reject_only_changes_outside_dialogue_without_new_entry(self):
        new = OLD.replace("```\n演示\n```", "```\n改过了\n```")
        with self.assertRaisesRegex(HookError, "没有在.*追加新条目"):
            validate_append(OLD, new, today=TODAY)

    def test_allow_editing_other_sections_when_entry_appended(self):
        edited = OLD.replace("```\n演示\n```", "```\n改过了\n```")
        new = append_entries(edited, entry(3))
        added = validate_append(OLD, new, today=TODAY)
        self.assertEqual([r.number for r in added], [3])

    def test_reject_append_outside_dialogue_section(self):
        new = OLD + "\n" + entry(3)
        with self.assertRaisesRegex(HookError, "没有在.*追加新条目"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_rewriting_history_even_with_new_entry(self):
        edited = OLD.replace("要求：建立目录。", "要求：改写了历史。")
        new = append_entries(edited, entry(3))
        with self.assertRaisesRegex(HookError, "已有的内容被修改或删除了"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_deleting_old_entries(self):
        trimmed = OLD.replace("### 2026-12-16 · 第 1 轮", "### 2026-12-16 · 第 0 轮")
        new = append_entries(trimmed, entry(3))
        with self.assertRaisesRegex(HookError, "已有的内容被修改或删除了"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_skipped_round_number(self):
        new = append_entries(OLD, entry(4))
        with self.assertRaisesRegex(HookError, "应为第 3 轮"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_duplicate_round_number(self):
        new = append_entries(OLD, entry(2))
        with self.assertRaisesRegex(HookError, "应为第 3 轮"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_non_consecutive_second_entry(self):
        new = append_entries(OLD, entry(3), entry(5))
        with self.assertRaisesRegex(HookError, "应为第 4 轮"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_malformed_heading(self):
        new = append_entries(OLD, "### 2026-12-18 - 第 3 轮\n\n- 正文。\n")
        with self.assertRaisesRegex(HookError, "必须以"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_malformed_extra_heading(self):
        new = append_entries(OLD, entry(3) + "### 附注\n\n- 不是轮次。\n")
        with self.assertRaisesRegex(HookError, "格式不正确的三级标题"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_plain_text_without_heading(self):
        new = append_entries(OLD, "- 只追加了一行字，没有标题。\n")
        with self.assertRaisesRegex(HookError, "必须以"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_empty_body(self):
        new = append_entries(OLD, entry(3, body=""))
        with self.assertRaisesRegex(HookError, "正文为空"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_wrong_date_for_today(self):
        new = append_entries(OLD, entry(3, day="2026-12-17"))
        with self.assertRaisesRegex(HookError, "提交当天 2026-12-18"):
            validate_append(OLD, new, today=TODAY)

    def test_reject_invalid_calendar_date(self):
        new = append_entries(OLD, entry(3, day="2026-02-30"))
        with self.assertRaisesRegex(HookError, "不是有效日期"):
            validate_append(OLD, new, today=None)

    def test_reject_date_going_backwards(self):
        new = append_entries(OLD, entry(3, day="2026-12-16"))
        with self.assertRaisesRegex(HookError, "早于上一条"):
            validate_append(OLD, new, today=None)

    def test_revalidation_without_today_allows_older_valid_date(self):
        # pre-push 复核历史提交时不拿“今天”比较，隔天重试推送仍可通过。
        new = append_entries(OLD, entry(3, day="2026-12-18"))
        added = validate_append(OLD, new, today=None)
        self.assertEqual([r.number for r in added], [3])

    def test_reject_missing_dialogue_section(self):
        with self.assertRaisesRegex(HookError, "找不到"):
            validate_append(OLD, "# 新文档\n\n没有对话记录。\n", today=TODAY)

    def test_reject_missing_new_readme(self):
        with self.assertRaisesRegex(HookError, "缺少新的"):
            validate_append(OLD, None, today=TODAY)

    def test_dialogue_at_end_of_file_without_next_section(self):
        base = OLD.replace(MARKER, "").rstrip("\n") + "\n"
        new = base + "\n" + entry(3)
        added = validate_append(base, new, today=TODAY)
        self.assertEqual([r.number for r in added], [3])


class RepositoryReadmeTests(unittest.TestCase):
    def test_current_readme_records_are_consecutive(self):
        readme = Path(__file__).resolve().parents[1] / "README.md"
        body = git_hooks.split_dialogue(readme.read_text(encoding="utf-8-sig"))
        records = git_hooks.parse_rounds(body)
        self.assertGreater(len(records), 0)
        self.assertEqual([r.number for r in records], list(range(1, len(records) + 1)))
        self.assertTrue(all(r.body for r in records))


class HookIntegrationTests(unittest.TestCase):
    """在临时仓库 + 临时裸远端里真实触发三个 hook，不碰当前仓库。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dt-hooks-test-")
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.work = root / "work"
        self.remote = root / "remote.git"

        self.env = os.environ.copy()
        self.env.update(
            {
                "GIT_AUTHOR_NAME": "Hook Test",
                "GIT_AUTHOR_EMAIL": "hook-test@example.invalid",
                "GIT_COMMITTER_NAME": "Hook Test",
                "GIT_COMMITTER_EMAIL": "hook-test@example.invalid",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )

        self._run(root, "init", "--bare", "-q", str(self.remote))
        self._run(root, "init", "-q", str(self.work))
        self._run(self.work, "symbolic-ref", "HEAD", "refs/heads/main")
        for key, value in (
            ("user.name", "Hook Test"),
            ("user.email", "hook-test@example.invalid"),
            ("core.autocrlf", "false"),
            ("commit.gpgsign", "false"),
        ):
            self._run(self.work, "config", "--local", key, value)

        self.readme = self.work / "v2026/12/README.md"
        self.readme.parent.mkdir(parents=True)
        self.readme.write_bytes(OLD.encode("utf-8"))
        self._run(self.work, "add", "--", "v2026/12/README.md")
        self._run(self.work, "commit", "-q", "-m", "chore: baseline")
        self._run(self.work, "remote", "add", "origin", self.remote.as_posix())
        self._run(self.work, "push", "-q", "-u", "origin", "main")
        self.baseline = self._out(self.work, "rev-parse", "HEAD")

        # 指向受版本控制的真实 hook 目录（当前仓库的绝对路径，仅存在于临时仓库配置里）。
        hooks_dir = Path(__file__).resolve().parent.as_posix()
        self._run(self.work, "config", "--local", "core.hooksPath", hooks_dir)

    def _run(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if check and proc.returncode != 0:
            self.fail(
                f"git {' '.join(args)} 意外失败（{proc.returncode}）：\n"
                + (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
            )
        return proc

    def _out(self, cwd: Path, *args: str) -> str:
        return (self._run(cwd, *args).stdout.decode("utf-8", errors="replace")).strip()

    @staticmethod
    def _text(proc: subprocess.CompletedProcess) -> str:
        output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        return f"rc={proc.returncode}\n{output}"

    def _remote_head(self) -> str:
        return self._out(self.remote, "rev-parse", "refs/heads/main")

    def _append_today(self, number: int) -> None:
        old = self.readme.read_text(encoding="utf-8")
        new = append_entries(old, entry(number, day=date.today().isoformat()))
        self.readme.write_bytes(new.encode("utf-8"))

    def test_missing_record_is_rejected_then_valid_commit_autopushes(self):
        (self.work / "note.txt").write_text("演示\n", encoding="utf-8")
        self._run(self.work, "add", "--", "note.txt")

        blocked = self._run(self.work, "commit", "-m", "feat: 未记录", check=False)
        self.assertNotEqual(blocked.returncode, 0, self._text(blocked))
        self.assertIn("[pre-commit] 拒绝", self._text(blocked))
        self.assertEqual(self._out(self.work, "rev-parse", "HEAD"), self.baseline)
        self.assertEqual(self._remote_head(), self.baseline)

        self._append_today(3)
        self._run(self.work, "add", "--", "v2026/12/README.md")
        accepted = self._run(self.work, "commit", "-m", "feat: 带记录", check=False)
        self.assertEqual(accepted.returncode, 0, self._text(accepted))
        self.assertIn("[pre-commit] 通过", self._text(accepted))
        self.assertIn("已自动推送", self._text(accepted))

        head = self._out(self.work, "rev-parse", "HEAD")
        self.assertNotEqual(head, self.baseline)
        self.assertEqual(self._remote_head(), head)
        self.assertEqual(self._out(self.work, "status", "--porcelain"), "")

    def test_no_verify_commit_stays_local_and_blocks_following_push(self):
        (self.work / "bad.txt").write_text("绕过校验的改动\n", encoding="utf-8")
        self._run(self.work, "add", "--", "bad.txt")
        bypassed = self._run(self.work, "commit", "--no-verify", "-m", "feat: 绕过 pre-commit", check=False)
        self.assertEqual(bypassed.returncode, 0, self._text(bypassed))

        local = self._out(self.work, "rev-parse", "HEAD")
        self.assertNotEqual(local, self.baseline)
        # post-commit 仍会自动推送，但 pre-push 会复核并拒绝。
        self.assertEqual(self._remote_head(), self.baseline)
        self.assertIn("[pre-push] 拒绝推送", self._text(bypassed))
        self.assertIn("自动推送失败", self._text(bypassed))

        manual = self._run(self.work, "push", "origin", "main", check=False)
        self.assertNotEqual(manual.returncode, 0, self._text(manual))
        self.assertIn("[pre-push] 拒绝推送", self._text(manual))
        self.assertEqual(self._remote_head(), self.baseline)

        # 即使下一笔提交合规，只要待推送范围里还夹着违规提交，就仍推不上去。
        self._append_today(3)
        self._run(self.work, "add", "--", "v2026/12/README.md")
        followup = self._run(self.work, "commit", "-m", "feat: 补记", check=False)
        self.assertEqual(followup.returncode, 0, self._text(followup))
        self.assertIn("[pre-commit] 通过", self._text(followup))
        self.assertIn("[pre-push] 拒绝推送", self._text(followup))
        self.assertNotEqual(self._out(self.work, "rev-parse", "HEAD"), local)
        self.assertEqual(self._remote_head(), self.baseline)


if __name__ == "__main__":
    unittest.main(verbosity=2)
