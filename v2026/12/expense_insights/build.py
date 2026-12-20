#!/usr/bin/env python3
"""一键更新账单洞察：收集明细 → 读取明细 JSON 分析 → 写统计 JSON 与静态 HTML。

运行（仓库根目录）：
    .venv\\Scripts\\python.exe v2026/12/expense_insights/build.py

默认流程：
    1. 读取笔记库 Privacy/Bills/，生成 data/bills.json（敏感明细，已 gitignore）；
    2. 只从 data/bills.json 分析，生成公开汇总 data/stats.json；
    3. 只从汇总结果生成 index.html（内联 SVG，无外部依赖）。

可选参数：
    --skip-collect       跳过第 1 步，只用现有 data/bills.json 重算
    --as-of YYYY-MM-DD   指定“今天”/统计截止日（默认本机当天）
"""
from __future__ import annotations

import argparse
import calendar
import html
import json
import math
import os
import sys
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from collect_bills import BillFormatError, collect_bills, read_env, write_json_atomic

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_BILLS = BASE_DIR / "data" / "bills.json"
DEFAULT_STATS = BASE_DIR / "data" / "stats.json"
DEFAULT_HTML = BASE_DIR / "index.html"
INCOME_CATEGORIES = ["工资", "其他收入"]
SCHEMA_VERSION = 1
CATEGORY_DISPLAY_MIN_YUAN = 300  # 三个月支出都低于此金额的分类不在分类对比中展示


# ---------------------------------------------------------------------------
# 数值与月份工具（内部用整数分，避免浮点累加误差）
# ---------------------------------------------------------------------------


def _to_cents(value: Any) -> int:
    amount = Decimal(str(value)) * 100
    if amount != amount.to_integral_value():
        raise ValueError(f"金额超过两位小数：{value!r}")
    return int(amount)


def _to_yuan(cents: int) -> float:
    return round(cents / 100, 2)


def _month(ym: str, delta: int) -> str:
    year, month = map(int, ym.split("-"))
    index = year * 12 + (month - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _days_in_month(ym: str) -> int:
    year, month = map(int, ym.split("-"))
    return calendar.monthrange(year, month)[1]


def _fmt_money(value: float) -> str:
    if value < 0:
        return "−¥" + f"{abs(value):,.2f}"
    return "¥" + f"{value:,.2f}"


def _fmt_signed(value: float) -> str:
    if value > 0:
        return "+¥" + f"{value:,.2f}"
    if value < 0:
        return "−¥" + f"{abs(value):,.2f}"
    return "¥0.00"


def _month_label(ym: str) -> str:
    """把 YYYY-MM 转成展示用的具体月份名，例如 2026-12 → 12 月。"""
    return f"{int(ym.split('-')[1])} 月"


def _bar_lengths_pct(full_cents: int, cutoff_cents: int, month_total_cents: int) -> tuple[float, float]:
    """返回 (浅色底条比例, 深色实线比例)，单位均为占整条轨道的百分数。

    - 浅色底条（历史字段 long_dash_pct）：整月分类金额 ÷ 整月总支出；
    - 深色实线（short_solid_pct）：底条 × (截至日累计 ÷ 整月分类金额)，即 截至日累计 ÷ 整月总支出；
    - 分子 ≤ 0 视为 0；对应分母 ≤ 0 时该线长度为 0。
    """
    if month_total_cents <= 0 or full_cents <= 0:
        return 0.0, 0.0
    long_pct = full_cents / month_total_cents * 100
    if cutoff_cents <= 0:
        return round(long_pct, 2), 0.0
    short_pct = long_pct * (cutoff_cents / full_cents)
    return round(long_pct, 2), round(short_pct, 2)


# ---------------------------------------------------------------------------
# 分析：只读 bills.json 的结构化明细
# ---------------------------------------------------------------------------


def analyze_bills(payload: dict[str, Any], as_of: date) -> dict[str, Any]:
    """按 as_of 截断未来记录，生成月度账单与近三个月同期累计支出。"""
    raw_bills = payload.get("bills")
    if not isinstance(raw_bills, list):
        raise ValueError("bills.json 缺少 bills 数组")

    as_of_text = as_of.isoformat()
    current_ym = as_of.strftime("%Y-%m")
    income_set = set(INCOME_CATEGORIES)
    pace_months = {
        _month(current_ym, -2): "two_months_ago",
        _month(current_ym, -1): "last_month",
        current_ym: "current",
    }

    monthly: dict[str, dict[str, int]] = defaultdict(
        lambda: {"income": 0, "expense": 0, "count": 0}
    )
    daily: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    current_by_category: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    category_by_month: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    category_cutoff_by_month: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    category_daily_full: dict[str, dict[str, dict[int, int]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(int))
    )
    current_full_category: dict[str, int] = defaultdict(int)
    current_full_daily: dict[int, int] = defaultdict(int)
    current_full_income = 0
    current_full_count = 0
    excluded_future = 0
    included = 0

    for bill in raw_bills:
        if not isinstance(bill, dict) or not {"date", "category", "amount", "note"} <= set(bill):
            raise ValueError("bills.json 中存在字段不完整的记录")
        date_text = str(bill["date"])
        category = str(bill["category"])
        try:
            date.fromisoformat(date_text)
        except ValueError as exc:
            raise ValueError(f"bills.json 中存在非法日期：{date_text!r}") from exc
        cents = _to_cents(bill["amount"])
        ym = date_text[:7]
        day_num = int(date_text[8:10])
        if ym in pace_months and category not in income_set:
            # 分类明细图使用整月口径：本月包含已记录的未来账单，前两个月本身就是完整月。
            category_daily_full[ym][category][day_num] -= cents
        if ym == current_ym:
            # 月账单的当月按整月口径：包含统计日之后、仍在本月的已记录账单。
            current_full_count += 1
            if category in income_set:
                current_full_income += cents
            else:
                current_full_category[category] -= cents
                current_full_daily[day_num] -= cents
        if date_text > as_of_text:
            excluded_future += 1
            continue
        included += 1
        bucket = monthly[ym]
        bucket["count"] += 1
        if category in income_set:
            bucket["income"] += cents
        else:
            bucket["expense"] -= cents  # 支出以正数表示；正数冲销会减少支出
            if ym in pace_months:
                daily[ym][day_num] -= cents
                category_by_month[ym][category] -= cents
                if day_num <= min(as_of.day, _days_in_month(ym)):
                    category_cutoff_by_month[ym][category] -= cents
            if ym == current_ym:
                current_by_category[category][0] -= cents
                current_by_category[category][1] += 1

    if included == 0 or not monthly:
        raise ValueError("没有可用于统计的账单")

    # 补齐从最早月份到当月的连续月份（无账单的月份记 0）
    first_ym = min(monthly)
    month_rows: list[dict[str, Any]] = []
    cur = first_ym
    while cur <= current_ym:
        bucket = monthly.get(cur, {"income": 0, "expense": 0, "count": 0})
        month_rows.append(
            {
                "month": cur,
                "income": _to_yuan(bucket["income"]),
                "expense": _to_yuan(bucket["expense"]),
                "balance": _to_yuan(bucket["income"] - bucket["expense"]),
                "count": bucket["count"],
                "is_partial": cur == current_ym and as_of.day < _days_in_month(cur),
            }
        )
        cur = _month(cur, 1)

    current_row = next(row for row in month_rows if row["month"] == current_ym)
    # 月账单列表的当前月改用整月口径（含已记录的未来账单）；顶部速览仍用 current_row（截至统计日）。
    full_current_income = current_full_income
    full_current_expense = sum(current_full_category.values())
    month_rows[-1] = {
        "month": current_ym,
        "income": _to_yuan(full_current_income),
        "expense": _to_yuan(full_current_expense),
        "balance": _to_yuan(full_current_income - full_current_expense),
        "count": current_full_count,
        "is_partial": False,
        "includes_future": True,
    }

    # 支出 3 个月滑动平均：用当前月及之前最多 2 个月的实际支出；序列开头不足 3 个月时就只用可得的月份。
    for index, row in enumerate(month_rows):
        window = month_rows[max(0, index - 2): index + 1]
        row["expense_ma3"] = round(sum(item["expense"] for item in window) / len(window), 2)
        row["expense_diff_ma3"] = round(row["expense"] - row["expense_ma3"], 2)

    # 近三个月：三条累计线都画到各自月末（当前月含已记录未来账单，绘制时段用虚线）；
    # 同期快慢对比仍取三条线在第 as_of.day 天的值。
    series: list[dict[str, Any]] = []
    same_period_cents: dict[str, int] = {}
    prev1_ym = _month(current_ym, -1)
    prev2_ym = _month(current_ym, -2)
    prev1_label = _month_label(prev1_ym)
    prev2_label = _month_label(prev2_ym)
    current_label = _month_label(current_ym)
    roles = (
        ("two_months_ago", prev2_label, prev2_ym),
        ("last_month", prev1_label, prev1_ym),
        ("current", current_label, current_ym),
    )
    for role, label, ym in roles:
        month_days = _days_in_month(ym)
        cutoff = min(as_of.day, month_days)
        day_source = current_full_daily if role == "current" else daily[ym]
        running = 0
        cumulative: list[float] = []
        same_period_value = 0
        for day in range(1, month_days + 1):
            running += day_source.get(day, 0)
            cumulative.append(_to_yuan(running))
            if day == cutoff:
                same_period_value = running
        same_period_cents[role] = same_period_value
        series.append(
            {
                "role": role,
                "label": label,
                "month": ym,
                "days": month_days,
                "month_days": month_days,
                "cumulative": cumulative,
                "total": _to_yuan(running),
                "same_period_total": _to_yuan(same_period_value),
            }
        )

    cur_total = same_period_cents["current"]
    prev1_total = same_period_cents["last_month"]
    prev2_total = same_period_cents["two_months_ago"]
    diff1 = cur_total - prev1_total
    diff2 = cur_total - prev2_total

    if diff1 < 0 and diff2 < 0:
        status, summary = "slower", f"比 {prev1_label}、{prev2_label}同期都慢"
    elif diff1 > 0 and diff2 > 0:
        status, summary = "faster", f"比 {prev1_label}、{prev2_label}同期都快"
    elif diff1 == 0 and diff2 == 0:
        status, summary = "similar", f"与 {prev1_label}、{prev2_label}同期持平"
    else:
        status = "mixed"

        def speed(diff: int) -> str:
            return "慢" if diff < 0 else "快" if diff > 0 else "持平"

        summary = f"较 {prev1_label}同期{speed(diff1)}，较 {prev2_label}同期{speed(diff2)}"

    def comparison(role: str, label: str, ym: str, base: int, diff: int) -> dict[str, Any]:
        pct = round(diff / base * 100, 2) if base != 0 else None
        return {
            "role": role,
            "label": label,
            "month": ym,
            "expense": _to_yuan(base),
            "diff": _to_yuan(diff),
            "pct": pct,
        }

    comparisons = [
        comparison("last_month", f"{prev1_label}同期", prev1_ym, prev1_total, diff1),
        comparison("two_months_ago", f"{prev2_label}同期", prev2_ym, prev2_total, diff2),
    ]

    expense_by_category = [
        {"category": category, "expense": _to_yuan(value[0]), "count": value[1]}
        for category, value in sorted(
            current_by_category.items(), key=lambda item: (-item[1][0], item[0])
        )
    ]

    # 分类三个月对比：月份小组按“当前月 → 上月 → 上上月”排列，展示时用具体月份名。
    # 大排序以当前月支出降序为主；为 0 时依次以上月、上上月、分类名兜底。
    category_roles = (
        ("current", current_label, current_ym),
        ("last_month", prev1_label, prev1_ym),
        ("two_months_ago", prev2_label, prev2_ym),
    )
    month_expense_cents = {role: monthly[ym]["expense"] for role, _, ym in category_roles}
    # 只有分类对比的当前月改用整月口径（含已记录的未来账单）；其他统计仍按 date <= as_of。
    category_by_month[current_ym] = current_full_category
    month_expense_cents["current"] = sum(current_full_category.values())
    focus_categories: set[str] = set()
    for _role, _label, ym in category_roles:
        focus_categories.update(category_by_month[ym])
    ordered_categories: list[tuple[str, tuple[int, int, int]]] = []
    for category in focus_categories:
        amounts = tuple(category_by_month[ym].get(category, 0) for _, _, ym in category_roles)
        ordered_categories.append((category, amounts))
    ordered_categories.sort(key=lambda item: (-item[1][0], -item[1][1], -item[1][2], item[0]))

    category_rows = []
    for category, amounts in ordered_categories:
        cutoff_amounts = tuple(
            category_cutoff_by_month[ym].get(category, 0) for _, _, ym in category_roles
        )
        expense_map: dict[str, float] = {}
        cutoff_map: dict[str, float] = {}
        share_map: dict[str, float] = {}
        long_dash_map: dict[str, float] = {}
        short_solid_map: dict[str, float] = {}
        for index, (role, _, _ym) in enumerate(category_roles):
            full_value = amounts[index]
            cutoff_value = cutoff_amounts[index]
            month_total = month_expense_cents[role]
            expense_map[role] = _to_yuan(full_value)
            cutoff_map[role] = _to_yuan(cutoff_value)
            share_map[role] = round(full_value / month_total * 100, 2) if month_total else 0.0
            long_pct, short_pct = _bar_lengths_pct(full_value, cutoff_value, month_total)
            long_dash_map[role] = long_pct
            short_solid_map[role] = short_pct
        cumulative_map: dict[str, list[float]] = {}
        for role, _label, ym in category_roles:
            day_values = category_daily_full[ym].get(category, {})
            running = 0
            cumulative_values: list[float] = []
            for day in range(1, _days_in_month(ym) + 1):
                running += day_values.get(day, 0)
                cumulative_values.append(_to_yuan(running))
            cumulative_map[role] = cumulative_values
        category_rows.append(
            {
                "category": category,
                "expense": expense_map,
                "expense_to_cutoff": cutoff_map,
                "share_pct": share_map,
                "long_dash_pct": long_dash_map,
                "short_solid_pct": short_solid_map,
                "cumulative": cumulative_map,
            }
        )
    category_comparison = {
        "months": [
            {
                "role": role,
                "label": label,
                "month": ym,
                "total": _to_yuan(month_expense_cents[role]),
                "cutoff_day": min(as_of.day, _days_in_month(ym)),
            }
            for role, label, ym in category_roles
        ],
        "categories": category_rows,
    }

    total_income = sum(row["income"] for row in month_rows)
    total_expense = sum(row["expense"] for row in month_rows)
    total_count = sum(row["count"] for row in month_rows)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "as_of": as_of_text,
        "income_categories": list(INCOME_CATEGORIES),
        "included_count": included,
        "excluded_future_count": excluded_future,
        "totals": {
            "income": round(total_income, 2),
            "expense": round(total_expense, 2),
            "balance": round(total_income - total_expense, 2),
            "count": total_count,
        },
        "months": month_rows,
        "current_month": {
            **current_row,
            "as_of_day": as_of.day,
            "days_in_month": _days_in_month(current_ym),
            "expense_by_category": expense_by_category,
        },
        "category_comparison": category_comparison,
        "pace": {
            "cutoff_day": as_of.day,
            "status": status,
            "summary": summary,
            "series": series,
            "comparisons": comparisons,
        },
    }


