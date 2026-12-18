#!/usr/bin/env python3
"""统计笔记库某个子目录（递归）下所有文本文件的词频，输出 JSON。

分词用 jieba，取词性后去掉动词与形容词，只保留名词、专名、英文词等。

用法：
    .venv\\Scripts\\python.exe v2026/12/wordcloud/analyze.py --dir Reading --top 150

只读取 .env 里 OBSIDIAN_VAULT_PATH 指向的库，不写任何绝对路径进产物。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import jieba
import jieba.posseg as pseg

# 词性过滤：去掉动词（v / vd / vn / vg …）和形容词（a / ad / an / ag …），
# 只保留名词、专名、英文词等。词性标记来自 jieba 的 ICTCLAS 风格 tagset。
DROP_POS_PREFIXES = ("v", "a")

TEXT_SUFFIXES = {".md", ".markdown", ".txt"}

FRONTMATTER_RE = re.compile(r"\A\ufeff?---\r?\n.*?\r?\n---[ \t]*\r?\n", re.S)
FENCE_RE = re.compile(r"```.*?```", re.S)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
URL_RE = re.compile(r"(?:https?|ftp)://\S+")
HTML_TAG_RE = re.compile(r"<[^>]{1,80}>")
MD_MARKS_RE = re.compile(r"^[ \t>#*+\-|]+|[*_~`]{1,3}", re.M)

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
ASCII_WORD_RE = re.compile(r"^[a-z][a-z'\-]*$")
DIGITS_RE = re.compile(r"^\d[\d.,%]*$")


def read_env(env_path: Path) -> dict[str, str]:
    """极简 .env 解析：KEY=VALUE，忽略注释与空行，去掉成对引号。"""
    data: dict[str, str] = {}
    if not env_path.exists():
        return data
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        data[key.strip()] = value
    return data


def clean_text(text: str) -> str:
    """剥掉 frontmatter、代码、链接、Markdown 标记等结构性噪声。"""
    text = FRONTMATTER_RE.sub("", text)
    text = FENCE_RE.sub(" ", text)
    text = INLINE_CODE_RE.sub(" ", text)
    text = IMAGE_RE.sub(" ", text)
    text = LINK_RE.sub(r"\1", text)
    text = WIKILINK_RE.sub(lambda m: m.group(1).split("|")[-1], text)
    text = URL_RE.sub(" ", text)
    text = HTML_TAG_RE.sub(" ", text)
    text = MD_MARKS_RE.sub(" ", text)
    return text


def load_stopwords(path: Path) -> set[str]:
    """每行可写多个词，按空白切分；# 开头为注释。"""
    words: set[str] = set()
    if not path.exists():
        return words
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for token in line.split():
            words.add(token.lower())
    return words


def is_kept(token: str, stopwords: set[str]) -> bool:
    t = token.strip().lower()
    if not t or t in stopwords:
        return False
    if DIGITS_RE.match(t):
        return False
    if CJK_RE.search(t):
        # 中文词至少两个字，避免单字碎片
        return len(t) >= 2 and not t.isdigit()
    if ASCII_WORD_RE.match(t):
        return len(t) >= 3
    return False


def iter_text_files(root: Path):
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES:
            yield path


def _force_utf8_console() -> None:
    """Windows 控制台默认可能是 cp1252，中文会编码失败。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    _force_utf8_console()
    base = Path(__file__).resolve().parent  # v2026/12/wordcloud
    project_root = base.parent  # v2026/12：.env 留在这一级
    ap = argparse.ArgumentParser(description="统计子目录词频并输出 JSON")
    ap.add_argument("--dir", required=True, help="相对笔记库根目录的子目录")
    ap.add_argument("--env", default=str(project_root / ".env"), help=".env 路径")
    ap.add_argument("--out", default=str(base / "data" / "wordfreq.json"), help="输出 JSON 路径")
    ap.add_argument("--top", type=int, default=150, help="保留前多少个词")
    args = ap.parse_args()

    env = read_env(Path(args.env))
    vault_raw = env.get("OBSIDIAN_VAULT_PATH", "")
    if not vault_raw:
        print("错误：.env 里没有 OBSIDIAN_VAULT_PATH", file=sys.stderr)
        return 2

    vault = Path(vault_raw).expanduser()
    target = (vault / args.dir) if not Path(args.dir).is_absolute() else Path(args.dir)
    if not target.is_dir():
        print(f"错误：子目录不存在 —— {args.dir}", file=sys.stderr)
        return 2

    stopwords = load_stopwords(base / "stopwords.txt")
    counter: Counter[str] = Counter()
    doc_counter: Counter[str] = Counter()
    files = 0
    tokens = 0

    jieba.setLogLevel(60)  # 静音

    for path in iter_text_files(target):
        try:
            raw = path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        files += 1
        body = clean_text(raw)
        seen: set[str] = set()
        for piece, flag in pseg.cut(body):
            # 先按词性过滤：动词、形容词一律不要
            if flag and flag[0] in DROP_POS_PREFIXES:
                continue
            if not is_kept(piece, stopwords):
                continue
            word = piece.strip().lower()
            counter[word] += 1
            tokens += 1
            if word not in seen:
                seen.add(word)
                doc_counter[word] += 1

    top_words = [[w, c] for w, c in counter.most_common(args.top)]

    payload = {
        "source": args.dir.replace("\\", "/"),
        "files": files,
        "tokens": tokens,
        "unique": len(counter),
        "top": args.top,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "words": top_words,
        "doc_freq": [[w, doc_counter[w]] for w, _ in top_words],
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"目录：{payload['source']}")
    print(f"文件：{files} 篇｜词元：{tokens}｜去重词：{len(counter)}｜保留：{len(top_words)}")
    print(f"输出：{out_path}")
    print("Top 20：")
    for w, c in top_words[:20]:
        print(f"  {w}\t{c}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
