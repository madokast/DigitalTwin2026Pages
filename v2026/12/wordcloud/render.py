#!/usr/bin/env python3
"""把 analyze.py 产出的词频 JSON 渲染成单个静态 HTML（词云）。

前端库走 CDN，不下载到本地；数据内联进 HTML，不依赖任何后端。
版式为移动端优先的响应式设计，词云容器固定宽高比 2:1。

用法：
    .venv\\Scripts\\python.exe v2026/12/wordcloud/render.py
    .venv\\Scripts\\python.exe v2026/12/wordcloud/render.py --in v2026/12/wordcloud/data/wordfreq.json --out v2026/12/wordcloud/wordcloud.html
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>词云 · {source}</title>
<style>
  :root {{ color-scheme: light; -webkit-text-size-adjust: 100%; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans SC", system-ui, sans-serif;
    background: #f6f7f9;
    color: #1f2430;
    min-height: 100vh;
    min-height: 100dvh;
    display: flex;
    flex-direction: column;
  }}
  .inner {{ width: 100%; max-width: 1200px; margin: 0 auto; }}

  /* 移动端基础样式（默认） */
  header {{
    padding: 16px 16px 10px;
    border-bottom: 1px solid #e3e6eb;
    background: #fff;
  }}
  h1 {{
    margin: 0 0 6px;
    font-size: 18px;
    line-height: 1.35;
    font-weight: 600;
    letter-spacing: .3px;
    overflow-wrap: anywhere;
  }}
  .meta {{ display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 12px; line-height: 1.5; color: #6b7280; }}
  .meta b {{ color: #111827; font-weight: 600; }}

  main {{
    flex: 1;
    width: 100%;
    max-width: 1200px;
    margin: 0 auto;
    padding: 12px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }}

  /* 词云容器：固定宽 2 : 高 1 */
  #wrap {{
    position: relative;
    width: 100%;
    aspect-ratio: 2 / 1;
    background: #fff;
    border: 1px solid #e3e6eb;
    border-radius: 10px;
    overflow: hidden;
  }}
  @supports not (aspect-ratio: 2 / 1) {{
    #wrap {{ height: 0; padding-bottom: 50%; }}
  }}
  #cloud {{ position: absolute; inset: 0; display: block; width: 100%; height: 100%; }}
  #fallback {{
    display: none;
    position: absolute; inset: 0;
    align-items: center; justify-content: center;
    text-align: center; padding: 24px;
    font-size: 13px; line-height: 1.8; color: #b42318;
    background: #fff8f7;
  }}

  details {{
    background: #fff;
    border: 1px solid #e3e6eb;
    border-radius: 10px;
    padding: 10px 14px;
    font-size: 13px;
  }}
  summary {{ cursor: pointer; color: #374151; font-weight: 600; }}
  ol {{ margin: 10px 0 0; padding-left: 20px; columns: 1; column-gap: 20px; }}
  li {{ margin: 3px 0; color: #374151; break-inside: avoid; }}
  li span {{ color: #9ca3af; }}
  footer {{
    width: 100%;
    max-width: 1200px;
    margin: 0 auto;
    padding: 0 16px 16px;
    font-size: 12px;
    color: #9ca3af;
    line-height: 1.7;
  }}

  /* 平板及以上 */
  @media (min-width: 600px) {{
    header {{ padding: 20px 24px 12px; }}
    h1 {{ font-size: 20px; }}
    .meta {{ font-size: 13px; gap: 6px 18px; }}
    main {{ padding: 16px 24px 24px; gap: 14px; }}
    details {{ padding: 12px 16px; }}
    ol {{ columns: 2; column-gap: 24px; }}
    footer {{ padding: 0 24px 18px; }}
  }}
  /* 桌面 */
  @media (min-width: 900px) {{
    ol {{ columns: 3; }}
  }}
  @media (min-width: 1200px) {{
    ol {{ columns: 4; }}
  }}
</style>
</head>
<body>
<header>
  <div class="inner">
    <h1>词云 · {source}</h1>
    <div class="meta">
      <span>文件 <b>{files}</b> 篇</span>
      <span>词元 <b>{tokens}</b></span>
      <span>去重词 <b>{unique}</b></span>
      <span>候选 <b>{shown}</b> 词</span>
      <span>生成于 <b>{generated_at}</b></span>
    </div>
  </div>
</header>

<main>
  <div id="wrap">
    <canvas id="cloud"></canvas>
    <div id="fallback">
      CDN 上的词云库没能加载（多半是断网或被拦截）。<br>
      恢复网络后刷新即可；下面的词频列表不受影响。
    </div>
  </div>

  <details>
    <summary>全部 {shown} 个候选词（按频次）</summary>
    <ol>{items}</ol>
  </details>
</main>

<footer>数据由 analyze.py 生成，页面为纯静态单文件。小屏会按画布面积自动减少绘制词数，列表为全部候选词。</footer>

<script src="https://cdn.jsdelivr.net/npm/wordcloud@1.2.2/src/wordcloud2.js"></script>
<script>
const WORDS = {words_json};

function renderCloud() {{
  const canvas = document.getElementById('cloud');
  const box = document.getElementById('wrap');
  const w = Math.max(Math.round(box.clientWidth), 200);
  const h = Math.max(Math.round(box.clientHeight), 100);
  canvas.width = w;
  canvas.height = h;

  const area = w * h;

  // 按画布面积决定画多少个词：小屏自动少画，避免挤成一团
  const limit = Math.min(WORDS.length, Math.max(24, Math.round(area / 1600)));
  const picked = WORDS.slice(0, limit);

  const counts = picked.map(d => d[1]);
  const maxC = Math.max(...counts);
  const minC = Math.min(...counts);
  const logMin = Math.log(Math.max(minC, 1));
  const logMax = Math.log(Math.max(maxC, 2));
  const span = Math.max(logMax - logMin, 1e-6);

  // 字号按面积开方缩放，宽高比变化时保持稳定
  const base = Math.sqrt(area) / 800;
  const big = Math.max(22, 88 * base);
  const small = Math.max(9, 14 * base);

  const list = picked.map(([word, count]) => {{
    const t = (Math.log(Math.max(count, 1)) - logMin) / span;
    const size = small + (big - small) * Math.pow(t, 1.15);
    return [word, Math.round(size * 10) / 10];
  }});

  WordCloud(canvas, {{
    list: list,
    weightFactor: 1,
    gridSize: Math.max(4, Math.round(8 * base + 3)),
    fontFamily: '"Microsoft YaHei", "PingFang SC", "Noto Sans SC", sans-serif',
    color: 'random-dark',
    backgroundColor: 'transparent',
    rotateRatio: 0,
    minSize: 6,
    drawOutOfBound: false,
    clearCanvas: true
  }});
}}

if (typeof WordCloud === 'undefined') {{
  document.getElementById('fallback').style.display = 'flex';
  document.getElementById('cloud').style.display = 'none';
}} else {{
  try {{
    renderCloud();
    let timer = null;
    window.addEventListener('resize', () => {{
      clearTimeout(timer);
      timer = setTimeout(renderCloud, 220);
    }});
  }} catch (err) {{
    const fb = document.getElementById('fallback');
    fb.textContent = '词云渲染失败：' + (err && err.message ? err.message : err);
    fb.style.display = 'flex';
    document.getElementById('cloud').style.display = 'none';
  }}
}}
</script>
</body>
</html>
"""


def _force_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    _force_utf8_console()
    base = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="词频 JSON 渲染为静态 HTML 词云")
    ap.add_argument("--in", dest="inp", default=str(base / "data" / "wordfreq.json"))
    ap.add_argument("--out", default=str(base / "wordcloud.html"))
    args = ap.parse_args()

    payload = json.loads(Path(args.inp).read_text(encoding="utf-8"))
    words = payload.get("words", [])
    if not words:
        print("错误：JSON 里没有词频数据", flush=True)
        return 2

    items = "".join(
        f"<li>{w} <span>{c}</span></li>" for w, c in words
    )
    # 防止词里的 </script> 之类破坏内联数据
    words_json = json.dumps(words, ensure_ascii=False).replace("</", "<\\/")

    html = HTML_TEMPLATE.format(
        source=payload.get("source", "未命名"),
        files=payload.get("files", 0),
        tokens=payload.get("tokens", 0),
        unique=payload.get("unique", 0),
        shown=len(words),
        generated_at=payload.get("generated_at", ""),
        items=items,
        words_json=words_json,
    )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print(f"输出：{out_path}（{len(html)} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