# ---------------------------------------------------------------------------
# 展示：生成移动端优先的静态 HTML（内联 CSS + 内联 SVG + 少量原生 JS 固定图表字号，无外部依赖）
# ---------------------------------------------------------------------------


PAGE_CSS = r"""
:root {
  color-scheme: light;
  --bg: #f3f5f8;
  --card: #ffffff;
  --ink: #172033;
  --muted: #647084;
  --faint: #94a3b8;
  --line: #e2e7ee;
  --soft: #f7f9fc;
  --current: #c2410c;
  --last: #2563eb;
  --prev2: #0f766e;
  --current-soft: #dcbca8;
  --last-soft: #b4c4da;
  --prev2-soft: #adcdc6;
  --neg: #b42318;
  --pos: #047857;
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
html, body { margin: 0; padding: 0; }
body {
  font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans SC", system-ui, -apple-system, "Segoe UI", sans-serif;
  background: var(--bg);
  color: var(--ink);
  font-size: 14px;
  line-height: 1.55;
  min-height: 100vh;
  min-height: 100dvh;
  display: flex;
  flex-direction: column;
}
.inner { width: 100%; max-width: 840px; margin: 0 auto; }
.site-header { background: #fff; border-bottom: 1px solid var(--line); padding: 17px 16px 13px; }
.header-row { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; }
.kicker { margin: 0 0 3px; font-size: 10px; font-weight: 700; letter-spacing: .14em; color: var(--current); }
h1 { margin: 0; font-size: 23px; line-height: 1.25; font-weight: 700; letter-spacing: .01em; }
.header-sub { margin: 5px 0 0; font-size: 12px; color: var(--muted); }
.updated { margin: 0; text-align: right; font-size: 11px; line-height: 1.55; color: var(--muted); white-space: nowrap; }
.updated time { display: block; color: #475569; font-weight: 600; }
main { flex: 1; width: 100%; max-width: 840px; margin: 0 auto; padding: 12px; display: flex; flex-direction: column; gap: 12px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 16px; min-width: 0; box-shadow: 0 1px 2px rgba(15, 23, 42, .025); }
.card-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
.eyebrow { margin: 0 0 2px; font-size: 10px; font-weight: 700; letter-spacing: .12em; color: var(--current); }
h2 { margin: 0; font-size: 17px; line-height: 1.35; font-weight: 700; }
.range { margin: 0 0 1px; font-size: 11px; line-height: 1.5; color: var(--muted); text-align: right; }
/* 累计支出折线图 */
.chart-svg { display: block; width: 100%; max-width: none; height: auto; margin: 0; overflow: visible; }
.chart-svg text { font-family: inherit; }
.chart-svg .grid { stroke: #edf0f4; stroke-width: 1; vector-effect: non-scaling-stroke; }
.chart-svg .grid-zero { stroke: #cbd5e1; }
.chart-svg .axis-label { fill: #6b7280; font-size: var(--chart-label-size, 10px); font-variant-numeric: tabular-nums; }
.chart-svg .tick { stroke: #cbd5e1; stroke-width: 1; vector-effect: non-scaling-stroke; }
.chart-svg .cutoff { stroke: #94a3b8; stroke-width: 1; stroke-dasharray: 3 3; vector-effect: non-scaling-stroke; }
.chart-svg .cutoff-label { fill: #64748b; font-size: var(--chart-label-size, 10px); font-weight: 600; }
.chart-svg .series { fill: none; stroke-linejoin: round; stroke-linecap: round; vector-effect: non-scaling-stroke; }
.chart-svg .dot { stroke: #fff; stroke-width: 1.3; vector-effect: non-scaling-stroke; }
.chart-svg .dot.future { stroke: #c2410c; stroke-width: 1.6; }
.legend { list-style: none; margin: 8px 0 0; padding: 0; display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 4px 10px; }
.legend li { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; min-width: 0; }
.legend-key { display: inline-flex; align-items: center; gap: 7px; color: var(--muted); white-space: nowrap; }
.legend-month { color: var(--faint); font-variant-numeric: tabular-nums; }
.legend strong { margin-left: auto; font-size: 13px; font-weight: 700; font-variant-numeric: tabular-nums; white-space: nowrap; }
.swatch { display: inline-block; width: 22px; height: 0; flex: none; border-top: 3px solid transparent; border-radius: 2px; }
.swatch.current { border-top-color: var(--current); }
.swatch.last { border-top: 3px dashed var(--last); }
.swatch.prev2 { border-top: 3px dotted var(--prev2); }
.swatch.balance { border-top-color: #0f766e; }
.swatch.moving-average { border-top: 3px dashed #64748b; }
.swatch.difference { width: 16px; height: 10px; border-top: 0; background: linear-gradient(90deg, #f59e0b 0 48%, transparent 48% 52%, #60a5fa 52% 100%); }
.footnote { margin: 10px 0 0; font-size: 11px; line-height: 1.65; color: var(--muted); }
.data-details { margin-top: 10px; border-top: 1px solid var(--line); padding-top: 8px; }
.data-details summary { cursor: pointer; font-size: 12px; font-weight: 600; color: var(--muted); }
.data-details summary:hover { color: var(--ink); }
.table-scroll { overflow-x: auto; margin-top: 6px; -webkit-overflow-scrolling: touch; }
.daily-table { width: 100%; border-collapse: collapse; font-size: 12px; font-variant-numeric: tabular-nums; }
.daily-table th, .daily-table td { padding: 4px 5px; text-align: right; border-bottom: 1px solid #eef1f5; white-space: nowrap; }
.daily-table thead th { color: var(--muted); font-weight: 600; }
.daily-table tbody th { font-weight: 500; color: var(--muted); }
.daily-table th:first-child, .daily-table td:first-child { text-align: left; }

/* 近三个月支出分类：浅色底条=整月占比，深色实线=截至统计日进度；同月同色系。.cat-dash 为历史类名，现为实心浅色。 */
.cat-legend { list-style: none; display: flex; flex-wrap: wrap; align-items: center; gap: 6px 14px; margin: 0 0 13px; padding: 0; font-size: 11px; color: var(--muted); }
.cat-legend-item { display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }
.cat-legend-mark { display: inline-block; width: 18px; height: 5px; flex: none; border-radius: 3px; }
.cat-legend-mark.current { background: var(--current); }
.cat-legend-mark.last { background: var(--last); }
.cat-legend-mark.prev2 { background: var(--prev2); }
.category-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 12px; }
.cat-group { min-width: 0; }
.cat-group + .cat-group { border-top: 1px solid #eef1f5; padding-top: 12px; }
.cat-disclosure > summary { display: block; list-style: none; cursor: pointer; -webkit-tap-highlight-color: transparent; }
.cat-disclosure > summary::-webkit-details-marker { display: none; }
.cat-disclosure > summary::marker { content: ""; }
.cat-disclosure > summary:hover .cat-name { color: var(--current); }
.cat-disclosure > summary:focus-visible { outline: 2px solid var(--last); outline-offset: 2px; border-radius: 5px; }
.cat-toggle { display: flex; width: 100%; align-items: center; justify-content: space-between; gap: 8px; margin: 0 0 3px; padding: 5px 0; color: var(--ink); text-align: left; }
.cat-name { display: block; margin: 0; font-size: 13px; font-weight: 700; line-height: 1.4; }
.cat-chevron { flex: none; width: 18px; text-align: center; font-size: 14px; line-height: 1; color: var(--muted); }
.cat-chevron::before { content: "▾"; display: inline-block; transition: transform .2s ease, color .2s ease; }
.cat-disclosure[open] .cat-chevron::before { transform: rotate(180deg); color: var(--current); }
.cat-rows { display: flex; flex-direction: column; gap: 5px; }
.cat-row { display: grid; grid-template-columns: 3.1em minmax(0, 1fr) auto; align-items: center; column-gap: 6px; min-width: 0; }
.cat-month { font-size: 11px; line-height: 1.3; font-weight: 600; white-space: nowrap; }
.cat-row.current .cat-month { color: var(--current); }
.cat-row.last .cat-month { color: var(--last); }
.cat-row.prev2 .cat-month { color: var(--prev2); }
.cat-track { position: relative; display: block; height: 8px; border-radius: 999px; background: #edf1f5; overflow: hidden; }
.cat-dash, .cat-solid { position: absolute; left: 0; top: 50%; display: block; height: 6px; border-radius: 999px; transform: translateY(-50%); }
.cat-dash.current { background-color: var(--current-soft); }
.cat-dash.last { background-color: var(--last-soft); }
.cat-dash.prev2 { background-color: var(--prev2-soft); }
.cat-solid.current { color: var(--current); }
.cat-solid.last { color: var(--last); }
.cat-solid.prev2 { color: var(--prev2); }
.cat-solid { border-radius: 999px; background: currentColor; }
.cat-amount { font-size: 12px; font-weight: 600; text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
.cat-detail { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--line); }
.cat-disclosure[open] .cat-detail { animation: cat-detail-down .24s ease-out; }
.cat-detail-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
.cat-detail-title { margin: 0; font-size: 17px; line-height: 1.35; font-weight: 700; }
@keyframes cat-detail-down {
  from { opacity: 0; transform: translateY(-8px); }
  to { opacity: 1; transform: translateY(0); }
}

/* 最近 15 个月支出曲线 */
.balance-summary { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 0 0 8px; }
.balance-summary > div { border: 1px solid var(--line); border-radius: 10px; background: var(--soft); padding: 9px 11px; min-width: 0; }
.balance-label { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 5px; font-size: 11px; color: var(--muted); }
.balance-summary strong { display: block; margin-top: 2px; font-size: 19px; line-height: 1.35; font-weight: 700; letter-spacing: -.01em; white-space: nowrap; font-variant-numeric: tabular-nums; }
.chip { display: inline-block; padding: 1px 6px; border-radius: 999px; background: #ffedd5; color: #9a3412; font-size: 10px; font-weight: 600; line-height: 1.5; white-space: nowrap; }
.chart-svg .balance-dot { fill: #fff; stroke: #0f766e; stroke-width: 1.4; vector-effect: non-scaling-stroke; }
.chart-svg .balance-dot.last { fill: #0f766e; stroke: #fff; stroke-width: 1.4; }
.chart-svg .expense-diff-bar { fill: #f59e0b; fill-opacity: .62; }
.chart-svg .expense-diff-bar.negative { fill: #60a5fa; fill-opacity: .72; }
.expense-chart { position: relative; }
.expense-chart .balance-svg { cursor: crosshair; touch-action: pan-y; user-select: none; -webkit-user-select: none; }
.expense-chart .balance-svg:focus { outline: none; }
.expense-chart.is-keyboard-focus .balance-svg:focus { outline: 2px solid var(--last); outline-offset: 3px; border-radius: 8px; }
.expense-hit-area { pointer-events: all; }
.expense-focus-layer { display: none; pointer-events: none; }
.expense-chart.is-active .expense-focus-layer { display: inline; }
.expense-crosshair { stroke: #94a3b8; stroke-width: 1; stroke-dasharray: 3 3; vector-effect: non-scaling-stroke; }
.expense-focus-dot { fill: none; stroke: #0f766e; stroke-width: 1.8; vector-effect: non-scaling-stroke; }
.expense-focus-average { fill: #fff; stroke: #64748b; stroke-width: 1.8; vector-effect: non-scaling-stroke; }
.expense-tooltip { position: absolute; top: 0; left: 0; z-index: 5; min-width: 178px; max-width: calc(100% - 8px); padding: 8px 10px 9px; border: 1px solid #cbd5e1; border-radius: 8px; background: rgba(255, 255, 255, .97); box-shadow: 0 6px 18px rgba(15, 23, 42, .16); color: var(--ink); font-size: 12px; line-height: 1.55; pointer-events: none; }
.expense-tooltip[hidden] { display: none; }
.expense-tooltip-month { margin: 0 0 4px; font-size: 13px; font-weight: 700; line-height: 1.3; font-variant-numeric: tabular-nums; }
.expense-tooltip-row { display: flex; align-items: center; gap: 6px; margin: 1px 0 0; color: var(--muted); white-space: nowrap; }
.expense-tooltip-row strong { margin-left: auto; padding-left: 14px; color: var(--ink); font-size: 12px; font-weight: 700; font-variant-numeric: tabular-nums; }
.expense-tooltip-mark { width: 16px; height: 0; flex: none; border-top: 3px solid transparent; border-radius: 2px; }
.expense-tooltip-mark.balance { border-top-color: #0f766e; }
.expense-tooltip-mark.average { border-top: 3px dashed #64748b; }
.expense-tooltip-mark.difference { height: 8px; border-top: 0; background: linear-gradient(90deg, #f59e0b 0 48%, transparent 48% 52%, #60a5fa 52% 100%); }
.expense-tooltip-mark.current { border-top-color: var(--current); }
.expense-tooltip-mark.last { border-top: 3px dashed var(--last); }
.expense-tooltip-mark.prev2 { border-top: 3px dotted var(--prev2); }
.cumulative-chart { position: relative; }
.cumulative-chart .chart-svg { cursor: crosshair; touch-action: pan-y; user-select: none; -webkit-user-select: none; }
.cumulative-chart .chart-svg:focus { outline: none; }
.cumulative-chart.is-keyboard-focus .chart-svg:focus { outline: 2px solid var(--last); outline-offset: 3px; border-radius: 8px; }
.cumulative-hit-area { pointer-events: all; }
.cumulative-focus-layer { display: none; pointer-events: none; }
.cumulative-chart.is-active .cumulative-focus-layer { display: inline; }
.cumulative-crosshair { stroke: #94a3b8; stroke-width: 1; stroke-dasharray: 3 3; vector-effect: non-scaling-stroke; }
.cumulative-focus-point { fill: #fff; stroke-width: 2; vector-effect: non-scaling-stroke; }
.cumulative-focus-point.current { stroke: var(--current); }
.cumulative-focus-point.last { stroke: var(--last); }
.cumulative-focus-point.prev2 { stroke: var(--prev2); }

/* 精简显示：隐藏各 section 的红色小标题、尾部脚注、可展开数据模块及整个页脚（伴随的水平分割线一并隐藏）；分类展开图的 h3 标题也隐藏。 */
.eyebrow, .footnote, .data-details, .balance-summary, .site-footer, .cat-detail-title, .legend-month, .legend strong { display: none; }

.site-footer { width: 100%; max-width: 840px; margin: 0 auto; padding: 2px 16px 28px; color: var(--muted); font-size: 11px; line-height: 1.75; }
.site-footer .foot-inner { padding-top: 9px; border-top: 1px solid var(--line); }
.site-footer p { margin: 4px 0; }
.site-footer strong { color: var(--ink); font-weight: 600; }

@media (min-width: 560px) {
  .site-header { padding: 21px 24px 15px; }
  h1 { font-size: 27px; }
  main { padding: 18px 24px 28px; gap: 16px; }
  .card { padding: 20px 22px; border-radius: 16px; }
  h2 { font-size: 19px; }
  .cat-detail-title { font-size: 19px; }
  .site-footer { padding: 4px 24px 34px; }
}
@media (max-width: 359px) {
  .balance-summary strong { font-size: 17px; }
}
@media (prefers-reduced-motion: reduce) {
  .cat-disclosure[open] .cat-detail { animation: none; }
  .cat-chevron::before { transition: none; }
}
"""

