#!/usr/bin/env python3
"""把 analyze.py 产出的词频 JSON 渲染成单个静态 HTML（词云）。

前端库走 CDN，不下载到本地；数据内联进 HTML，不依赖任何后端。

用法：
    .venv\\Scripts\\python.exe v2026/12/render.py
    .venv\\Scripts\\python.exe v2026/12/render.py --in data/wordfreq.json --out wordcloud.html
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
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans SC", system-ui, sans-serif;
    background: #f6f7f9;
    color: #1f2430;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
  }}
  header {{
    padding: 22px 28px 14px;
    border-bottom: 1px solid #e3e6eb;
    background: #fff;
  }}
  h1 {{ margin: 0 0 8px; font-size: 20px; font-weight: 600; letter-spacing: .3px; }}
  .meta {{ display: flex; flex-wrap: wrap; gap: 18px; font-size: 13px; color: #6b7280; }}
  .meta b {{ color: #111827; font-weight: 600; }}
  main {{ flex: 1; display: flex; flex-direction: column; padding: 16px 20px 24px; }}
  #wrap {{
    position: relative;
    flex: 1;
    min-height: 420px;
    background: #fff;
    border: 1px solid #e3e6eb;
    border-radius: 10px;
    overflow: hidden;
  }}
  #cloud {{ display: block; width: 100%; height: 100%; }}
  #fallback {{
    display: none;
    position: absolute; inset: 0;
    align-items: center; justify-content: center;
    text-align: center; padding: 32px;
    font-size: 14px; line-height: 1.8; color: #b42318;
    background: #fff8f7;
  }}
  details {{
    margin-top: 14px;
    background: #fff;
    border: 1px solid #e3e6eb;
    border-radius: 10px;
    padding: 12px 16px;
    font-size: 13px;
  }}
  summary {{ cursor: pointer; color: #374151; font-weight: 600; }}
  ol {{ margin: 12px 0 0; padding-left: 22px; columns: 4 180px; column-gap: 24px; }}
  li {{ margin: 3px 0; color: #374151; break-inside: avoid; }}
  li span {{ color: #9ca3af; }}
  footer {{ padding: 0 28px 18px; font-size: 12px; color: #9ca3af; }}
</style>
</head>
<body>
<header>
  <h1>词云 · {source}</h1>
  <div class="meta">
    <span>文件 <b>{files}</b> 篇</span>
    <span>词元 <b>{tokens}</b></span>
    <span>去重词 <b>{unique}</b></span>
    <span>展示前 <b>{shown}</b></span>
    <span>生成于 <b>{generated_at}</b></span>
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
    <summary>前 {shown} 个词（按频次）</summary>
    <ol>{items}</ol>
  </details>
</main>

<footer>数据由 analyze.py 生成，页面为纯静态单文件。</footer>

<script src="https://cdn.jsdelivr.net/npm/wordcloud@1.2.2/src/wordcloud2.js"></script>
<script>
const WORDS = {words_json};

function renderCloud() {{
  const canvas = document.getElementById('cloud');
  const box = document.getElementById('wrap');
  const w = Math.max(box.clientWidth, 320);
  const h = Math.max(box.clientHeight, 360);
  canvas.width = w;
  canvas.height = h;

  const counts = WORDS.map(d => d[1]);
  const maxC = Math.max(...counts);
  const minC = Math.min(...counts);
  const logMin = Math.log(Math.max(minC, 1));
  const logMax = Math.log(Math.max(maxC, 2));
  const span = Math.max(logMax - logMin, 1e-6);

  const base = Math.min(w, h) / 780;
  const big = Math.max(26, 88 * base);
  const small = Math.max(10, 15 * base);

  const list = WORDS.map(([word, count]) => {{
    const t = (Math.log(Math.max(count, 1)) - logMin) / span;
    const size = small + (big - small) * Math.pow(t, 1.15);
    return [word, Math.round(size * 10) / 10];
  }});

  WordCloud(canvas, {{
    list: list,
    weightFactor: 1,
    gridSize: Math.max(6, Math.round(8 * base + 4)),
    fontFamily: '"Microsoft YaHei", "PingFang SC", "Noto Sans SC", sans-serif',
    color: 'random-dark',
    backgroundColor: 'transparent',
    rotateRatio: 0,
    minSize: 6,
    drawOutOfBound: false,
    shrinkToFit: true,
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
        f"<li>{w} <span>{c}</span></li>" for w, c in words[:40]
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
