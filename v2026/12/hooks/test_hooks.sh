#!/bin/sh
# 纯 POSIX shell 集成测试：在临时仓库和临时裸远端中真实触发三个 hook。
# 用法（在仓库根目录）：sh v2026/12/hooks/test_hooks.sh
set -u

HOOK_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
TMP_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/dt-hooks-test.XXXXXX") || exit 1
cleanup() {
    trap - 0 1 2 15
    chmod -R u+w "$TMP_ROOT" 2>/dev/null || true
    rm -rf "$TMP_ROOT"
}
trap cleanup 0 1 2 15

WORK="$TMP_ROOT/work"
REMOTE="$TMP_ROOT/remote.git"
LOG="$TMP_ROOT/last.log"
TOTAL=0

export GIT_AUTHOR_NAME="Hook Test"
export GIT_AUTHOR_EMAIL="hook-test@example.invalid"
export GIT_COMMITTER_NAME="Hook Test"
export GIT_COMMITTER_EMAIL="hook-test@example.invalid"
export GIT_TERMINAL_PROMPT=0

G() { git -C "$WORK" "$@"; }
remote_head() { git --git-dir "$REMOTE" rev-parse refs/heads/main; }
same() {
    if [ "$2" = "$3" ]; then
        pass "$1"
    else
        echo "  期望: $2" >&2
        echo "  实际: $3" >&2
        fail "$1"
    fi
}
pass() { TOTAL=$((TOTAL + 1)); echo "ok $TOTAL - $1"; }
fail() {
    TOTAL=$((TOTAL + 1))
    echo "not ok $TOTAL - $1" >&2
    if [ -f "$LOG" ]; then sed 's/^/    /' "$LOG" >&2; fi
    exit 1
}
run_ok() {
    desc=$1
    shift
    if "$@" >"$LOG" 2>&1; then pass "$desc"; else fail "$desc"; fi
}
run_fail() {
    desc=$1
    shift
    if "$@" >"$LOG" 2>&1; then fail "$desc（本应失败）"; else pass "$desc"; fi
}
log_has() {
    if grep -F -- "$2" "$LOG" >/dev/null 2>&1; then pass "$1"; else fail "$1"; fi
}

# 准备：临时工作仓库与临时裸远端，先做一次不挂载 hook 的基线提交。
mkdir -p "$WORK/v2026/12" || exit 1
cp -R "$HOOK_DIR" "$WORK/v2026/12/hooks" || exit 1
cat >"$WORK/v2026/12/README.md" <<'EOF'
# 测试仓库

## 对话记录

### 2026-12-18 · 第 1 轮

- 要求：初始记录。
- 结果：完成。

## 目录结构
EOF
git init -q --bare "$REMOTE" || exit 1
git init -q "$WORK" || exit 1
G symbolic-ref HEAD refs/heads/main || exit 1
G config --local user.name "Hook Test" || exit 1
G config --local user.email "hook-test@example.invalid" || exit 1
G config --local core.autocrlf false || exit 1
G config --local commit.gpgsign false || exit 1
G add -- v2026/12/README.md v2026/12/hooks || exit 1
G commit -q -m "chore: baseline" || exit 1
G remote add origin "$REMOTE" || exit 1
G push -q -u origin main || exit 1
run_ok "挂载：git config --local core.hooksPath v2026/12/hooks" G config --local core.hooksPath v2026/12/hooks

# 1. 只修改其他文件、不改 README：pre-commit 拒绝。
BEFORE=$(G rev-parse HEAD) || exit 1
printf 'demo\n' >"$WORK/note.txt"
G add -- note.txt || exit 1
run_fail "pre-commit 拒绝没有改动 README 的提交" G commit -m "feat: no record"
log_has "拒绝时提示 README 没有暂存改动" "[pre-commit] 拒绝提交"
same "被拒后 HEAD 不变" "$BEFORE" "$(G rev-parse HEAD)"

# 2. 暂存 README 改动后允许提交，post-commit 自动推送，pre-push 放行。
printf '\n### 2026-12-18 · 第 2 轮\n\n- 结果：补充记录。\n' >>"$WORK/v2026/12/README.md"
G add -- v2026/12/README.md || exit 1
run_ok "pre-commit 允许 README 有暂存改动的提交" G commit -m "docs: add record"
log_has "post-commit 自动推送成功" "[post-commit] 已自动推送"
GOOD=$(G rev-parse HEAD) || exit 1
same "远端已收到合规提交" "$GOOD" "$(remote_head)"

# 3. 用 --no-verify 绕过 pre-commit：自动推送被 pre-push 拒绝，手动推送也拒绝。
printf 'bad\n' >"$WORK/bad.txt"
G add -- bad.txt || exit 1
run_ok "git commit --no-verify 能在本地生成提交" G commit --no-verify -m "feat: bypass"
log_has "post-commit 的自动推送被 pre-push 拒绝" "[pre-push] 拒绝推送"
BAD=$(G rev-parse HEAD) || exit 1
same "违规提交未进入远端" "$GOOD" "$(remote_head)"
run_fail "手动 git push 违规提交同样被拒绝" G push origin main
log_has "手动推送输出拒绝提示" "[pre-push] 拒绝推送"
same "手动推送被拒后远端仍不变" "$GOOD" "$(remote_head)"

# 4. 后续提交合规，但同一推送范围里仍带着违规旧提交，也必须被拒。
printf '\n### 2026-12-18 · 第 3 轮\n\n- 结果：补记。\n' >>"$WORK/v2026/12/README.md"
G add -- v2026/12/README.md || exit 1
run_ok "后续合规提交可以通过 pre-commit" G commit -m "docs: add record after bypass"
log_has "自动推送仍因范围内的违规旧提交被拒" "[pre-push] 拒绝推送"
NEXT=$(G rev-parse HEAD) || exit 1
if [ "$NEXT" != "$BAD" ]; then pass "后续提交已在本地生成"; else fail "后续提交已在本地生成"; fi
same "远端保持在最后一个全部合规的提交" "$GOOD" "$(remote_head)"

echo "全部 $TOTAL 项检查通过。"