CHART_FONT_JS = r"""
(function () {
  var charts = Array.prototype.slice.call(document.querySelectorAll("svg.chart-svg"));

  function fitChartText(svg) {
    var viewBox = svg.viewBox && svg.viewBox.baseVal;
    var width = svg.getBoundingClientRect().width;
    if (!viewBox || !viewBox.width || !width) return;
    svg.style.setProperty("--chart-label-size", (14 * viewBox.width / width).toFixed(3) + "px");
    var focusLayers = svg.querySelectorAll(".expense-focus-layer, .cumulative-focus-layer");
    Array.prototype.forEach.call(focusLayers, function (layer) { layer.style.display = "none"; });
    var box;
    try {
      box = svg.getBBox();
    } catch (error) {
      Array.prototype.forEach.call(focusLayers, function (layer) { layer.style.display = ""; });
      return;
    }
    Array.prototype.forEach.call(focusLayers, function (layer) { layer.style.display = ""; });
    if (!box.width) return;
    // 以实际墨迹包围盒（含 Y 轴标签和圆点）为中心平移 viewBox，左右留白相等。
    var shift = box.x + box.width / 2 - viewBox.width / 2;
    svg.setAttribute("viewBox", shift.toFixed(3) + " 0 " + viewBox.width + " " + viewBox.height);
  }

  charts.forEach(function (svg) {
    fitChartText(svg);
    if (typeof ResizeObserver === "function") {
      new ResizeObserver(function () { fitChartText(svg); }).observe(svg);
    }
  });

  window.addEventListener("resize", function () {
    charts.forEach(fitChartText);
  });
})();
"""

