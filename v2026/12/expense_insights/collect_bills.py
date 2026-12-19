#!/usr/bin/env python3
"""把笔记库 Privacy/Bills/ 下的全部明细账单收集为单个 JSON。

这是唯一读取账单源文件的环节；后续统计分析与页面只读生成的 JSON。
输出含逐笔金额与备注等敏感明细，默认写到 data/bills.json，已被 .gitignore 忽略，禁止提交。

用法：
    .venv\\Scripts\\python.exe v2026/12/expense_insights/collect_bills.py
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
BILLS_REL = Path("Privacy") / "Bills"
REQUIRED_FIELDS = ("date", "category", "amount", "note", "tags")
BILL_NAME_RE = re.compile(r"^bill-(\d{8})-(auto|diary)-(.+)-(\d+)\.md$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AMOUNT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


class BillFormatError(ValueError):
    """账单 Markdown 的结构或字段不合法。"""


def _force_utf8_console() -> None:
    """Windows 控制台默认可能是 cp1252，中文会编码失败。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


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


def _frontmatter_lines(path: Path) -> list[str]:
    """返回 --- 之间的行；找不到首尾分隔符时报错。"""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if not lines or lines[0].strip() != "---":
        raise BillFormatError("frontmatter 缺少起始 ---")
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            return lines[1:end]
    raise BillFormatError("frontmatter 缺少结束 ---")


def read_bill_fields(path: Path) -> tuple[dict[str, Any], list[str]]:
    """解析账单的 YAML frontmatter（只支持本项目用到的简单标量 + 列表）。"""
    fm_lines = _frontmatter_lines(path)
    fields: dict[str, Any] = {}
    tags: list[str] = []
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line[0].isspace():
            raise BillFormatError(f"frontmatter 第 {i + 2} 行：意外的缩进行")
        key, sep, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if not sep or not key:
            raise BillFormatError(f"frontmatter 第 {i + 2} 行：无法解析")
        if key in fields:
            raise BillFormatError(f"字段 {key!r} 重复")
        if key == "tags":
            if value:
                if not (value.startswith("[") and value.endswith("]")):
                    raise BillFormatError("tags 必须是列表")
                tags = [
                    item.strip().strip("\"'")
                    for item in value[1:-1].split(",")
                    if item.strip()
                ]
                i += 1
            else:
                i += 1
                while i < len(fm_lines) and fm_lines[i][:1].isspace():
                    item = fm_lines[i].strip()
                    if not item or item.startswith("#"):
                        i += 1
                        continue
                    if not item.startswith("- "):
                        raise BillFormatError(f"frontmatter 第 {i + 2} 行：tags 下只支持列表项")
                    tags.append(item[2:].strip().strip("\"'"))
                    i += 1
            fields["tags"] = tags
        else:
            fields[key] = value
            i += 1

    missing = [key for key in REQUIRED_FIELDS if key not in fields]
    if missing:
        raise BillFormatError("缺少字段：" + "、".join(missing))
    extra = [key for key in fields if key not in REQUIRED_FIELDS]
    if extra:
        raise BillFormatError("多余字段：" + "、".join(extra))
    if "bill" not in tags:
        raise BillFormatError("tags 里没有 bill")
    return fields, tags


def load_categories(path: Path) -> list[str]:
    """读取 categories.md 里 tags 定义的分类顺序。"""
    ordered: list[str] = []
    in_tags = False
    for line in _frontmatter_lines(path):
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if item == "tags:":
            in_tags = True
            continue
        if in_tags and item.startswith("- "):
            ordered.append(item[2:].strip().strip("\"'"))
            continue
        break
    if not ordered:
        raise BillFormatError("categories.md 里没有找到 tags 分类列表")
    if len(set(ordered)) != len(ordered):
        raise BillFormatError("categories.md 有重复分类")
    return ordered


