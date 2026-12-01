#!/usr/bin/env python3
"""Layout check: opens every card in headless Chromium (Playwright), waits for fonts,
reports text that overflows the card or overlaps other text, and saves PNG screenshots.

  STATIC=1 OUT=/tmp/static python profile/render.py && python profile/check.py /tmp/static /tmp/shots
"""
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

src = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent / "cards")
shots = Path(sys.argv[2] if len(sys.argv) > 2 else "/tmp/card-shots")
shots.mkdir(parents=True, exist_ok=True)

JS = """() => {
  const svg = document.querySelector('svg'), W = +svg.getAttribute('width'), H = +svg.getAttribute('height');
  const vis = el => { for (let e = el; e && e !== svg; e = e.parentNode) {
      const cs = getComputedStyle(e); if (cs.display === 'none' || +cs.opacity === 0) return false; } return true; };
  const boxes = [...svg.querySelectorAll('text')].filter(vis).map(t => {
      const r = t.getBoundingClientRect(); return {s: t.textContent, x: r.left, y: r.top, w: r.width, h: r.height}; })
      .filter(b => b.w > 0);
  const out = [];
  for (const b of boxes) if (b.x < 2 || b.y < 2 || b.x + b.w > W - 2 || b.y + b.h > H - 2)
      out.push(`OUT OF CARD: "${b.s}" [${b.x|0},${b.y|0},${(b.x+b.w)|0},${(b.y+b.h)|0}]`);
  for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
      const a = boxes[i], b = boxes[j];
      const ox = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
      const oy = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
      if (ox > 2 && oy > Math.min(a.h, b.h) * 0.35 && a.s !== b.s) out.push(`OVERLAP: "${a.s}" x "${b.s}"`);
  }
  return out;
}"""

bad = 0
with sync_playwright() as p:
    br = p.chromium.launch()
    for f in sorted(src.glob("*.svg")):
        txt = f.read_text(encoding="utf-8")
        import re
        w, h = (int(float(v)) for v in re.search(r'width="([\d.]+)" height="([\d.]+)"', txt).groups())
        pg = br.new_page(viewport={"width": w, "height": h})
        pg.set_content(f'<html><body style="margin:0;background:#0D1117">{txt[txt.index("<svg"):]}</body></html>')
        pg.evaluate("document.fonts.ready")
        pg.wait_for_timeout(300)
        issues = pg.evaluate(JS)
        pg.screenshot(path=str(shots / (f.stem + ".png")))
        print(f"{'OK ' if not issues else '!! '} {f.name}")
        for i in issues:
            print("     ", i)
        bad += bool(issues)
        pg.close()
    br.close()
sys.exit(1 if bad else 0)