EXPENSE_INTERACTION_JS = r"""
(function () {
  var charts = document.querySelectorAll(".expense-chart");
  Array.prototype.forEach.call(charts, function (wrapper) {
    var svg = wrapper.querySelector("svg.balance-svg");
    var tooltip = wrapper.querySelector(".expense-tooltip");
    if (!svg || !tooltip) return;
    var dots = Array.prototype.slice.call(svg.querySelectorAll(".balance-dot"));
    if (!dots.length) return;
    var monthEl = tooltip.querySelector(".expense-tooltip-month");
    var expenseEl = tooltip.querySelector(".expense-tooltip-expense");
    var averageEl = tooltip.querySelector(".expense-tooltip-average");
    var diffEl = tooltip.querySelector(".expense-tooltip-diff");
    var vLine = svg.querySelector(".expense-crosshair-v");
    var hLine = svg.querySelector(".expense-crosshair-h");
    var focusDot = svg.querySelector(".expense-focus-dot");
    var focusAverage = svg.querySelector(".expense-focus-average");
    var state = { index: -1, pinned: false, pointerId: null, pointerType: "mouse", clientX: 0, clientY: 0 };
    var keyboardMode = true;

    function setKeyboardFocus(on) {
      if (on) wrapper.classList.add("is-keyboard-focus");
      else wrapper.classList.remove("is-keyboard-focus");
    }

    document.addEventListener("keydown", function () { keyboardMode = true; }, true);
    document.addEventListener("pointerdown", function () {
      keyboardMode = false;
      setKeyboardFocus(false);
    }, true);
    svg.addEventListener("focus", function () { setKeyboardFocus(keyboardMode); });
    svg.addEventListener("blur", function () { setKeyboardFocus(false); });

    function nearestIndex(clientX) {
      var best = 0;
      var bestDist = Infinity;
      for (var i = 0; i < dots.length; i++) {
        var rect = dots[i].getBoundingClientRect();
        var center = rect.left + rect.width / 2;
        var distance = Math.abs(clientX - center);
        if (distance < bestDist) {
          best = i;
          bestDist = distance;
        }
      }
      return best;
    }

    function positionTooltip() {
      if (tooltip.hidden) return;
      var wrapperRect = wrapper.getBoundingClientRect();
      var tipRect = tooltip.getBoundingClientRect();
      var tipWidth = tipRect.width;
      var tipHeight = tipRect.height;
      var left;
      var top;
      if (state.pointerType === "touch" || state.pointerType === "keyboard") {
        var dotRect = dots[state.index].getBoundingClientRect();
        var pointX = dotRect.left + dotRect.width / 2 - wrapperRect.left;
        left = pointX - tipWidth / 2;
        top = 4;
      } else {
        var pointerX = state.clientX - wrapperRect.left;
        var pointerY = state.clientY - wrapperRect.top;
        left = pointerX + 14;
        top = pointerY + 14;
        if (left + tipWidth > wrapperRect.width - 4) left = pointerX - tipWidth - 14;
        if (top + tipHeight > wrapperRect.height - 4) top = pointerY - tipHeight - 14;
      }
      left = Math.max(4, Math.min(left, wrapperRect.width - tipWidth - 4));
      top = Math.max(4, Math.min(top, wrapperRect.height - tipHeight - 4));
      tooltip.style.left = Math.round(left) + "px";
      tooltip.style.top = Math.round(top) + "px";
    }

    function showIndex(index, clientX, clientY, pointerType) {
      state.index = index;
      state.pointerType = pointerType;
      state.clientX = clientX;
      state.clientY = clientY;
      var dot = dots[index];
      var cx = dot.getAttribute("cx");
      var cy = dot.getAttribute("cy");
      var averageY = dot.getAttribute("data-average-y");
      monthEl.textContent = dot.getAttribute("data-month");
      expenseEl.textContent = dot.getAttribute("data-expense-label");
      averageEl.textContent = dot.getAttribute("data-average-label");
      diffEl.textContent = dot.getAttribute("data-diff-label");
      vLine.setAttribute("x1", cx);
      vLine.setAttribute("x2", cx);
      hLine.setAttribute("y1", cy);
      hLine.setAttribute("y2", cy);
      focusDot.setAttribute("cx", cx);
      focusDot.setAttribute("cy", cy);
      focusAverage.setAttribute("cx", cx);
      focusAverage.setAttribute("cy", averageY);
      wrapper.classList.add("is-active");
      tooltip.hidden = false;
      positionTooltip();
    }

    function clearSelection() {
      state.index = -1;
      state.pinned = false;
      state.pointerId = null;
      wrapper.classList.remove("is-active");
      tooltip.hidden = true;
    }

    svg.addEventListener("pointermove", function (event) {
      if (event.pointerType === "touch" && state.pointerId !== event.pointerId) return;
      if (state.pointerId !== null && state.pointerId !== event.pointerId) return;
      showIndex(nearestIndex(event.clientX), event.clientX, event.clientY, event.pointerType);
    });

    svg.addEventListener("pointerdown", function (event) {
      if (event.pointerType === "mouse" && event.button !== 0) return;
      state.pointerId = event.pointerId;
      state.pinned = true;
      showIndex(nearestIndex(event.clientX), event.clientX, event.clientY, event.pointerType);
      try {
        svg.setPointerCapture(event.pointerId);
      } catch (error) {}
    });

    function endPointer(event) {
      if (state.pointerId === event.pointerId) state.pointerId = null;
    }
    svg.addEventListener("pointerup", endPointer);
    svg.addEventListener("pointercancel", endPointer);
    svg.addEventListener("pointerleave", function () {
      if (state.pointerId !== null) return;
      if (state.pinned) return;
      clearSelection();
    });

    document.addEventListener("pointerdown", function (event) {
      if (state.index < 0) return;
      if (wrapper.contains(event.target)) return;
      clearSelection();
    });

    svg.addEventListener("keydown", function (event) {
      var key = event.key;
      if (key === "Escape") {
        if (state.index >= 0) {
          event.preventDefault();
          clearSelection();
        }
        return;
      }
      if (key !== "ArrowLeft" && key !== "ArrowRight" && key !== "Home" && key !== "End") return;
      event.preventDefault();
      var index = state.index;
      if (index < 0) {
        index = (key === "ArrowLeft" || key === "End") ? dots.length - 1 : 0;
      } else if (key === "ArrowLeft") {
        index = Math.max(0, index - 1);
      } else if (key === "ArrowRight") {
        index = Math.min(dots.length - 1, index + 1);
      } else if (key === "Home") {
        index = 0;
      } else {
        index = dots.length - 1;
      }
      state.pinned = true;
      keyboardMode = true;
      setKeyboardFocus(true);
      showIndex(index, 0, 0, "keyboard");
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && state.index >= 0) clearSelection();
    });

    window.addEventListener("resize", function () {
      if (state.index >= 0) positionTooltip();
    });
  });
})();
"""