def parse_bill(path: Path, bills_root: Path) -> dict[str, Any]:
    """解析并校验一条账单；返回供下游使用的标准化记录。"""
    rel = path.relative_to(bills_root)
    match = BILL_NAME_RE.fullmatch(path.name)
    if not match:
        raise BillFormatError("文件名不符合 bill-YYYYMMDD-<auto|diary>-<分类>-<序号>.md")

    fields, _tags = read_bill_fields(path)
    date_text = fields["date"]
    if not isinstance(date_text, str) or not DATE_RE.fullmatch(date_text):
        raise BillFormatError("date 不是 YYYY-MM-DD")
    try:
        date.fromisoformat(date_text)
    except ValueError as exc:
        raise BillFormatError(f"date 不是合法日期：{exc}") from exc

    year, month, day = date_text.split("-")
    if len(rel.parts) != 4 or rel.parts[:3] != (year, month, day):
        raise BillFormatError("date 与 年/月/日 目录不一致")
    if match.group(1) != f"{year}{month}{day}":
        raise BillFormatError("date 与文件名不一致")

    category = fields["category"]
    if not isinstance(category, str) or not category:
        raise BillFormatError("category 为空")
    if match.group(3) != category:
        raise BillFormatError("category 与文件名不一致")

    amount_text = fields["amount"]
    if not isinstance(amount_text, str) or not AMOUNT_RE.fullmatch(amount_text):
        raise BillFormatError(f"amount 不是合法数字：{amount_text!r}")
    amount = float(amount_text)
    if not math.isfinite(amount):
        raise BillFormatError(f"amount 不是有限数字：{amount_text!r}")

    return {
        "date": date_text,
        "category": category,
        "amount": amount,
        "note": fields["note"],
        "origin": match.group(2),
        "file": rel.as_posix(),
    }


def collect_bills(bills_root: Path) -> dict[str, Any]:
    categories = load_categories(bills_root / "categories.md")

    paths = [
        path
        for path in bills_root.rglob("*.md")
        if len(path.relative_to(bills_root).parts) == 4
    ]
    paths.sort(key=lambda p: p.relative_to(bills_root).as_posix())

    records: list[dict[str, Any]] = []
    errors: list[str] = []
    for path in paths:
        try:
            records.append(parse_bill(path, bills_root))
        except (BillFormatError, OSError) as exc:
            rel = path.relative_to(bills_root).as_posix()
            errors.append(f"{rel}: {exc}")

    if errors:
        for message in errors[:20]:
            print(f"  {message}", file=sys.stderr)
        if len(errors) > 20:
            print(f"  ……另有 {len(errors) - 20} 条", file=sys.stderr)
        raise BillFormatError(f"{len(errors)} 条账单解析失败，未写出 JSON")
    if not records:
        raise BillFormatError("没有找到任何账单")

    used_categories = Counter(record["category"] for record in records)
    extra_categories = sorted(set(used_categories) - set(categories))
    if extra_categories:
        print(
            "提示：以下分类未在 categories.md 中登记，已按名称追加：" + "、".join(extra_categories),
            file=sys.stderr,
        )
    ordered_categories = [*categories, *extra_categories]
    dates = [record["date"] for record in records]
    origins = Counter(record["origin"] for record in records)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": BILLS_REL.as_posix(),
        "count": len(records),
        "date_min": min(dates),
        "date_max": max(dates),
        "categories": ordered_categories,
        "origins": dict(sorted(origins.items())),
        "bills": records,
    }


def write_json_atomic(out_path: Path, payload: dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def main() -> int:
    _force_utf8_console()
    base = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="收集 Privacy/Bills 的明细账单为 JSON")
    ap.add_argument("--env", default=str(base.parent / ".env"), help=".env 路径（提供 OBSIDIAN_VAULT_PATH）")
    ap.add_argument("--out", default=str(base / "data" / "bills.json"), help="输出 JSON 路径")
    args = ap.parse_args()

    env = read_env(Path(args.env))
    vault_raw = env.get("OBSIDIAN_VAULT_PATH", "")
    if not vault_raw:
        print("错误：.env 里没有 OBSIDIAN_VAULT_PATH", file=sys.stderr)
        return 2

    bills_root = Path(vault_raw).expanduser() / BILLS_REL
    if not bills_root.is_dir():
        print(f"错误：笔记库下找不到 {BILLS_REL.as_posix()}/", file=sys.stderr)
        return 2

    try:
        payload = collect_bills(bills_root)
    except (BillFormatError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    out_path = Path(args.out)
    try:
        write_json_atomic(out_path, payload)
    except OSError as exc:
        print(f"错误：写出 JSON 失败：{exc}", file=sys.stderr)
        return 1

    print(
        f"账单：{payload['count']} 条（{payload['date_min']} ~ {payload['date_max']}）"
        f"｜分类：{len(payload['categories'])} 个"
        f"｜来源：auto {payload['origins'].get('auto', 0)} / diary {payload['origins'].get('diary', 0)}"
    )
    print(f"输出：{out_path}（{out_path.stat().st_size} 字节）")
    print("注意：输出是敏感明细，已被 .gitignore 忽略，请勿提交。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