CUMULATIVE_INTERACTION_JS = r"""
(function () {
  var charts = document.querySelectorAll(".cumulative-chart");
  Array.prototype.forEach.call(charts, function (wrapper) {
    var svg = wrapper.querySelector("svg.chart-svg");
    var tooltip = wrapper.querySelector(".cumulative-tooltip");
    var hit = svg && svg.querySelector(".cumulative-hit-area");
    if (!svg || !tooltip || !hit) return;
    var monthDays = parseInt(wrapper.getAttribute("data-month-days"), 10);
    var cutoff = parseInt(wrapper.getAttribute("data-cutoff"), 10);
    if (!monthDays) return;
    var dayEl = tooltip.querySelector(".cumulative-tooltip-day");
    var vLine = svg.querySelector(".cumulative-crosshair");
    var focusLayer = svg.querySelector(".cumulative-focus-layer");
    var focusPoints = Array.prototype.slice.call(svg.querySelectorAll(".cumulative-focus-point"));
    var roles = ["current", "last_month", "two_months_ago"];
    var data = {};
    var valueEls = {};
    roles.forEach(function (role) {
      var path = svg.querySelector('path.series[data-role="' + role + '"]');
      var valueEl = tooltip.querySelector('[data-cumulative-value="' + role + '"]');
      valueEls[role] = valueEl;
      if (!path) return;
      var rawValues = path.getAttribute("data-values") || "";
      var rawPoints = path.getAttribute("data-points") || "";
      var values = rawValues ? rawValues.split(";") : [];
      var points = rawPoints ? rawPoints.split(";").map(function (pair) {
        var parts = pair.split(",");
        return [parseFloat(parts[0]), parseFloat(parts[1])];
      }) : [];
      data[role] = { label: path.getAttribute("data-label") || "", values: values, points: points };
    });
    if (!data.current || !data.current.points.length) return;
    var currentLabel = data.current.label;
    var state = { day: -1, pinned: false, pointerId: null, pointerType: "mouse", clientX: 0, clientY: 0 };
    var keyboardMode = true;

    function setKeyboardFocus(on) {
      if (on) wrapper.classList.add("is-keyboard-focus");
      else wrapper.classList.remove("is-keyboard-focus");
    }

    document.addEventListener("keydown", function () { keyboardMode = true; }, true);
    document.addEventListener("pointerdown", function () {
      keyboardMode = false;
      setKeyboardFocus(false);
    }, true);
    svg.addEventListener("focus", function () { setKeyboardFocus(keyboardMode); });
    svg.addEventListener("blur", function () { setKeyboardFocus(false); });

    function dayFromClientX(clientX) {
      var rect = hit.getBoundingClientRect();
      if (!rect.width) return -1;
      var day = Math.round((clientX - rect.left) / rect.width * monthDays);
      return Math.max(1, Math.min(monthDays, day));
    }

    function positionTooltip() {
      if (tooltip.hidden) return;
      var wrapperRect = wrapper.getBoundingClientRect();
      var tipRect = tooltip.getBoundingClientRect();
      var tipWidth = tipRect.width;
      var tipHeight = tipRect.height;
      var left;
      var top;
      if (state.pointerType === "touch" || state.pointerType === "keyboard") {
        var hitRect = hit.getBoundingClientRect();
        var dayX = hitRect.left - wrapperRect.left + hitRect.width * state.day / monthDays;
        left = dayX - tipWidth / 2;
        top = 4;
      } else {
        var pointerX = state.clientX - wrapperRect.left;
        var pointerY = state.clientY - wrapperRect.top;
        left = pointerX + 14;
        top = pointerY + 14;
        if (left + tipWidth > wrapperRect.width - 4) left = pointerX - tipWidth - 14;
        if (top + tipHeight > wrapperRect.height - 4) top = pointerY - tipHeight - 14;
      }
      left = Math.max(4, Math.min(left, wrapperRect.width - tipWidth - 4));
      top = Math.max(4, Math.min(top, wrapperRect.height - tipHeight - 4));
      tooltip.style.left = Math.round(left) + "px";
      tooltip.style.top = Math.round(top) + "px";
    }

    function showDay(day, clientX, clientY, pointerType) {
      state.day = day;
      state.pointerType = pointerType;
      state.clientX = clientX;
      state.clientY = clientY;
      var title = "第 " + day + " 日";
      if (day > cutoff && currentLabel) title += " · " + currentLabel + "含未来";
      dayEl.textContent = title;
      roles.forEach(function (role) {
        var item = data[role];
        var valueEl = valueEls[role];
        var hasValue = item && day - 1 < item.points.length;
        if (valueEl) valueEl.textContent = hasValue ? item.values[day - 1] : "—";
      });
      focusPoints.forEach(function (point) {
        var role = point.getAttribute("data-role");
        var item = data[role];
        var hasValue = item && day - 1 < item.points.length;
        if (hasValue) {
          point.setAttribute("cx", item.points[day - 1][0]);
          point.setAttribute("cy", item.points[day - 1][1]);
          point.style.display = "";
        } else {
          point.style.display = "none";
        }
      });
      var x = data.current.points[day - 1][0];
      vLine.setAttribute("x1", x);
      vLine.setAttribute("x2", x);
      wrapper.classList.add("is-active");
      tooltip.hidden = false;
      positionTooltip();
    }

    function clearSelection() {
      state.day = -1;
      state.pinned = false;
      state.pointerId = null;
      wrapper.classList.remove("is-active");
      tooltip.hidden = true;
      if (focusLayer) focusLayer.style.display = "";
    }

    svg.addEventListener("pointermove", function (event) {
      if (event.pointerType === "touch" && state.pointerId !== event.pointerId) return;
      if (state.pointerId !== null && state.pointerId !== event.pointerId) return;
      var day = dayFromClientX(event.clientX);
      if (day > 0) showDay(day, event.clientX, event.clientY, event.pointerType);
    });

    svg.addEventListener("pointerdown", function (event) {
      if (event.pointerType === "mouse" && event.button !== 0) return;
      var day = dayFromClientX(event.clientX);
      if (day < 1) return;
      state.pointerId = event.pointerId;
      state.pinned = true;
      showDay(day, event.clientX, event.clientY, event.pointerType);
      try {
        svg.setPointerCapture(event.pointerId);
      } catch (error) {}
    });

    function endPointer(event) {
      if (state.pointerId === event.pointerId) state.pointerId = null;
    }
    svg.addEventListener("pointerup", endPointer);
    svg.addEventListener("pointercancel", endPointer);
    svg.addEventListener("pointerleave", function () {
      if (state.pointerId !== null) return;
      if (state.pinned) return;
      clearSelection();
    });

    document.addEventListener("pointerdown", function (event) {
      if (state.day < 0) return;
      if (wrapper.contains(event.target)) return;
      clearSelection();
    });

    svg.addEventListener("keydown", function (event) {
      var key = event.key;
      if (key === "Escape") {
        if (state.day >= 0) {
          event.preventDefault();
          clearSelection();
        }
        return;
      }
      if (key !== "ArrowLeft" && key !== "ArrowRight" && key !== "Home" && key !== "End") return;
      event.preventDefault();
      var day = state.day;
      if (day < 1) {
        day = (key === "ArrowLeft" || key === "End") ? monthDays : 1;
      } else if (key === "ArrowLeft") {
        day = Math.max(1, day - 1);
      } else if (key === "ArrowRight") {
        day = Math.min(monthDays, day + 1);
      } else if (key === "Home") {
        day = 1;
      } else {
        day = monthDays;
      }
      state.pinned = true;
      keyboardMode = true;
      setKeyboardFocus(true);
      showDay(day, 0, 0, "keyboard");
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && state.day >= 0) clearSelection();
    });

    window.addEventListener("resize", function () {
      if (state.day >= 0) positionTooltip();
    });
  });
})();
"""


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _nice_ticks(max_value: float) -> list[float]:
    if max_value <= 0:
        return [0.0, 1.0]
    raw_step = max_value / 4
    magnitude = 10 ** math.floor(math.log10(raw_step))
    normalized = raw_step / magnitude
    for candidate in (1.0, 2.0, 2.5, 4.0, 5.0, 10.0):
        if normalized <= candidate:
            step = candidate * magnitude
            break
    else:
        step = 10.0 * magnitude
    top = math.ceil(max_value / step - 1e-9) * step
    count = int(round(top / step))
    return [round(i * step, 6) for i in range(count + 1)]


def _axis_ticks(min_value: float, max_value: float) -> list[float]:
    """返回覆盖 [min_value, max_value] 的整数型刻度；非负时保持原 0 起点样式。"""
    if min_value >= 0:
        return _nice_ticks(max(max_value, 1.0))
    span = max(max_value, 0.0) - min_value
    raw_step = max(span, 1.0) / 4
    magnitude = 10 ** math.floor(math.log10(raw_step))
    normalized = raw_step / magnitude
    for candidate in (1.0, 2.0, 2.5, 4.0, 5.0, 10.0):
        if normalized <= candidate:
            step = candidate * magnitude
            break
    else:
        step = 10.0 * magnitude
    low = math.floor(min_value / step + 1e-9) * step
    high = math.ceil(max_value / step - 1e-9) * step
    count = int(round((high - low) / step))
    ticks = [round(low + index * step, 6) for index in range(count + 1)]
    return [0.0 if abs(value) < 1e-9 else value for value in ticks]


def _day_ticks(month_days: int) -> list[int]:
    ticks = [day for day in (1, 5, 10, 15, 20, 25) if day < month_days]
    ticks.append(month_days)
    return ticks


def _chart_footnote_html(month_short: str, cutoff: int) -> str:
    safe_month = _esc(month_short)
    return (
        '<p class="footnote">三个月都画到各自月末；'
        f"{safe_month}在统计日（{cutoff} 日）及之前为实线并保留浅橙色面积，"
        "之后为虚线（已记录的未来账单）且不填充。竖虚线处是同期对比点；"
        "同样的天数内，线越低、越平，花得越慢。</p>"
    )


CHART_STYLE = {
    "current": {"color": "#c2410c", "width": 2.8, "dash": None, "future_dash": "6 4"},
    "last_month": {"color": "#2563eb", "width": 2.0, "dash": "7 4"},
    "two_months_ago": {"color": "#0f766e", "width": 2.0, "dash": "2.5 4"},
}


def _svg_chart(pace: dict[str, Any], month_days: int, subject: str = "") -> str:
    series = {item["role"]: item for item in pace["series"]}
    cutoff = int(pace["cutoff_day"])
    width, height = 340, 228
    values = [value for item in pace["series"] for value in item["cumulative"]]
    max_value = max(values, default=0.0)
    min_value = min(values, default=0.0)
    ticks = _axis_ticks(min(min_value, 0.0), max(max_value, 1.0))
    y_min = ticks[0]
    y_max = ticks[-1]
    if y_max <= y_min:
        y_max = y_min + 1.0
    # Y 轴刻度标签移到各自轴线上方（绘图区内、左对齐），把横向空间留给折线。
    left = 16
    right, top, bottom = 10, 28, 28
    plot_w = width - left - right
    plot_h = height - top - bottom

    def x_at(day: float) -> float:
        return left + plot_w * day / month_days

    def y_at(value: float) -> float:
        return top + plot_h * (1 - (value - y_min) / (y_max - y_min))

    current_label = series["current"]["label"]
    last_label = series["last_month"]["label"]
    prev2_label = series["two_months_ago"]["label"]
    current_item = series["current"]
    subject_prefix = f"{subject} · " if subject else ""
    aria = (
        f"{subject_prefix}近三个月累计支出折线图（三个月均为整月；{current_label}在 {cutoff} 日之后为虚线，表示已记录的未来账单）："
        f"{current_label}截至 {cutoff} 日 {current_item['same_period_total']:,.2f} 元、全月 {current_item['total']:,.2f} 元；"
        f"{last_label}全月 {series['last_month']['total']:,.2f} 元；"
        f"{prev2_label}全月 {series['two_months_ago']['total']:,.2f} 元"
    )
    aria_label = (
        f"{subject_prefix}近三个月累计支出折线图。"
        f"悬停、点击、触摸滑动或方向键按日查看 {current_label}、{last_label}、{prev2_label}累计支出。"
    )

    parts = [
        f'<svg class="chart-svg" viewBox="0 0 {width} {height}" role="img" tabindex="0" aria-label="{_esc(aria_label)}" xmlns="http://www.w3.org/2000/svg">',
        f"<desc>{_esc(aria)}</desc>",
    ]

    # 刻度标签先于面积和折线写入 SVG，层级更低，允许被折线覆盖。
    for tick in ticks:
        y = y_at(tick)
        grid_class = "grid grid-zero" if tick == 0 else "grid"
        parts.append(f'<line class="{grid_class}" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"/>')
        if tick == 0:
            label = "0"
        else:
            tick_text = f"{abs(tick):,.0f}" if abs(tick) >= 10 else f"{abs(tick):,.1f}"
            label = ("−¥" if tick < 0 else "¥") + tick_text
        parts.append(f'<text class="axis-label" x="{left + 6}" y="{y:.1f}" dy="-0.32em" text-anchor="start">{label}</text>')

    for day in _day_ticks(month_days):
        x = x_at(day)
        parts.append(f'<line class="tick" x1="{x:.1f}" y1="{top + plot_h}" x2="{x:.1f}" y2="{top + plot_h + 3}"/>')
        anchor = "end" if day == month_days else "middle"
        dx = -1 if day == month_days else 0
        parts.append(f'<text class="axis-label" x="{x + dx:.1f}" y="{height - 8}" text-anchor="{anchor}">{day}</text>')

    # 统计日竖线：用于读取三条线在同一“当月第 N 天”的同期对比值
    cutoff_x = x_at(cutoff)
    parts.append(
        f'<line class="cutoff" x1="{cutoff_x:.1f}" y1="{top}" x2="{cutoff_x:.1f}" y2="{top + plot_h}"/>'
    )
    cutoff_anchor = "end" if cutoff >= month_days * 0.78 else "start"
    cutoff_label_x = cutoff_x - 3 if cutoff_anchor == "end" else cutoff_x + 3
    parts.append(
        f'<text class="cutoff-label" x="{cutoff_label_x:.1f}" y="{top + 10}" text-anchor="{cutoff_anchor}">统计日 {cutoff}</text>'
    )

    # 非未来的实际段（统计日及之前）保留浅橙色面积；未来虚线部分不填充。
    current_style = CHART_STYLE["current"]
    current_points = [(x_at(0), y_at(0))]
    current_points += [
        (x_at(day), y_at(value)) for day, value in enumerate(current_item["cumulative"], start=1)
    ]
    actual_days = min(cutoff, len(current_item["cumulative"]))
    solid_points = current_points[: actual_days + 1]
    baseline_y = y_at(0)
    area_points = [*solid_points, (solid_points[-1][0], baseline_y), (x_at(0), baseline_y)]
    area_text = " ".join(f"{x:.1f},{y:.1f}" for x, y in area_points)
    parts.append(
        f'<polygon points="{area_text}" fill="{current_style["color"]}" fill-opacity="0.075" stroke="none"/>'
    )

    def _path(points: list[tuple[float, float]]) -> str:
        return " ".join(
            ("M" if index == 0 else "L") + f" {x:.1f} {y:.1f}"
            for index, (x, y) in enumerate(points)
        )

    for role in ("two_months_ago", "last_month"):
        item = series[role]
        style = CHART_STYLE[role]
        points = [(x_at(0), y_at(0))]
        points += [(x_at(day), y_at(value)) for day, value in enumerate(item["cumulative"], start=1)]
        dash = f' stroke-dasharray="{style["dash"]}"' if style["dash"] else ""
        data_values = ";".join(_fmt_money(float(value)) for value in item["cumulative"])
        data_points = ";".join(f"{x:.1f},{y:.1f}" for x, y in points[1:])
        parts.append(
            f'<path class="series" data-role="{role}" data-label="{_esc(item["label"])}" '
            f'data-values="{_esc(data_values)}" data-points="{_esc(data_points)}" '
            f'd="{_path(points)}" stroke="{style["color"]}" stroke-width="{style["width"]}"{dash}/>'
        )
        end_x, end_y = points[-1]
        parts.append(f'<circle class="dot" cx="{end_x:.1f}" cy="{end_y:.1f}" r="2.4" fill="{style["color"]}"/>')

    # 当前月：统计日前实线（下方保留面积），统计日后（含已记录未来账单）虚线且不填充
    style = current_style
    points = current_points
    current_values = ";".join(_fmt_money(float(value)) for value in current_item["cumulative"])
    current_data_points = ";".join(f"{x:.1f},{y:.1f}" for x, y in points[1:])
    parts.append(
        f'<path class="series" data-role="current" data-label="{_esc(current_item["label"])}" '
        f'data-values="{_esc(current_values)}" data-points="{_esc(current_data_points)}" '
        f'd="{_path(solid_points)}" stroke="{style["color"]}" stroke-width="{style["width"]}"/>'
    )
    actual_x, actual_y = solid_points[-1]
    parts.append(f'<circle class="dot" cx="{actual_x:.1f}" cy="{actual_y:.1f}" r="3.2" fill="{style["color"]}"/>')
    if actual_days < len(current_item["cumulative"]):
        future_points = points[actual_days:]
        parts.append(
            f'<path class="series" d="{_path(future_points)}" stroke="{style["color"]}" '
            f'stroke-width="{style["width"]}" stroke-dasharray="{style["future_dash"]}"/>'
        )
        future_x, future_y = future_points[-1]
        parts.append(f'<circle class="dot future" cx="{future_x:.1f}" cy="{future_y:.1f}" r="2.6" fill="#ffffff"/>')

    parts.append(
        f'<rect class="cumulative-hit-area" x="{left}" y="{top}" width="{plot_w}" height="{plot_h}" fill="transparent" aria-hidden="true"/>'
        '<g class="cumulative-focus-layer" aria-hidden="true">'
        f'<line class="cumulative-crosshair" x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}"/>'
        '<circle class="cumulative-focus-point current" data-role="current" cx="0" cy="0" r="4.6"/>'
        '<circle class="cumulative-focus-point last" data-role="last_month" cx="0" cy="0" r="4.6"/>'
        '<circle class="cumulative-focus-point prev2" data-role="two_months_ago" cx="0" cy="0" r="4.6"/>'
        "</g>"
    )

    parts.append("</svg>")
    return "\n".join(parts)


def _cumulative_chart_html(pace: dict[str, Any], month_days: int, subject: str = "") -> str:
    classes = {"current": "current", "last_month": "last", "two_months_ago": "prev2"}
    by_role = {item["role"]: item for item in pace["series"]}
    rows = []
    for role in ("current", "last_month", "two_months_ago"):
        item = by_role[role]
        rows.append(
            '<p class="expense-tooltip-row">'
            f'<span class="expense-tooltip-mark {classes[role]}" aria-hidden="true"></span>'
            f'<span>{_esc(item["label"])}累计</span>'
            f'<strong data-cumulative-value="{role}"></strong>'
            "</p>"
        )
    return (
        f'<div class="cumulative-chart" data-month-days="{month_days}" data-cutoff="{int(pace["cutoff_day"])}">'
        f'{_svg_chart(pace, month_days, subject=subject)}'
        '<div class="expense-tooltip cumulative-tooltip" role="status" aria-live="polite" hidden>'
        '<p class="expense-tooltip-month cumulative-tooltip-day"></p>'
        + "".join(rows)
        + "</div></div>"
    )


def _legend_html(pace: dict[str, Any]) -> str:
    classes = {"current": "current", "last_month": "last", "two_months_ago": "prev2"}
    order = ("current", "last_month", "two_months_ago")
    by_role = {item["role"]: item for item in pace["series"]}
    current_label = by_role["current"]["label"]
    last_label = by_role["last_month"]["label"]
    prev2_label = by_role["two_months_ago"]["label"]
    items = []
    for role in order:
        item = by_role[role]
        scope = "全月"
        items.append(
            "<li>"
            f'<span class="legend-key"><span class="swatch {classes[role]}" aria-hidden="true"></span>'
            f'{_esc(item["label"])} <span class="legend-month">· {scope}</span></span>'
            f'<strong>{_fmt_money(item["total"])}</strong>'
            "</li>"
        )
    return (
        f'<ul class="legend" aria-label="图例（三个月均为整月累计；{current_label}统计日后为虚线，表示已记录的未来账单）">\n'
        + "\n".join(items)
        + "\n</ul>"
    )


def _daily_table_html(pace: dict[str, Any], month_days: int) -> str:
    series = pace["series"]
    header = "".join(
        f'<th scope="col">{_esc(item["label"])}</th>' for item in series
    )
    rows = []
    for day_index in range(month_days):
        cells = []
        for item in series:
            values = item["cumulative"]
            if day_index < len(values):
                cells.append(f"<td>{values[day_index]:,.2f}</td>")
            else:
                cells.append('<td aria-label="无数据">—</td>')
        rows.append(f'<tr><th scope="row">{day_index + 1}</th>{"".join(cells)}</tr>')
    return (
        '<details class="data-details">\n'
        "<summary>查看每日累计数据（单位：元）</summary>\n"
        '<div class="table-scroll">\n'
        '<table class="daily-table">\n'
        f'<thead><tr><th scope="col">日</th>{header}</tr></thead>\n'
        f"<tbody>\n{chr(10).join(rows)}\n</tbody>\n"
        "</table>\n</div>\n</details>"
    )


def _category_comparison_html(comparison: dict[str, Any]) -> str:
    months = comparison["months"]
    roles = [month["role"] for month in months]
    categories = [
        item
        for item in comparison["categories"]
        if max(float(item["expense"][role]) for role in roles) >= CATEGORY_DISPLAY_MIN_YUAN
    ]
    if not categories:
        return '<p class="footnote">近三个月没有单月达到展示门槛的支出分类。</p>'

    classes = {"current": "current", "last_month": "last", "two_months_ago": "prev2"}
    group_order = "、".join(str(month["label"]) for month in months)
    legend_items = []
    for month in months:
        role = month["role"]
        legend_items.append(
            '<li class="cat-legend-item">'
            f'<span class="cat-legend-mark {classes[role]}" aria-hidden="true"></span>'
            f'{_esc(month["label"])}'
            "</li>"
        )
    legend = (
        f'<ul class="cat-legend" aria-label="分类条形图图例（组内顺序：{_esc(group_order)}）">'
        + "".join(legend_items)
        + "</ul>"
    )

    months_by_role = {month["role"]: month for month in months}
    cutoff = int(months_by_role["current"]["cutoff_day"])
    month_days = _days_in_month(months_by_role["current"]["month"])
    chart_footnote = _chart_footnote_html(months_by_role["current"]["label"], cutoff)

    groups = []
    for index, item in enumerate(categories):
        rows = []
        for month in months:
            role = month["role"]
            base_width = max(0.0, min(100.0, float(item["long_dash_pct"][role])))
            solid_width = max(0.0, min(100.0, float(item["short_solid_pct"][role])))
            rows.append(
                f'<span class="cat-row {classes[role]}">'
                f'<span class="cat-month">{_esc(month["label"])}</span>'
                f'<span class="cat-track" aria-hidden="true">'
                f'<span class="cat-dash {classes[role]}" style="width:{base_width:.2f}%"></span>'
                f'<span class="cat-solid {classes[role]}" style="width:{solid_width:.2f}%"></span>'
                f'</span>'
                f'<span class="cat-amount">{_fmt_money(item["expense"][role])}</span>'
                "</span>"
            )
        chart_id = f"cat-chart-{index}"
        chart_series = []
        for role in ("two_months_ago", "last_month", "current"):
            month = months_by_role[role]
            chart_series.append(
                {
                    "role": role,
                    "label": month["label"],
                    "month": month["month"],
                    "cumulative": item["cumulative"][role],
                    "total": item["expense"][role],
                    "same_period_total": item["expense_to_cutoff"][role],
                }
            )
        chart_pace = {"cutoff_day": cutoff, "series": chart_series}
        detail = (
            f'<div class="cat-detail" id="{chart_id}">'
            '<div class="cat-detail-head">'
            "<div>"
            f'<p class="eyebrow">消费节奏 · {_esc(item["category"])}</p>'
            '<h3 class="cat-detail-title">近三个月累计支出</h3>'
            "</div>"
            '<p class="range">每月 1 日至月末</p>'
            "</div>"
            f'{_cumulative_chart_html(chart_pace, month_days, subject=item["category"])}'
            f"{_legend_html(chart_pace)}"
            f"{chart_footnote}"
            f"{_daily_table_html(chart_pace, month_days)}"
            "</div>"
        )
        category_name = _esc(item["category"])
        # 用原生 details/summary 展开折叠：不依赖 JS，整个分类区（标题 + 进度条）都可点击/键盘触发。
        groups.append(
            '<li class="cat-group">'
            '<details class="cat-disclosure">'
            '<summary class="cat-summary">'
            '<span class="cat-toggle">'
            f'<span class="cat-name">{category_name}</span>'
            '<span class="cat-chevron" aria-hidden="true"></span>'
            "</span>"
            '<span class="cat-rows">'
            + "".join(rows)
            + "</span>"
            "</summary>"
            + detail
            + "</details>"
            + "</li>"
        )

    return (
        legend
        + f'\n<ol class="category-list" aria-label="支出分类（点击分类标题展开或折叠其累计支出图；浅色底条为整月占比，深色实线为截至统计日的累计进度；按 {_esc(months[0]["label"])}整月支出从高到低排序；三个月支出都低于 {CATEGORY_DISPLAY_MIN_YUAN} 元的分类不展示）">\n'
        + "\n".join(groups)
        + "\n</ol>"
    )


def _balance_chart_svg(rows: list[dict[str, Any]]) -> str:
    """最近 N 个月的月支出折线图（含 3 月滑动平均灰色虚线）；样式沿用主图的坐标轴与 SVG 类。"""
    n = len(rows)
    expenses = [float(row["expense"]) for row in rows]
    averages = [float(row["expense_ma3"]) for row in rows]
    differences = [float(row["expense_diff_ma3"]) for row in rows]
    width, height = 340, 228
    values = expenses + averages + differences
    ticks = _axis_ticks(min(0.0, min(values)), max(max(values), 1.0))
    y_min, y_max = ticks[0], ticks[-1]
    if y_max <= y_min:
        y_max = y_min + 1.0
    left = 16
    right, top, bottom = 10, 28, 28
    plot_w = width - left - right
    plot_h = height - top - bottom

    def x_at(index: int) -> float:
        return left + plot_w * index / (n - 1) if n > 1 else left + plot_w / 2

    def y_at(value: float) -> float:
        return top + plot_h * (1 - (value - y_min) / (y_max - y_min))

    current_label = _month_label(rows[-1]["month"])
    values_text = "，".join(f"{row['month']} {row['expense']:,.2f} 元" for row in rows)
    averages_text = "，".join(f"{row['month']} {value:,.2f} 元" for row, value in zip(rows, averages))
    differences_text = "，".join(f"{row['month']} {_fmt_signed(value)}" for row, value in zip(rows, differences))
    aria = (
        f"最近 {n} 个月支出曲线图（{rows[0]['month']} 至 {rows[-1]['month']}；"
        f"{current_label}按整月口径，含已记录未来账单；含 3 月滑动平均灰色虚线）：{values_text}；"
        f"3 月滑动平均：{averages_text}；差值（月支出 − 3 月滑动平均）：{differences_text}"
    )
    aria_label = "最近 15 个月支出曲线图。悬停、点击、触摸滑动或方向键查看每月支出、3 个月均值与差值。"
    parts = [
        f'<svg class="chart-svg balance-svg" viewBox="0 0 {width} {height}" role="img" tabindex="0" aria-label="{_esc(aria_label)}" xmlns="http://www.w3.org/2000/svg">',
        f"<desc>{_esc(aria)}</desc>",
    ]

    # 刻度标签先于面积和折线写入 SVG，层级更低，允许被折线覆盖。
    for tick in ticks:
        y = y_at(tick)
        grid_class = "grid grid-zero" if tick == 0 else "grid"
        parts.append(f'<line class="{grid_class}" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"/>')
        if tick == 0:
            label = "0"
        else:
            tick_text = f"{abs(tick):,.0f}" if abs(tick) >= 10 else f"{abs(tick):,.1f}"
            label = ("−¥" if tick < 0 else "¥") + tick_text
        parts.append(f'<text class="axis-label" x="{left + 6}" y="{y:.1f}" dy="-0.32em" text-anchor="start">{label}</text>')

    if n == 15:
        tick_indices = [0, 7, 14]
    elif n <= 1:
        tick_indices = [0]
    else:
        tick_indices = sorted(set(round(i * (n - 1) / 4) for i in range(5)))
    for index in tick_indices:
        x = x_at(index)
        parts.append(f'<line class="tick" x1="{x:.1f}" y1="{top + plot_h}" x2="{x:.1f}" y2="{top + plot_h + 3}"/>')
        anchor = "start" if index == 0 else "end" if index == n - 1 else "middle"
        parts.append(f'<text class="axis-label" x="{x:.1f}" y="{height - 8}" text-anchor="{anchor}">{_esc(rows[index]["month"])}</text>')

    points = [(x_at(index), y_at(value)) for index, value in enumerate(expenses)]
    # 所有支出均为正时，给曲线下方加淡色面积；出现负支出时只画曲线避免面积跨过零线。
    if min(expenses) >= 0:
        area = [(points[0][0], y_at(0)), *points, (points[-1][0], y_at(0))]
        area_text = " ".join(f"{x:.1f},{y:.1f}" for x, y in area)
        parts.append(f'<polygon points="{area_text}" fill="#0f766e" fill-opacity="0.07" stroke="none"/>')
    # 差值柱：月支出 − 3 月滑动平均，与折线共用 XY 轴，从 0 基线向上/向下画正/负值。
    zero_y = y_at(0.0)
    bar_width = 12.0
    for index, difference in enumerate(differences):
        value_y = y_at(difference)
        bar_height = abs(value_y - zero_y)
        if bar_height < 0.01:
            continue
        bar_x = max(float(left), min(x_at(index) - bar_width / 2, float(width - right) - bar_width))
        bar_y = min(zero_y, value_y)
        sign_class = "negative" if difference < 0 else "positive"
        parts.append(
            f'<rect class="expense-diff-bar {sign_class}" x="{bar_x:.2f}" y="{bar_y:.2f}" '
            f'width="{bar_width:.1f}" height="{bar_height:.2f}"/>'
        )
    average_points = [(x_at(index), y_at(value)) for index, value in enumerate(averages)]
    average_path = "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in average_points)
    parts.append(
        f'<path class="series balance-average" d="{average_path}" stroke="#64748b" '
        'stroke-width="2" stroke-dasharray="6 4"/>'
    )
    path = "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in points)
    parts.append(f'<path class="series" d="{path}" stroke="#0f766e" stroke-width="2.4"/>')
    for index, (x, y) in enumerate(points):
        dot_data = (
            f' data-month="{_esc(rows[index]["month"])}"'
            f' data-expense-label="{_esc(_fmt_money(rows[index]["expense"]))}"'
            f' data-average-label="{_esc(_fmt_money(averages[index]))}"'
            f' data-diff-label="{_esc(_fmt_signed(differences[index]))}"'
            f' data-average-y="{y_at(averages[index]):.1f}"'
        )
        if index == n - 1:
            parts.append(f'<circle class="balance-dot last" cx="{x:.1f}" cy="{y:.1f}" r="3.4"{dot_data}/>')
        else:
            parts.append(f'<circle class="balance-dot" cx="{x:.1f}" cy="{y:.1f}" r="2.2"{dot_data}/>')
    parts.append(
        f'<rect class="expense-hit-area" x="{left}" y="{top}" width="{plot_w}" height="{plot_h}" fill="transparent" aria-hidden="true"/>'
        '<g class="expense-focus-layer" aria-hidden="true">'
        f'<line class="expense-crosshair expense-crosshair-v" x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}"/>'
        f'<line class="expense-crosshair expense-crosshair-h" x1="{left}" y1="{top + plot_h}" x2="{width - right}" y2="{top + plot_h}"/>'
        f'<circle class="expense-focus-dot" cx="{left}" cy="{top + plot_h}" r="5.4"/>'
        f'<circle class="expense-focus-average" cx="{left}" cy="{top + plot_h}" r="4.4"/>'
        "</g>"
    )

    parts.append("</svg>")
    return "\n".join(parts)


def _balance_table_html(rows: list[dict[str, Any]]) -> str:
    body = []
    for row in rows:
        body.append(
            f'<tr><th scope="row">{_esc(row["month"])}</th>'
            f'<td>{row["expense"]:,.2f}</td><td>{row["expense_ma3"]:,.2f}</td>'
            f'<td>{row["expense_diff_ma3"]:+,.2f}</td></tr>'
        )
    return (
        '<details class="data-details">\n'
        f"<summary>查看最近 {len(rows)} 个月支出数据（单位：元）</summary>\n"
        '<div class="table-scroll">\n<table class="daily-table">\n'
        '<thead><tr><th scope="col">月份</th><th scope="col">支出</th><th scope="col">3 个月滑动平均</th><th scope="col">差值</th></tr></thead>\n'
        f"<tbody>{''.join(body)}</tbody>\n"
        "</table>\n</div>\n</details>"
    )


def _balance_legend_html() -> str:
    return (
        '<ul class="legend balance-legend" aria-label="最近 15 个月支出图例">'
        '<li><span class="legend-key"><span class="swatch balance" aria-hidden="true"></span>月度支出</span></li>'
        '<li><span class="legend-key"><span class="swatch moving-average" aria-hidden="true"></span>3 个月滑动平均</span></li>'
        '<li title="差值 = 月支出 − 3 个月滑动平均；橙色向上为正，蓝色向下为负"><span class="legend-key"><span class="swatch difference" aria-hidden="true"></span>差值</span></li>'
        "</ul>"
    )


def _display_datetime(value: str) -> str:
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def render_html(stats: dict[str, Any]) -> str:
    current = stats["current_month"]
    pace = stats["pace"]
    category_comparison = stats["category_comparison"]
    months = stats["months"]
    as_of = stats["as_of"]
    generated_display = _display_datetime(stats["generated_at"])
    current_ym = current["month"]
    year, month = current_ym.split("-")
    month_title = f"{year} 年 {int(month)} 月"
    month_short = _month_label(current_ym)
    prev1_short = _month_label(_month(current_ym, -1))
    prev2_short = _month_label(_month(current_ym, -2))
    cutoff = int(pace["cutoff_day"])
    month_days = int(current["days_in_month"])

    expense_rows = months[-15:]
    expense_last = expense_rows[-1]
    expense_avg = round(sum(float(row["expense"]) for row in expense_rows) / len(expense_rows), 2)

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light">
<meta name="description" content="截至 {_esc(as_of)} 的账单洞察：近三个月累计支出、支出分类与最近 15 个月支出曲线。">
<title>账单洞察 · {_esc(month_title)}</title>
<style>{PAGE_CSS}</style>
</head>
<body>
<header class="site-header">
  <div class="inner header-row">
    <div>
      <p class="kicker">EXPENSE INSIGHTS</p>
      <h1>账单洞察</h1>
      <p class="header-sub">截至 {_esc(as_of)} · {len(months)} 个月 · {stats['included_count']:,} 笔</p>
    </div>
    <p class="updated">更新于<time datetime="{_esc(stats['generated_at'])}">{_esc(generated_display)}</time></p>
  </div>
</header>
<main>
  <section class="card chart-card" aria-labelledby="chart-heading">
    <div class="card-head">
      <div>
        <p class="eyebrow">消费节奏</p>
        <h2 id="chart-heading">近三个月累计支出</h2>
      </div>
      <p class="range">每月 1 日至月末</p>
    </div>
    {_cumulative_chart_html(pace, month_days)}
    {_legend_html(pace)}
    {_chart_footnote_html(month_short, cutoff)}
    {_daily_table_html(pace, month_days)}
  </section>

  <section class="card" aria-labelledby="category-heading">
    <div class="card-head">
      <div>
        <p class="eyebrow">分类</p>
        <h2 id="category-heading">近三个月支出分类</h2>
      </div>
      <p class="range">占各月支出</p>
    </div>
    {_category_comparison_html(category_comparison)}
    <p class="footnote">浅色底条 = 该分类整月支出占当月整月总支出的比例；深色实线 = 各月 1 日至统计截点（{cutoff} 日；该月没有这一天则取全月）的分类累计占当月整月总支出的比例，叠在浅色底条上。分子为负按 0，对应分母 ≤ 0 时该线长度为 0；同月同色系，与该月累计折线一致。分类按 {month_short}整月支出从高到低，组内顺序为 {month_short} → {prev1_short} → {prev2_short}；本区与累计折线图的 {month_short} 都含已记录未来账单（折线图统计日后为虚线）。三个月支出都低于 {CATEGORY_DISPLAY_MIN_YUAN} 元的分类不展示。</p>
  </section>

  <section class="card balance-card" aria-labelledby="balance-heading">
    <div class="card-head">
      <div>
        <p class="eyebrow">月度趋势</p>
        <h2 id="balance-heading">最近 15 个月支出</h2>
      </div>
      <p class="range">{_esc(expense_rows[0]['month'])} 至 {_esc(expense_rows[-1]['month'])}</p>
    </div>
    <div class="balance-summary">
      <div>
        <span class="balance-label">{month_short}支出 {('<span class="chip">含未来记录</span>' if expense_last.get('includes_future') else '')}</span>
        <strong>{_fmt_money(expense_last['expense'])}</strong>
      </div>
      <div>
        <span class="balance-label">{len(expense_rows)} 个月月均支出</span>
        <strong>{_fmt_money(expense_avg)}</strong>
      </div>
      </div>
      <div class="expense-chart" id="expense-trend-chart">
        {_balance_chart_svg(expense_rows)}
        <div class="expense-tooltip" id="expense-trend-tooltip" role="status" aria-live="polite" hidden>
          <p class="expense-tooltip-month"></p>
          <p class="expense-tooltip-row"><span class="expense-tooltip-mark balance" aria-hidden="true"></span><span>当月支出</span><strong class="expense-tooltip-expense"></strong></p>
          <p class="expense-tooltip-row"><span class="expense-tooltip-mark average" aria-hidden="true"></span><span>3 个月均值</span><strong class="expense-tooltip-average"></strong></p>
          <p class="expense-tooltip-row"><span class="expense-tooltip-mark difference" aria-hidden="true"></span><span>差值</span><strong class="expense-tooltip-diff"></strong></p>
        </div>
      </div>
      {_balance_legend_html()}
      <p class="footnote">支出 = 工资及其他收入以外的分类带符号金额之和取反（正数报销、退款会冲减支出）；{month_short}按整月口径，包含已记录的未来账单（收入 {_fmt_money(expense_last['income'])}、支出 {_fmt_money(expense_last['expense'])}），其余月份为完整自然月。柱形差值 = 当月支出 − 3 个月滑动平均，正值橙色向上、负值蓝色向下，与两条折线共用 XY 轴。</p>
    {_balance_table_html(expense_rows)}
  </section>
</main>
<footer class="site-footer">
  <div class="foot-inner">
    <p><strong>口径</strong>　收入 = 工资 + 其他收入；支出 = 其余分类带符号金额之和取反（正数报销、退款会冲减支出）；结余 = 收入 − 支出。</p>
    <p>统计截止日为 {_esc(as_of)}（已排除晚于该日的 {stats['excluded_future_count']} 条未来记录）；累计折线图、支出分类与最近 15 个月支出的 {month_short}按整月口径，包含当月已记录的未来账单（折线图在统计日后为虚线）。金额单位为元。</p>
    <p>更新于 {_esc(generated_display)} · 静态页面只含汇总数据，不含逐笔明细或备注。</p>
  </div>
</footer>
<script>{CHART_FONT_JS}
{EXPENSE_INTERACTION_JS}
{CUMULATIVE_INTERACTION_JS}</script>
</body>
</html>
"""
    return page


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _parse_as_of(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("日期格式应为 YYYY-MM-DD") from exc


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="收集账单 → 分析 → 更新统计 JSON 与静态 HTML")
    ap.add_argument("--env", default=str(BASE_DIR.parent / ".env"), help=".env 路径（提供 OBSIDIAN_VAULT_PATH）")
    ap.add_argument("--bills", default=str(DEFAULT_BILLS), help="明细 JSON 路径（默认 data/bills.json）")
    ap.add_argument("--stats", default=str(DEFAULT_STATS), help="统计 JSON 路径（默认 data/stats.json）")
    ap.add_argument("--html", default=str(DEFAULT_HTML), help="输出 HTML 路径（默认 index.html）")
    ap.add_argument("--as-of", type=_parse_as_of, default=date.today(), help="统计截止日 YYYY-MM-DD（默认今天）")
    ap.add_argument("--skip-collect", action="store_true", help="跳过收集，仅用现有明细 JSON 重算")
    args = ap.parse_args()

    bills_path = Path(args.bills)
    stats_path = Path(args.stats)
    html_path = Path(args.html)

    if not args.skip_collect:
        env = read_env(Path(args.env))
        vault_raw = env.get("OBSIDIAN_VAULT_PATH", "")
        if not vault_raw:
            print("错误：.env 里没有 OBSIDIAN_VAULT_PATH", file=sys.stderr)
            return 2
        bills_root = Path(vault_raw).expanduser() / "Privacy" / "Bills"
        if not bills_root.is_dir():
            print("错误：笔记库下找不到 Privacy/Bills/", file=sys.stderr)
            return 2
        try:
            payload = collect_bills(bills_root)
            write_json_atomic(bills_path, payload)
        except (BillFormatError, OSError) as exc:
            print(f"错误：收集账单失败：{exc}", file=sys.stderr)
            return 1
        print(f"1/3 已收集明细：{payload['count']} 条 → {bills_path}")
    elif not bills_path.is_file():
        print(f"错误：找不到明细 JSON：{bills_path}（请先不带 --skip-collect 运行一次）", file=sys.stderr)
        return 2

    try:
        detail = json.loads(bills_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"错误：读取明细 JSON 失败：{exc}", file=sys.stderr)
        return 1

    try:
        stats = analyze_bills(detail, args.as_of)
    except ValueError as exc:
        print(f"错误：分析失败：{exc}", file=sys.stderr)
        return 1
    try:
        write_json_atomic(stats_path, stats)
        html_text = render_html(stats)
        _write_text_atomic(html_path, html_text)
    except OSError as exc:
        print(f"错误：写出结果失败：{exc}", file=sys.stderr)
        return 1

    cur = stats["current_month"]
    comps = []
    for item in stats["pace"]["comparisons"]:
        suffix = f"（{item['pct']:+.2f}%）" if item["pct"] is not None else ""
        comps.append(f"较 {item['label']}{_fmt_signed(item['diff'])}{suffix}")
    print(f"2/3 已分析：截至 {stats['as_of']}，纳入 {stats['included_count']} 条，排除未来 {stats['excluded_future_count']} 条")
    print(
        f"    {_month_label(cur['month'])}支出 {_fmt_money(cur['expense'])}，"
        f"{stats['pace']['summary']}（{'；'.join(comps)}）"
    )
    print(f"3/3 已更新：{stats_path}、{html_path}（{len(html_text.encode('utf-8'))} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
