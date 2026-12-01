#!/usr/bin/env python3
"""
Profile card generator.

Renders every card of the GitHub profile README as a self-contained animated SVG
into profile/cards/ (and rewrites README.md). Works inside GitHub's image sandbox:
no JavaScript, only an inline <style> (CSS keyframes) plus SMIL, subset WOFF fonts
embedded as data URIs, and simple-icons logos read from profile/icons.json.

  python profile/render.py            # animated cards
  STATIC=1 python profile/render.py   # final frame only, no animation
  OUT=/tmp/cards python profile/render.py

Env: GITHUB_TOKEN (or GH_TOKEN) for the GraphQL API. Without it, or if any request
fails, clearly labelled SAMPLE data is used for the affected cards.
"""
from __future__ import annotations

import base64
import logging
import datetime as dt
import io
import json
import math
import os
import random
import re
import sys
import urllib.request
from pathlib import Path

from fontTools import subset as ftsubset
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFilter

logging.getLogger("fontTools").setLevel(logging.ERROR)
ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
OUT = Path(os.environ.get("OUT", ROOT / "cards"))
FONT_CACHE = ROOT / ".fonts"
STATIC = os.environ.get("STATIC") == "1"
TODAY = dt.date.today()

# ----------------------------------------------------------------------------- palette
BG, BORDER, TEXT, MUTED = "#0F1012", "#26292E", "#F3EEE6", "#A29C94"
TAN, BUT, SAGE, BLUSH = "#FF8A3D", "#FFD45C", "#8FD694", "#FF9EB1"
HEAT = ["#1C1E22", "#2E4429", "#4C7A38", "#8FD694", "#FFD45C", "#FF8A3D"]
INK = "#17120D"
PANEL = "#16181B"
ACCENTS = [TAN, BLUSH, SAGE, BUT]
LANG_COLORS = [TAN, BUT, SAGE, BLUSH, "#E9C9A1", "#9DB4C0", "#C7B8A3"]


# ----------------------------------------------------------------------------- small helpers
def esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def n2(x: float) -> str:
    s = f"{x:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def pct(t: float, total: float) -> str:
    return n2(max(0.0, min(100.0, 100.0 * t / total)))


def fmt(n: int) -> str:
    n = int(n)
    if n >= 1_000_000:
        return n2(round(n / 1e6, 1)) + "M"
    if n >= 10_000:
        return n2(round(n / 1e3, 1)) + "k"
    if n >= 1000:
        return f"{n:,}"
    return str(n)


def hex_rgb(h):
    h = h.lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def rgb_hex(c):
    return "#" + "".join(f"{max(0, min(255, round(v))):02X}" for v in c)


def mix(a, b, t):
    a, b = hex_rgb(a), hex_rgb(b)
    return rgb_hex([a[i] + (b[i] - a[i]) * t for i in range(3)])


def lum(h):
    def ch(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = hex_rgb(h)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def on_light(h):  # brand colour readable on the cream balls / solid cards
    h = "#" + h.lstrip("#")
    return mix(h, "#000000", 0.45) if lum(h) > 0.42 else h


def on_dark(h):  # brand colour readable on charcoal
    h = "#" + h.lstrip("#")
    return mix(h, TEXT, 0.82) if lum(h) < 0.06 else (mix(h, TEXT, 0.35) if lum(h) < 0.14 else h)


def smil(s: str) -> str:
    return "" if STATIC else s


def rm_pair(anim: str, still: str) -> str:
    """SMIL ignores prefers-reduced-motion, so ship a still twin and swap via CSS."""
    if STATIC:
        return still
    return f'<g class="rm-a">{anim}</g><g class="rm-s">{still}</g>'


def rrect(x, y, w, h, tl, tr, br, bl):
    return (f"M{n2(x + tl)} {n2(y)}H{n2(x + w - tr)}Q{n2(x + w)} {n2(y)} {n2(x + w)} {n2(y + tr)}"
            f"V{n2(y + h - br)}Q{n2(x + w)} {n2(y + h)} {n2(x + w - br)} {n2(y + h)}"
            f"H{n2(x + bl)}Q{n2(x)} {n2(y + h)} {n2(x)} {n2(y + h - bl)}V{n2(y + tl)}Q{n2(x)} {n2(y)} {n2(x + tl)} {n2(y)}Z")


def http_get(url, headers=None, data=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "profile-cards/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ----------------------------------------------------------------------------- fonts
FONT_SPECS = {  # key: (fontsource package, weight, css family)
    "b5": ("bricolage-grotesque", 500, "BG5"),
    "b7": ("bricolage-grotesque", 700, "BG7"),
    "b8": ("bricolage-grotesque", 800, "BG8"),
    "m": ("fragment-mono", 400, "FM"),
}
FALLBACKS = {  # only used when the @fontsource download is impossible (offline dev boxes)
    "b5": ["/usr/share/fonts/opentype/inter/Inter-Medium.otf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"],
    "b7": ["/usr/share/fonts/opentype/inter/Inter-Bold.otf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
    "b8": ["/usr/share/fonts/opentype/inter/Inter-ExtraBold.otf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
    "m": ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"],
}


class Font:
    def __init__(self, key, path, real):
        self.key, self.path, self.real = key, path, real
        tt = TTFont(path)
        self.cmap = tt.getBestCmap()
        self.adv = {g: m[0] for g, m in tt["hmtx"].metrics.items()}
        self.upm = tt["head"].unitsPerEm
        self.notdef = self.adv.get(".notdef", self.upm // 2)
        self._cache = {}

    def width(self, s, size, ls=0.0):
        units = sum(self.adv.get(self.cmap.get(ord(ch), ".notdef"), self.notdef) for ch in s)
        return units * size / self.upm + ls * len(s)

    def woff_b64(self, chars: str) -> str:
        chars = "".join(sorted(set(chars)))
        if chars not in self._cache:
            opts = ftsubset.Options()
            opts.flavor = "woff"
            opts.layout_features = []
            opts.name_IDs = [1, 2]
            opts.notdef_outline = True
            opts.hinting = False
            font = TTFont(self.path)
            sub = ftsubset.Subsetter(opts)
            sub.populate(text=chars)
            sub.subset(font)
            buf = io.BytesIO()
            font.flavor = "woff"
            font.save(buf)
            self._cache[chars] = base64.b64encode(buf.getvalue()).decode()
        return self._cache[chars]


def load_fonts():
    FONT_CACHE.mkdir(exist_ok=True)
    fonts = {}
    for key, (pkg, wt, _) in FONT_SPECS.items():
        name = f"{pkg}-latin-{wt}-normal.woff"
        local = FONT_CACHE / name
        if not local.exists():
            for base in ("https://cdn.jsdelivr.net/npm/@fontsource/{p}@5/files/{n}",
                         "https://unpkg.com/@fontsource/{p}@5/files/{n}"):
                try:
                    local.write_bytes(http_get(base.format(p=pkg, n=name)))
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"  font download failed ({base.split('/')[2]}): {e}", file=sys.stderr)
        if local.exists() and local.stat().st_size > 1000:
            fonts[key] = Font(key, str(local), True)
        else:
            path = next((p for p in FALLBACKS[key] if os.path.exists(p)), None)
            if not path:
                sys.exit(f"No font available for {key}; check network access to cdn.jsdelivr.net")
            print(f"  WARNING: using fallback font {path} for {pkg} {wt}", file=sys.stderr)
            fonts[key] = Font(key, path, False)
    return fonts


FONTS: dict[str, Font] = {}
ICONS: dict[str, dict] = {}


# ----------------------------------------------------------------------------- SVG card builder
class Card:
    def __init__(self, name, w, h, title, solid=None, radius=18):
        self.name, self.w, self.h, self.title = name, w, h, title
        self.solid, self.radius = solid, radius
        self.defs, self.css, self.parts = [], [], []
        self.used = {k: set() for k in FONT_SPECS}
        self.n = 0

    def id(self, p="u"):
        self.n += 1
        return f"{p}{self.n}"

    def add(self, *s):
        self.parts.extend(s)

    def kf(self, name, body):
        self.css.append(f"@keyframes {name}{{{body}}}")

    def w_(self, s, f="b7", size=16, ls=0.0):
        return FONTS[f].width(s, size, ls)

    def text(self, x, y, s, f="b7", size=16, fill=TEXT, anchor="start", cls="", attrs="", ls=0.0):
        s = str(s)
        self.used[f].update(s)
        a = f' text-anchor="{anchor}"' if anchor != "start" else ""
        l = f' letter-spacing="{n2(ls)}"' if ls else ""
        c = f" {cls}" if cls else ""
        return (f'<text x="{n2(x)}" y="{n2(y)}" class="f{f}{c}" font-size="{n2(size)}" fill="{fill}"{a}{l}'
                f'{(" " + attrs) if attrs else ""}>{esc(s)}</text>')

    def fit(self, s, f, size, maxw, ls=0.0):
        w = self.w_(s, f, size, ls)
        return size if w <= maxw else size * maxw / w

    def trunc(self, s, f, size, maxw):
        if self.w_(s, f, size) <= maxw:
            return s
        while s and self.w_(s + "…", f, size) > maxw:
            s = s[:-1]
        return s.rstrip() + "…"

    def wrap(self, s, f, size, maxw, max_lines=99):
        words, lines, cur = s.split(), [], ""
        for wd in words:
            t = (cur + " " + wd).strip()
            if self.w_(t, f, size) <= maxw or not cur:
                cur = t
            else:
                lines.append(cur)
                cur = wd
        if cur:
            lines.append(cur)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = self.trunc(lines[-1] + " …", f, size, maxw)
        return lines

    def icon(self, slug, x, y, size, color):
        ic = ICONS.get(slug)
        if not ic:
            return (f'<circle cx="{n2(x + size / 2)}" cy="{n2(y + size / 2)}" r="{n2(size / 2)}" fill="none" '
                    f'stroke="{color}" stroke-width="{n2(size / 10)}"/>')
        return (f'<path transform="translate({n2(x)} {n2(y)}) scale({n2(size / 24)})" '
                f'd="{ic["path"]}" fill="{color}"/>')

    def chip(self, x_right, y, label, fg=MUTED, stroke=BORDER, fill="none"):
        w = self.w_(label, "m", 11, 1) + 20
        return (f'<g><rect x="{n2(x_right - w)}" y="{n2(y)}" width="{n2(w)}" height="22" rx="11" fill="{fill}" '
                f'stroke="{stroke}"/>{self.text(x_right - w / 2, y + 15, label, "m", 11, fg, "middle", ls=1)}</g>')

    def header(self, num, section, title, right="", sample=False):
        self.add(self.text(40, 48, f"{num:02d}", "m", 13, TAN, ls=1.5),
                 self.text(40 + self.w_(f"{num:02d}", "m", 13, 1.5) + 6, 48, f"/ {section.upper()}", "m", 13, MUTED, ls=1.5),
                 self.text(40, 86, title, "b8", 32, TEXT))
        if right:
            self.add(self.text(self.w - 40, 84, right, "m", 13, MUTED, "end"))
        if sample:
            self.add(self.chip(self.w - 40, 32, "SAMPLE DATA", BUT, mix(BUT, BG, .6)))

    def render(self) -> str:
        faces = []
        for k, (_, _, fam) in FONT_SPECS.items():
            chars = "".join(self.used[k])
            if not chars:
                continue
            missing = [ch for ch in set(chars) if ord(ch) not in FONTS[k].cmap and not ch.isspace()]
            if missing:
                print(f"  {self.name}: {fam} lacks {''.join(sorted(missing))!r}", file=sys.stderr)
            b64 = FONTS[k].woff_b64(chars)
            faces.append(f"@font-face{{font-family:'{fam}';src:url(data:font/woff;base64,{b64}) format('woff');"
                         f"font-display:block}}")
        base = [
            "text{font-kerning:none;font-variant-ligatures:none;white-space:pre}",
            ".fb5{font-family:'BG5',sans-serif;font-weight:500}",
            ".fb7{font-family:'BG7',sans-serif;font-weight:700}",
            ".fb8{font-family:'BG8',sans-serif;font-weight:800}",
            ".fm{font-family:'FM',ui-monospace,monospace;font-weight:400}",
            ".fx{transform-box:fill-box;transform-origin:center}",
            ".fxb{transform-box:fill-box;transform-origin:50% 100%}",
            ".rm-s{display:none}",
            "@media (prefers-reduced-motion:reduce){*{animation:none!important}.rm-a{display:none}.rm-s{display:inline}}",
        ]
        if STATIC:
            base.append("*{animation:none!important}")
        style = "".join(faces + base + self.css)
        bg = self.solid or BG
        if self.solid:
            frame = f'<rect width="{self.w}" height="{self.h}" rx="{self.radius}" fill="{bg}"/>'
        else:
            frame = (f'<rect x=".5" y=".5" width="{self.w - 1}" height="{self.h - 1}" rx="{self.radius}" fill="{bg}" '
                     f'stroke="{BORDER}"/><rect x=".5" y=".5" width="{self.w - 1}" height="{self.h - 1}" '
                     f'rx="{self.radius}" fill="url(#cardglow)"/>')
            self.defs.insert(0, '<radialGradient id="cardglow" cx="0" cy="0" r="0.9">'
                                f'<stop offset="0" stop-color="{TAN}" stop-opacity=".07"/>'
                                f'<stop offset="1" stop-color="{TAN}" stop-opacity="0"/></radialGradient>')
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
               f'width="{self.w}" height="{self.h}" viewBox="0 0 {self.w} {self.h}" role="img" '
               f'aria-labelledby="t"><title id="t">{esc(self.title)}</title><style>{style}</style>'
               f'<defs>{"".join(self.defs)}</defs>{frame}{"".join(self.parts)}</svg>')
        bad = re.search(r"&(?!amp;|lt;|gt;|quot;|#)", svg)
        if bad:
            raise ValueError(f"unescaped & in {self.name}: {svg[bad.start() - 40:bad.start() + 40]}")
        return svg

    def save(self):
        OUT.mkdir(parents=True, exist_ok=True)
        p = OUT / f"{self.name}.svg"
        data = self.render()
        if not p.exists() or p.read_text(encoding="utf-8") != data:
            p.write_text(data, encoding="utf-8")
        print(f"  {p.name:<22} {len(data) / 1024:7.1f} KB")


def typewriter(c, x, y, lines, f, size, fill, cur_fill, slot=4.0, type_t=1.5, hold=1.6, del_t=0.5,
               delay=0.25, cursor=True):
    """Discrete SMIL clip widths + a cursor that follows them. Returns (animated, still)."""
    total = slot * len(lines)
    advs = [[c.w_(s[:k], f, size) for k in range(len(s) + 1)] for s in lines]
    cw = c.w_("M", f, size) * 0.55
    top, hgt = y - size * 0.95, size * 1.35
    anim, cur_ev = [], [(0.0, advs[0][0])]
    for i, s in enumerate(lines):
        n = len(s)
        t0 = i * slot + delay
        ev = [(0.0, 0.0)]
        for k in range(1, n + 1):
            ev.append((t0 + type_t * k / n, advs[i][k]))
        if del_t is not None:
            t1 = t0 + type_t + hold
            for k in range(n - 1, -1, -1):
                ev.append((t1 + del_t * (n - k) / n, advs[i][k]))
        cid = c.id("tw")
        kt = ";".join(f"{t / total:.4f}" for t, _ in ev)
        vals = ";".join(n2(v + 0.5) for _, v in ev)
        c.defs.append(f'<clipPath id="{cid}"><rect x="{n2(x)}" y="{n2(top)}" height="{n2(hgt)}" width="0">'
                      f'<animate attributeName="width" dur="{n2(total)}s" repeatCount="indefinite" '
                      f'calcMode="discrete" keyTimes="{kt}" values="{vals}"/></rect></clipPath>')
        anim.append(c.text(x, y, s, f, size, fill, attrs=f'clip-path="url(#{cid})"'))
        cur_ev += ev[1:]
    cur_ev.sort(key=lambda e: e[0])
    still = c.text(x, y, lines[0], f, size, fill)
    if cursor:
        kt = ";".join(f"{t / total:.4f}" for t, _ in cur_ev)
        vals = ";".join(f"{n2(v + 3)} 0" for _, v in cur_ev)
        rect = f'x="{n2(x)}" y="{n2(top + size * 0.12)}" width="{n2(cw)}" height="{n2(size * 1.08)}" rx="1.5" fill="{cur_fill}"'
        anim.append(f'<rect {rect} class="blink"><animateTransform attributeName="transform" type="translate" '
                    f'dur="{n2(total)}s" repeatCount="indefinite" calcMode="discrete" keyTimes="{kt}" values="{vals}"/></rect>')
        still += f'<rect {rect} transform="translate({n2(advs[0][-1] + 3)} 0)"/>'
        c.css.append(".blink{animation:blink 1s steps(1) infinite}")
        c.kf("blink", "0%,100%{opacity:1}50%{opacity:0}")
    return "".join(anim), still


# ----------------------------------------------------------------------------- data
GQL_USER = """query($login:String!){user(login:$login){name login avatarUrl(size:256) createdAt
followers{totalCount} pullRequests{totalCount} issues{totalCount}
repositoriesContributedTo(first:1,contributionTypes:[COMMIT,ISSUE,PULL_REQUEST,REPOSITORY]){totalCount}
pinnedItems(first:4,types:REPOSITORY){nodes{...on Repository{name description url isPrivate stargazerCount
primaryLanguage{name} repositoryTopics(first:8){nodes{topic{name}}}}}}
contributionsCollection{contributionCalendar{totalContributions}}}}"""
GQL_REPOS = """query($login:String!,$after:String){user(login:$login){repositories(ownerAffiliations:OWNER,isFork:false,
first:100,after:$after){totalCount pageInfo{hasNextPage endCursor} nodes{stargazerCount
languages(first:12,orderBy:{field:SIZE,direction:DESC}){edges{size node{name}}}}}}}"""
GQL_YEAR = """query($login:String!,$from:DateTime!,$to:DateTime!){user(login:$login){contributionsCollection(from:$from,to:$to){
totalCommitContributions totalPullRequestReviewContributions restrictedContributionsCount
contributionCalendar{weeks{contributionDays{date contributionCount}}}}}}"""


def gql(token, query, **variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    raw = http_get("https://api.github.com/graphql", {"Authorization": f"bearer {token}",
                                                       "Content-Type": "application/json"}, body)
    d = json.loads(raw)
    if d.get("errors"):
        raise RuntimeError(d["errors"][0].get("message"))
    return d["data"]["user"]


def sample_avatar():
    img = Image.new("RGB", (256, 256), "#2A2420")
    px = img.load()
    for y in range(256):
        for x in range(256):
            t = (x + y) / 512
            px[x, y] = tuple(int(a + (b - a) * t) for a, b in zip((255, 158, 92), (120, 70, 60)))
    d = ImageDraw.Draw(img)
    d.ellipse((78, 48, 178, 158), fill="#F3E2CC")
    d.ellipse((38, 160, 218, 330), fill="#F3E2CC")
    d.ellipse((70, 36, 186, 104), fill="#3B2A22")
    return img.filter(ImageFilter.GaussianBlur(1.2))


def sample_data(cfg):
    rng = random.Random(7)
    start = TODAY - dt.timedelta(days=365 * 4)
    days = {}
    for i in range((TODAY - start).days + 1):
        d = start + dt.timedelta(days=i)
        weekend = d.weekday() >= 5
        burst = 1 + 1.6 * max(0.0, math.sin(i / 19.0)) + (0.8 if i % 97 < 9 else 0)
        active = rng.random() < (0.38 if weekend else 0.82)
        days[d] = int(rng.expovariate(1 / (2.6 * burst))) + 1 if active else 0
    for k in range(12):  # a visible current streak
        days[TODAY - dt.timedelta(days=k)] = max(1, days[TODAY - dt.timedelta(days=k)])
    year = sum(v for d, v in days.items() if (TODAY - d).days < 365)
    return {
        "sample": True, "name": cfg.get("name") or "Ambrish", "login": cfg["username"],
        "created": TODAY.replace(year=TODAY.year - 7), "followers": 148, "stars": 412, "repos": 46,
        "commits": 3180, "prs": 236, "issues": 88, "reviews": 190, "contributed": 31,
        "days": days, "year_total": year,
        "languages": [("TypeScript", 4_200_000), ("JavaScript", 1_500_000), ("CSS", 420_000),
                      ("Python", 300_000), ("Go", 180_000), ("Shell", 90_000), ("HTML", 70_000)],
        "achievements": [("pull-shark", "Pull Shark", 3), ("starstruck", "Starstruck", 2),
                         ("pair-extraordinaire", "Pair Extraordinaire", 2), ("quickdraw", "Quickdraw", 1),
                         ("yolo", "YOLO", 1), ("galaxy-brain", "Galaxy Brain", 2),
                         ("open-sourcerer", "Open Sourcerer", 1)],
        "achievements_sample": True,
        "avatar": sample_avatar(), "pinned": [],
    }


def scrape_achievements(login):
    html = http_get(f"https://github.com/{login}?tab=achievements").decode("utf-8", "replace")
    out, seen = [], set()
    chunks = html.split('alt="Achievement: ')
    for ch in chunks[1:]:
        name = ch.split('"', 1)[0].replace("&amp;", "&").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        tier = 1
        m = re.search(r"achievement-tier-label[^>]*>\s*x(\d)", ch[:2500])
        if m:
            tier = int(m.group(1))
        out.append((re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"), name, tier))
    return out


def fetch_data(cfg):
    login = os.environ.get("PROFILE_USER") or cfg["username"]
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    data = sample_data(cfg)
    if not token:
        print("  no GITHUB_TOKEN: rendering SAMPLE data", file=sys.stderr)
        return data
    try:
        u = gql(token, GQL_USER, login=login)
        created = dt.date.fromisoformat(u["createdAt"][:10])
        stars, repos, langs, after = 0, 0, {}, None
        while True:
            r = gql(token, GQL_REPOS, login=login, after=after)["repositories"]
            repos = r["totalCount"]
            for node in r["nodes"]:
                stars += node["stargazerCount"]
                for e in node["languages"]["edges"]:
                    langs[e["node"]["name"]] = langs.get(e["node"]["name"], 0) + e["size"]
            if not r["pageInfo"]["hasNextPage"]:
                break
            after = r["pageInfo"]["endCursor"]
        days, commits, reviews = {}, 0, 0
        for year in range(created.year, TODAY.year + 1):
            frm = max(dt.date(year, 1, 1), created)
            to = min(dt.date(year, 12, 31), TODAY)
            cc = gql(token, GQL_YEAR, login=login, **{"from": f"{frm}T00:00:00Z", "to": f"{to}T23:59:59Z"})
            cc = cc["contributionsCollection"]
            commits += cc["totalCommitContributions"]
            reviews += cc["totalPullRequestReviewContributions"]
            for w in cc["contributionCalendar"]["weeks"]:
                for dd in w["contributionDays"]:
                    days[dt.date.fromisoformat(dd["date"])] = dd["contributionCount"]
        excl = set(cfg.get("exclude_languages", []))
        data.update({
            "sample": False, "name": cfg.get("name") or u["name"] or u["login"], "login": u["login"],
            "created": created, "followers": u["followers"]["totalCount"], "stars": stars, "repos": repos,
            "commits": commits, "prs": u["pullRequests"]["totalCount"], "issues": u["issues"]["totalCount"],
            "reviews": reviews, "contributed": u["repositoriesContributedTo"]["totalCount"], "days": days,
            "year_total": u["contributionsCollection"]["contributionCalendar"]["totalContributions"],
            "languages": sorted(((k, v) for k, v in langs.items() if k not in excl), key=lambda kv: -kv[1]),
            "pinned": [n for n in u["pinnedItems"]["nodes"] if n],
        })
        try:
            img = Image.open(io.BytesIO(http_get(u["avatarUrl"]))).convert("RGB")
            data["avatar"] = img
        except Exception as e:  # noqa: BLE001
            print(f"  avatar fetch failed ({e}); using sample avatar", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"  GitHub API failed ({e}); rendering SAMPLE data", file=sys.stderr)
        return sample_data(cfg)
    try:
        ach = scrape_achievements(login)
        if ach:
            data["achievements"], data["achievements_sample"] = ach, False
    except Exception as e:  # noqa: BLE001
        print(f"  achievements scrape failed ({e}); using sample badges", file=sys.stderr)
    return data


def calendar_weeks(days):
    """53 Sunday-first weeks ending with the current week; future days are None."""
    start = TODAY - dt.timedelta(days=(TODAY.weekday() + 1) % 7 + 52 * 7)
    weeks = []
    for w in range(53):
        col = []
        for r in range(7):
            d = start + dt.timedelta(days=w * 7 + r)
            col.append((d, days.get(d, 0)) if d <= TODAY else None)
        weeks.append(col)
    return weeks


def thresholds(values, n=5):
    nz = sorted(v for v in values if v > 0)
    if not nz:
        return [1] * (n - 1)
    return [nz[min(len(nz) - 1, int(len(nz) * q / n))] for q in range(1, n)]


def heat(v, th):
    if v <= 0:
        return HEAT[0]
    lvl = 1 + sum(v > t for t in th)
    return HEAT[min(lvl, 5)]


def streaks(days):
    ds = sorted(days)
    if not ds:
        return (0, None, None), (0, None, None)
    longest = (0, None, None)
    run, run_start = 0, None
    for d in ds:
        if days[d] > 0:
            if run == 0:
                run_start = d
            run += 1
            if run > longest[0]:
                longest = (run, run_start, d)
        else:
            run = 0
    d = TODAY if days.get(TODAY, 0) > 0 else TODAY - dt.timedelta(days=1)
    end, cur = d, 0
    while days.get(d, 0) > 0:
        cur += 1
        d -= dt.timedelta(days=1)
    cur_t = (cur, d + dt.timedelta(days=1) if cur else None, end if cur else None)
    return cur_t, longest


def rank_of(d):
    def exp_cdf(x):
        return 1 - 2 ** -x

    def ln_cdf(x):
        return x / (1 + x)
    w = {"c": 2, "p": 3, "i": 1, "r": 1, "s": 4, "f": 1}
    score = (w["c"] * exp_cdf(d["commits"] / 250) + w["p"] * exp_cdf(d["prs"] / 50) +
             w["i"] * exp_cdf(d["issues"] / 25) + w["r"] * exp_cdf(d["reviews"] / 2) +
             w["s"] * ln_cdf(d["stars"] / 50) + w["f"] * ln_cdf(d["followers"] / 10))
    top = 100 * (1 - score / sum(w.values()))
    for t, lvl in [(1, "S"), (12.5, "A+"), (25, "A"), (37.5, "A-"), (50, "B+")]:
        if top <= t:
            return lvl, top
    return "B", top


# ============================================================================= CARDS
def jpeg_b64(img, size, q=84):
    im = img.copy()
    w, h = im.size
    s = min(w, h)
    im = im.crop(((w - s) // 2, (h - s) // 2, (w + s) // 2, (h + s) // 2)).resize((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
    return base64.b64encode(buf.getvalue()).decode()


def card_header(d, cfg):
    W, H = 1280, 540
    c = Card("header", W, H, f"{d['name']} (@{d['login']}) on GitHub")
    CX, CY, R = 290, 270, 120
    rng = random.Random(d["login"])
    photo = jpeg_b64(d["avatar"], 240)
    weeks = calendar_weeks(d["days"])
    weekly = [sum(x[1] for x in w if x) for w in weeks][-52:]
    th = thresholds(weekly)
    mx = max(weekly) or 1

    c.defs += [
        f'<clipPath id="avc"><circle cx="{CX}" cy="{CY}" r="{R}"/></clipPath>',
        f'<linearGradient id="ring" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{TAN}"/>'
        f'<stop offset=".5" stop-color="{BUT}"/><stop offset="1" stop-color="{SAGE}"/></linearGradient>',
        '<linearGradient id="scan" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff" stop-opacity="0"/>'
        '<stop offset=".5" stop-color="#FFF6E0" stop-opacity=".55"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>',
    ]
    # orbit track
    c.add(f'<circle cx="{CX}" cy="{CY}" r="212" fill="none" stroke="#3A3E45" stroke-width="1.5" stroke-dasharray="2 7"/>')
    # contribution halo
    halo = []
    for i, v in enumerate(weekly):
        ang = i * 360 / 52
        ln = 6 + 34 * (v / mx) ** 0.7
        halo.append(f'<g transform="rotate({n2(ang)} {CX} {CY})"><rect class="hb fxb" x="{CX - 3.5}" y="{n2(CY - 146 - ln)}" '
                    f'width="7" height="{n2(ln)}" rx="3.5" fill="{heat(v, th)}" style="animation-delay:{n2(i * 0.03)}s"/></g>')
    c.add("<g>" + "".join(halo) + "</g>")
    c.css.append(".hb{animation:hb 14s cubic-bezier(.3,.7,.2,1) infinite both}")
    c.kf("hb", "0%{transform:scaleY(0)}9%,86%{transform:scaleY(1)}94%,100%{transform:scaleY(0)}")
    # spinning gradient ring
    c.add(f'<g class="fx spin8"><circle cx="{CX}" cy="{CY}" r="133" fill="none" stroke="url(#ring)" stroke-width="6" '
          f'stroke-dasharray="560 40 120 116" stroke-linecap="round"/></g>')
    c.css.append(".spin8{animation:spin 9s linear infinite}")
    c.kf("spin", "to{transform:rotate(360deg)}")
    # mosaic tiles
    small = d["avatar"].copy()
    s = min(small.size)
    small = small.crop(((small.size[0] - s) // 2, (small.size[1] - s) // 2,
                        (small.size[0] + s) // 2, (small.size[1] + s) // 2)).resize((24, 24), Image.BOX)
    px = small.load()
    tiles = []
    for j in range(24):
        for i in range(24):
            tx, ty = CX - R + 10 * i + 5, CY - R + 10 * j + 5
            dist = math.hypot(tx - CX, ty - CY)
            if dist > R - 3:
                continue
            ang = math.atan2(ty - CY, tx - CX) + rng.uniform(-0.7, 0.7)
            mag = rng.uniform(150, 330)
            sty = (f"--dx:{n2(math.cos(ang) * mag)}px;--dy:{n2(math.sin(ang) * mag)}px;"
                   f"--r:{int(rng.uniform(-220, 220))}deg;animation-delay:{n2(rng.uniform(0, .9) + dist / R * .35)}s")
            tiles.append(f'<rect class="tl" x="{n2(tx - 4.5)}" y="{n2(ty - 4.5)}" width="9" height="9" rx="2" '
                         f'fill="{rgb_hex(px[i, j])}" style="{sty}"/>')
    c.add("<g>" + "".join(tiles) + "</g>")
    c.css.append(".tl{transform-box:fill-box;transform-origin:center;animation:tile 14s cubic-bezier(.2,.75,.25,1) infinite both}")
    scattered = "transform:translate(var(--dx),var(--dy)) rotate(var(--r)) scale(.2);opacity:0"
    c.kf("tile", f"0%{{{scattered}}}20%,80%{{transform:translate(0,0) rotate(0) scale(1);opacity:1}}94%,100%{{{scattered}}}")
    # real photo + scan sweep
    c.add(f'<image class="ph" href="data:image/jpeg;base64,{photo}" x="{CX - R}" y="{CY - R}" width="{2 * R}" '
          f'height="{2 * R}" clip-path="url(#avc)" preserveAspectRatio="xMidYMid slice"/>')
    c.css.append(".ph{animation:ph 14s ease-in-out infinite both}")
    c.kf("ph", "0%,31%{opacity:0}40%,75%{opacity:1}81%,100%{opacity:0}")
    c.add(f'<g clip-path="url(#avc)"><g class="scan" opacity="0"><rect x="{CX - R}" y="{CY - R - 40}" width="{2 * R}" '
          f'height="80" fill="url(#scan)"/><rect x="{CX - R}" y="{CY - R - 1}" width="{2 * R}" height="2" fill="{BUT}" opacity=".8"/></g></g>')
    c.css.append(".scan{animation:scan 14s linear infinite both}")
    c.kf("scan", f"0%,44%{{transform:translateY(-30px);opacity:0}}45%{{opacity:1}}"
                 f"58%{{transform:translateY({2 * R + 30}px);opacity:1}}59%,100%{{transform:translateY({2 * R + 30}px);opacity:0}}")
    # status bubble
    sx, sy = CX + 86, CY + 86
    c.add(f'<circle class="fx pulse" cx="{sx}" cy="{sy}" r="18" fill="none" stroke="{BUT}" stroke-width="2"/>'
          f'<circle cx="{sx}" cy="{sy}" r="18" fill="#17191C" stroke="{BUT}" stroke-width="2"/>'
          f'<path d="M{sx + 2} {sy - 11}L{sx - 7} {sy + 2}H{sx - 1}L{sx - 3} {sy + 11}L{sx + 7} {sy - 2}H{sx + 1}Z" fill="{BUT}"/>')
    c.css.append(".pulse{animation:pulse 2.4s ease-out infinite}")
    c.kf("pulse", "0%{transform:scale(1);opacity:.9}100%{transform:scale(1.9);opacity:0}")
    # orbiting logos
    orb = []
    for k, slug in enumerate(cfg["orbit"][:8]):
        a = math.radians(k * 45 - 90)
        ox, oy = CX + 212 * math.cos(a), CY + 212 * math.sin(a)
        colr = on_dark(ICONS.get(slug, {}).get("hex", "F3EEE6"))
        orb.append(f'<g class="cr"><circle cx="{n2(ox)}" cy="{n2(oy)}" r="21" fill="#17191C" stroke="{BORDER}" stroke-width="1.5"/>'
                   f'{c.icon(slug, ox - 11, oy - 11, 22, colr)}</g>')
    c.add(f'<g class="orb">{"".join(orb)}</g>')
    c.css.append(f".orb{{transform-box:view-box;transform-origin:{CX}px {CY}px;animation:spin 48s linear infinite}}"
                 ".cr{transform-box:fill-box;transform-origin:center;animation:spin 48s linear infinite reverse}")

    # ---- right column
    X = 580
    c.add('<g class="fu" style="animation-delay:.1s">',
          c.text(X, 108, "~/github", "m", 20, SAGE),
          c.text(X + c.w_("~/github ", "m", 20), 108, "$", "m", 20, MUTED),
          c.text(X + c.w_("~/github $ ", "m", 20), 108, "whoami", "m", 20, TEXT), "</g>")
    size = c.fit(d["name"], "b8", 70, W - 40 - X)
    c.add(f'<g class="fu" style="animation-delay:.25s">{c.text(X - 3, 184, d["name"], "b8", size, TEXT)}</g>')
    c.add(f'<g class="fu" style="animation-delay:.4s">{c.text(X, 236, ">", "m", 24, TAN)}')
    roles = [c.trunc(r, "m", 24, W - 70 - X - 30) for r in cfg["roles"][:4]]
    a, s_ = typewriter(c, X + c.w_("> ", "m", 24), 236, roles, "m", 24, TEXT, TAN)
    c.add(rm_pair(a, s_), "</g>")
    # info lines with drawn icons
    pin = (lambda x, y: f'<path d="M{x + 9} {y + 20}C{x + 3} {y + 13} {x + 2} {y + 10} {x + 2} {y + 7.5}A7 7 0 0 1 {x + 16} {y + 7.5}'
                        f'C{x + 16} {y + 10} {x + 15} {y + 13} {x + 9} {y + 20}Z" fill="none" stroke="{TAN}" stroke-width="2" '
                        f'stroke-linejoin="round"/><circle cx="{x + 9}" cy="{y + 7.5}" r="2.6" fill="{TAN}"/>')
    cap = (lambda x, y: f'<path d="M{x} {y + 7}L{x + 10} {y + 2}L{x + 20} {y + 7}L{x + 10} {y + 12}Z" fill="{BUT}"/>'
                        f'<path d="M{x + 4} {y + 9.5}V{y + 15}C{x + 7} {y + 18} {x + 13} {y + 18} {x + 16} {y + 15}V{y + 9.5}" '
                        f'fill="none" stroke="{BUT}" stroke-width="2"/><path d="M{x + 19} {y + 7}V{y + 14}" stroke="{BUT}" stroke-width="1.6"/>')
    book = (lambda x, y: f'<path d="M{x + 10} {y + 5}C{x + 7} {y + 3} {x + 4} {y + 3} {x + 1} {y + 4}V{y + 17}C{x + 4} {y + 16} '
                         f'{x + 7} {y + 16} {x + 10} {y + 18}C{x + 13} {y + 16} {x + 16} {y + 16} {x + 19} {y + 17}V{y + 4}'
                         f'C{x + 16} {y + 3} {x + 13} {y + 3} {x + 10} {y + 5}ZM{x + 10} {y + 5}V{y + 18}" fill="none" '
                         f'stroke="{SAGE}" stroke-width="2" stroke-linejoin="round"/>')
    info = [(pin, [(cfg["location"], TEXT)])]
    if cfg.get("college"):
        info.append((cap, [(cfg["college"], TEXT)] +
                     ([("  ·  " + cfg["college_years"], MUTED)] if cfg.get("college_years") else [])))
    info.append((book, [("Learning  ", MUTED), (cfg["learning"], TEXT)]))
    for k, (ic, segs) in enumerate(info):
        y = 292 + k * 36
        xx = X + 32
        row = [ic(X, y - 17)]
        for txt, col in segs:
            txt = c.trunc(txt, "b5", 19, W - 40 - xx)
            row.append(c.text(xx, y, txt, "b5", 19, col))
            xx += c.w_(txt, "b5", 19)
        c.add(f'<g class="fu" style="animation-delay:{n2(.55 + k * .12)}s">{"".join(row)}</g>')
    c.add(f'<rect x="{X}" y="400" width="{W - 40 - X}" height="1" fill="{BORDER}"/>')
    stats = [(fmt(d["followers"]), "FOLLOWERS", TAN), (fmt(d["stars"]), "STARS EARNED", BUT),
             (fmt(d["repos"]), "PUBLIC REPOS", SAGE), (fmt(d["year_total"]), "CONTRIBS / YEAR", BLUSH)]
    colw = (W - 40 - X) / 4
    for k, (v, lab, col) in enumerate(stats):
        x = X + k * colw
        c.add(f'<g class="fu" style="animation-delay:{n2(.95 + k * .1)}s">'
              f'{c.text(x, 456, v, "b8", 40, col)}{c.text(x + 1, 482, lab, "m", 12, MUTED, ls=1)}</g>')
    c.css.append(".fu{animation:fu .9s cubic-bezier(.2,.75,.25,1) both}")
    c.kf("fu", "from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}")
    if d["sample"]:
        c.add(c.chip(W - 40, 32, "SAMPLE DATA", BUT, mix(BUT, BG, .6)))
    return c


def card_about(d, cfg):
    W = 1280
    c = Card("about", W, 100, f"About {d['name']}")
    photo = jpeg_b64(d["avatar"], 112)
    c.defs.append('<clipPath id="mini"><circle cx="66" cy="56" r="26"/></clipPath>')
    pad_x, pad_y, lh, size, maxw = 22, 15, 27, 19, 620
    bubbles, y = [], 136
    for q, a in cfg["about"][:4]:
        for side, txt in (("l", q), ("r", a)):
            lines = c.wrap(txt, "b5", size, maxw)
            bw = max(c.w_(ln, "b5", size) for ln in lines) + 2 * pad_x
            bh = len(lines) * lh + 2 * pad_y - 6
            bubbles.append((side, lines, bw, bh, y))
            y += bh + 14
    H = y + 92
    c.h = H
    c.add(f'<rect x="1" y="1" width="{W - 2}" height="100" rx="17" fill="{PANEL}"/>'
          f'<rect x="1" y="60" width="{W - 2}" height="41" fill="{PANEL}"/>'
          f'<rect x="0" y="101" width="{W}" height="1" fill="{BORDER}"/>'
          f'<image href="data:image/jpeg;base64,{photo}" x="40" y="30" width="52" height="52" clip-path="url(#mini)"/>'
          f'<circle cx="86" cy="76" r="7" fill="{SAGE}" stroke="{PANEL}" stroke-width="3"/>'
          f'<circle class="fx pulse" cx="86" cy="76" r="7" fill="none" stroke="{SAGE}" stroke-width="2"/>')
    c.css.append(".pulse{animation:pulse 2.4s ease-out infinite}")
    c.kf("pulse", "0%{transform:scale(1);opacity:.9}100%{transform:scale(2.1);opacity:0}")
    c.add(c.text(108, 52, d["name"], "b7", 22, TEXT),
          c.text(108 + c.w_(d["name"], "b7", 22) + 10, 52, f"@{d['login']}", "m", 13, MUTED),
          c.text(108, 76, "online · usually replies in a commit", "m", 13, SAGE))
    c.add(c.text(W - 40, 48, "02 / ABOUT", "m", 13, MUTED, "end", ls=1.5))
    for k in range(3):
        c.add(f'<circle cx="{W - 48 - k * 12}" cy="70" r="2.6" fill="{MUTED}"/>')
    T = 22.0
    for k, (side, lines, bw, bh, by) in enumerate(bubbles):
        t_ind = 0.6 + k * 2.1
        t_show = t_ind + 1.0
        x = 40 if side == "l" else W - 40 - bw
        fill, fg, stroke = ("#1E2024", TEXT, BORDER) if side == "l" else (TAN, INK, TAN)
        shape = rrect(x, by, bw, bh, 20, 20, 20, 6) if side == "l" else rrect(x, by, bw, bh, 20, 20, 6, 20)
        txt = "".join(c.text(x + pad_x, by + pad_y + 18 + i * lh, ln, "b5", size, fg) for i, ln in enumerate(lines))
        org = "0% 100%" if side == "l" else "100% 100%"
        c.add(f'<g class="bb{k}" style="transform-box:fill-box;transform-origin:{org}">'
              f'<path d="{shape}" fill="{fill}" stroke="{stroke}"/>{txt}</g>')
        c.css.append(f".bb{k}{{animation:bb{k} {n2(T)}s cubic-bezier(.2,.8,.25,1.15) infinite both}}")
        c.kf(f"bb{k}", f"0%,{pct(t_show, T)}%{{opacity:0;transform:translateY(12px) scale(.92)}}"
                       f"{pct(t_show + .35, T)}%,92%{{opacity:1;transform:none}}96%,100%{{opacity:0;transform:none}}")
        ix = x if side == "l" else W - 40 - 76
        dots = "".join(f'<circle class="dot" cx="{ix + 22 + i * 16}" cy="{by + 20}" r="4.5" fill="{MUTED if side == "l" else INK}" '
                       f'style="animation-delay:{n2(i * .15)}s"/>' for i in range(3))
        ifill = "#1E2024" if side == "l" else TAN
        c.add(f'<g class="ti{k}" opacity="0"><rect x="{ix}" y="{by}" width="76" height="40" rx="20" fill="{ifill}" '
              f'stroke="{BORDER if side == "l" else TAN}"/>{dots}</g>')
        c.css.append(f".ti{k}{{animation:ti{k} {n2(T)}s linear infinite both}}")
        c.kf(f"ti{k}", f"0%,{pct(t_ind, T)}%{{opacity:0}}{pct(t_ind + .15, T)}%,{pct(t_show - .05, T)}%{{opacity:1}}"
                       f"{pct(t_show, T)}%,100%{{opacity:0}}")
    c.css.append(".dot{transform-box:fill-box;animation:dot 1s ease-in-out infinite}")
    c.kf("dot", "0%,60%,100%{transform:translateY(0)}30%{transform:translateY(-6px)}")
    iy = H - 70
    c.add(f'<rect x="40" y="{iy}" width="{W - 140}" height="44" rx="22" fill="{PANEL}" stroke="{BORDER}"/>',
          c.text(64, iy + 28, "Message", "b5", 17, MUTED),
          f'<circle cx="{W - 62}" cy="{iy + 22}" r="22" fill="{TAN}"/>'
          f'<path d="M{W - 72} {iy + 22}H{W - 52}M{W - 60} {iy + 14}L{W - 52} {iy + 22}L{W - 60} {iy + 30}" fill="none" '
          f'stroke="{INK}" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>')
    return c


def card_stack(d, cfg):
    W, H = 1280, 450
    c = Card("stack", W, H, "Tech stack")
    rings = cfg["stack"][:3]
    total = sum(len(r["items"]) for r in rings)
    c.header(3, "stack", "Tech Stack", f"{total} tools · 3 orbits")
    br = 21
    c.defs += [
        '<radialGradient id="ballg" cx=".36" cy=".3" r=".78"><stop offset="0" stop-color="#FFFFFF"/>'
        '<stop offset=".35" stop-color="#F3EEE6"/><stop offset=".75" stop-color="#D6CCBD"/><stop offset="1" stop-color="#B7AD9E"/></radialGradient>',
        '<radialGradient id="rim" cx=".5" cy=".5" r=".5"><stop offset=".72" stop-color="#5A4A38" stop-opacity="0"/>'
        '<stop offset="1" stop-color="#5A4A38" stop-opacity=".38"/></radialGradient>',
        '<radialGradient id="shd" cx=".5" cy=".5" r=".5"><stop offset="0" stop-color="#000" stop-opacity=".55"/>'
        '<stop offset="1" stop-color="#000" stop-opacity="0"/></radialGradient>',
        f'<g id="ball"><ellipse cx="2" cy="{br + 7}" rx="{br * .9}" ry="6" fill="url(#shd)"/>'
        f'<circle r="{br}" fill="url(#ballg)"/><circle r="{br}" fill="url(#rim)"/>'
        f'<ellipse cx="{-br * .34}" cy="{-br * .46}" rx="{br * .36}" ry="{br * .2}" fill="#fff" opacity=".85" '
        f'transform="rotate(-28 {-br * .34} {-br * .46})"/></g>',
    ]
    for ring in rings:
        for slug in ring["items"]:
            if f'id="i-{slug}"' not in "".join(c.defs):
                col = on_light(ICONS.get(slug, {}).get("hex", "333333"))
                c.defs.append(f'<g id="i-{slug}"><use href="#ball"/>{c.icon(slug, -11, -11, 22, col)}</g>')
    cxs, cy, rx, ry = [222, 640, 1058], 302, 168, 68
    N = 40
    for ri, ring in enumerate(rings):
        cx, T, dirn, tilt = cxs[ri], [30, 26, 30][ri], (1 if ri % 2 == 0 else -1), [-6, 5, -6][ri]
        col = ring.get("color", ACCENTS[ri])
        tw_ = c.w_(ring["title"], "m", 13, 2)
        c.add(f'<circle cx="{n2(cx - tw_ / 2 - 12)}" cy="152" r="4" fill="{col}"/>',
              c.text(cx + 6, 157, ring["title"], "m", 13, col, "middle", ls=2))
        bk, fr = c.id("bk"), c.id("fr")
        c.defs += [f'<clipPath id="{bk}"><rect x="{cx - 260}" y="{cy - 220}" width="520" height="220"/></clipPath>',
                   f'<clipPath id="{fr}"><rect x="{cx - 260}" y="{cy}" width="520" height="220"/></clipPath>',
                   f'<radialGradient id="cg{ri}" cx=".5" cy=".5" r=".5"><stop offset="0" stop-color="{col}" stop-opacity=".28"/>'
                   f'<stop offset="1" stop-color="{col}" stop-opacity="0"/></radialGradient>']
        items = ring["items"][:12]
        anim_b, anim_f, still_b, still_f = [], [], [], []
        for j, slug in enumerate(items):
            th0 = 2 * math.pi * j / len(items)
            ths = [th0 + dirn * 2 * math.pi * k / N for k in range(N + 1)]
            sc = lambda t: 0.74 + 0.36 * (math.sin(t) + 1) / 2  # noqa: E731
            op = lambda t: 0.42 + 0.58 * (math.sin(t) + 1) / 2  # noqa: E731
            tr = ";".join(f"{cx + rx * math.cos(t):.1f} {cy + ry * math.sin(t):.1f}" for t in ths)
            scs = ";".join(f"{sc(t):.3f}" for t in ths)
            ops = ";".join(f"{op(t):.2f}" for t in ths)
            a = (f'<g><animateTransform attributeName="transform" type="translate" values="{tr}" dur="{T}s" '
                 f'repeatCount="indefinite"/><g><animateTransform attributeName="transform" type="scale" values="{scs}" '
                 f'dur="{T}s" repeatCount="indefinite"/><animate attributeName="opacity" values="{ops}" dur="{T}s" '
                 f'repeatCount="indefinite"/><use href="#i-{slug}"/></g></g>')
            s_ = (f'<g transform="translate({cx + rx * math.cos(th0):.1f} {cy + ry * math.sin(th0):.1f}) '
                  f'scale({sc(th0):.3f})" opacity="{op(th0):.2f}"><use href="#i-{slug}"/></g>')
            anim_b.append(a)
            anim_f.append(a)
            (still_f if math.sin(th0) >= 0 else still_b).append(s_)
        arc = lambda sweep_front: (f'M{cx - rx} {cy}A{rx} {ry} 0 0 {0 if sweep_front else 1} {cx + rx} {cy}')  # noqa: E731
        plate = (f'<ellipse cx="{cx}" cy="{cy}" rx="{rx + 30}" ry="{ry + 14}" fill="url(#cg{ri})"/>'
                 f'<ellipse cx="{cx}" cy="{cy}" rx="44" ry="15" fill="{mix(col, BG, .55)}" stroke="{col}" stroke-opacity=".6"/>'
                 f'<ellipse cx="{cx}" cy="{cy - 3}" rx="26" ry="8" fill="{col}" opacity=".55"/>')
        back = f'<path d="{arc(False)}" fill="none" stroke="{col}" stroke-opacity=".35" stroke-width="1.5" stroke-dasharray="3 6"/>'
        front = f'<path d="{arc(True)}" fill="none" stroke="{col}" stroke-opacity=".75" stroke-width="2"/>'
        anim = (f'{back}<g clip-path="url(#{bk})">{"".join(anim_b)}</g>{plate}{front}'
                f'<g clip-path="url(#{fr})">{"".join(anim_f)}</g>')
        still = f'{back}{"".join(still_b)}{plate}{front}{"".join(still_f)}'
        c.add(f'<g transform="rotate({tilt} {cx} {cy})">{rm_pair(anim, still)}</g>')
    return c


def iso_bar(x, floor, w, h, dx, dy, col):
    top, side = mix(col, "#FFFFFF", .28), mix(col, "#000000", .32)
    return (f'<rect x="{n2(x)}" y="{n2(floor - h)}" width="{w}" height="{n2(h)}" fill="{col}"/>'
            f'<path d="M{n2(x + w)} {n2(floor - h)}l{dx} {dy}V{n2(floor + dy)}L{n2(x + w)} {n2(floor)}Z" fill="{side}"/>'
            f'<path d="M{n2(x)} {n2(floor - h)}l{dx} {dy}h{w}l{-dx} {-dy}Z" fill="{top}"/>')


def card_stats(d, cfg):
    W, H = 630, 400
    c = Card("stats", W, H, "GitHub stats")
    c.header(4, "stats", "GitHub Stats", sample=d["sample"])
    metrics = [("COMMITS", d["commits"], TAN), ("PRS", d["prs"], BUT), ("ISSUES", d["issues"], SAGE),
               ("STARS", d["stars"], BLUSH), ("CONTRIB", d["contributed"], "#E9C9A1")]
    FY, w, dx, dy, gap, x0 = 318, 38, 18, -10, 72, 44
    mx = max(v for _, v, _ in metrics) or 1
    # floor
    fx0, fx1 = x0 - 20, x0 + 4 * gap + w + 28
    c.add(f'<path d="M{fx0} {FY + 8}L{fx1} {FY + 8}L{fx1 + 3 * dx} {FY + 8 + 3 * dy}L{fx0 + 3 * dx} {FY + 8 + 3 * dy}Z" '
          f'fill="#15171A" stroke="{BORDER}"/>')
    for k in range(1, 3):
        c.add(f'<path d="M{fx0 + k * dx} {FY + 8 + k * dy}H{fx1 + k * dx}" stroke="{BORDER}"/>')
    for i, (lab, v, col) in enumerate(metrics):
        h = 18 + 150 * math.log10(v + 1) / math.log10(mx + 1)
        x = x0 + i * gap
        c.add(f'<g class="bar fxb" style="animation-delay:{n2(.15 + i * .12)}s">{iso_bar(x, FY, w, h, dx, dy, col)}</g>')
        c.add(f'<g class="pop" style="animation-delay:{n2(1 + i * .12)}s">'
              f'{c.text(x + w / 2 + dx / 2, FY - h + dy - 10, fmt(v), "b8", 18, TEXT, "middle")}</g>')
        c.add(c.text(x + w / 2 + 4, FY + 34, lab, "m", 11, MUTED, "middle", ls=.5))
    c.css.append(".bar{animation:grow 1.3s cubic-bezier(.2,.8,.25,1.1) both}.pop{animation:pop .5s cubic-bezier(.2,.8,.3,1.4) both}")
    c.kf("grow", "from{transform:scaleY(0)}to{transform:scaleY(1)}")
    c.kf("pop", "from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}")
    # rank coin
    lvl, top = rank_of(d)
    CX, CY, R = 520, 214, 66
    c.defs.append(f'<radialGradient id="gold" cx=".38" cy=".32" r=".8"><stop offset="0" stop-color="#FFF3C4"/>'
                  f'<stop offset=".45" stop-color="{BUT}"/><stop offset="1" stop-color="#B9811F"/></radialGradient>')
    c.add(f'<ellipse cx="{CX}" cy="{CY + R + 22}" rx="{R * .8}" ry="8" fill="#000" opacity=".45"/>')
    c.add(f'<g class="fx cr"><circle cx="{CX}" cy="{CY}" r="{R}" fill="#9A6A18"/></g>')
    face_ring = f'<circle cx="{CX}" cy="{CY}" r="{R - 4}" fill="url(#gold)"/><circle cx="{CX}" cy="{CY}" r="{R - 13}" fill="none" stroke="#B9811F" stroke-width="2" opacity=".7"/>'
    rsz = 52 if len(lvl) == 1 else 44
    front = (face_ring + c.text(CX, CY + rsz * .36 + 1.5, lvl, "b8", rsz, "#FFF6D8", "middle") +
             c.text(CX, CY + rsz * .36, lvl, "b8", rsz, "#6B470C", "middle"))
    back = (face_ring + c.text(CX, CY - 8, "TOP", "m", 12, "#6B470C", "middle", ls=2) +
            c.text(CX, CY + 22, f"{n2(round(top, 1))}%", "b8", 26, "#6B470C", "middle"))
    c.add(f'<g class="fx cf">{front}</g><g class="fx cb" style="transform:scaleX(0)">{back}</g>')
    c.add(f'<path class="tw" d="M{CX + 40} {CY - 52}l3 8 8 3-8 3-3 8-3-8-8-3 8-3z" fill="#FFF6D8"/>')
    c.css.append(".cf{animation:cf 6s ease-in-out infinite}.cb{animation:cb 6s ease-in-out infinite}"
                 ".cr{animation:cr 6s ease-in-out infinite}.tw{transform-box:fill-box;transform-origin:center;animation:tw 3s ease-in-out infinite}")
    c.kf("cf", "0%,64%{transform:scaleX(1)}72%,92%{transform:scaleX(0)}100%{transform:scaleX(1)}")
    c.kf("cb", "0%,72%{transform:scaleX(0)}80%,84%{transform:scaleX(1)}92%,100%{transform:scaleX(0)}")
    c.kf("cr", "0%,64%{transform:scaleX(1)}72%{transform:scaleX(.14)}80%,84%{transform:scaleX(1)}92%{transform:scaleX(.14)}100%{transform:scaleX(1)}")
    c.kf("tw", "0%,100%{transform:scale(.4);opacity:.2}50%{transform:scale(1);opacity:1}")
    c.add(c.text(CX, 334, "GITHUB RANK", "m", 11, MUTED, "middle", ls=1.5),
          c.text(CX, 358, f"top {n2(round(top, 1))}% of devs", "b7", 15, TEXT, "middle"))
    return c


def card_languages(d, cfg):
    W, H = 630, 400
    c = Card("languages", W, H, "Most used languages")
    langs = d["languages"][:6]
    total = sum(v for _, v in d["languages"]) or 1
    rest = total - sum(v for _, v in langs)
    items = [(n, v / total, LANG_COLORS[i % len(LANG_COLORS)]) for i, (n, v) in enumerate(langs)]
    if rest / total > 0.005 and len(items) == 6:
        items[-1] = ("Other", (rest + langs[-1][1]) / total, "#6B655E")
    c.header(4, "languages", "Most Used Languages", sample=d["sample"])
    CX, CY, RX, RY, IX, IY, DEP = 168, 232, 126, 74, 62, 36, 24

    def pt(rx, ry, t, dy=0):
        return f"{CX + rx * math.cos(t):.1f} {CY + ry * math.sin(t) + dy:.1f}"

    def arcpts(rx, ry, a, b, dy=0):
        n = max(2, int(abs(b - a) / math.radians(3)))
        return [pt(rx, ry, a + (b - a) * k / n, dy) for k in range(n + 1)]

    groups, a = [], -math.pi / 2 + 0.3
    for i, (name, frac, col) in enumerate(items):
        b = a + 2 * math.pi * frac
        walls = []
        for lo, hi in ((0, math.pi), (2 * math.pi, 3 * math.pi)):  # outer front wall
            s, e = max(a, lo), min(b, hi)
            if e > s:
                top, bot = arcpts(RX, RY, s, e), arcpts(RX, RY, s, e, DEP)
                walls.append(f'<path d="M{" L".join(top)} L{" L".join(reversed(bot))}Z" fill="{mix(col, "#000", .42)}"/>')
        for lo, hi in ((-math.pi, 0), (math.pi, 2 * math.pi), (3 * math.pi, 4 * math.pi)):  # inner back wall
            s, e = max(a, lo), min(b, hi)
            if e > s:
                top, bot = arcpts(IX, IY, s, e), arcpts(IX, IY, s, e, DEP)
                walls.append(f'<path d="M{" L".join(top)} L{" L".join(reversed(bot))}Z" fill="{mix(col, "#000", .55)}"/>')
        face = f'<path d="M{" L".join(arcpts(RX, RY, a, b) + arcpts(IX, IY, b, a))}Z" fill="{col}" stroke="{BG}" stroke-width="1.5" stroke-linejoin="round"/>'
        groups.append((i, "".join(walls) + face))
        a = b
    order = [g for g in groups if g[0] != 0] + [g for g in groups if g[0] == 0]
    for i, body in order:
        inner = f'<g class="lift">{body}</g>' if i == 0 else body
        c.add(f'<g class="sl" style="animation-delay:{n2(.2 + i * .15)}s">{inner}</g>')
    c.css.append(".sl{animation:drop .8s cubic-bezier(.2,.8,.3,1.25) both}.lift{animation:lift 5s ease-in-out 2.4s infinite}")
    c.kf("drop", "from{opacity:0;transform:translateY(-60px)}to{opacity:1;transform:none}")
    c.kf("lift", "0%,55%,100%{transform:translateY(0)}68%,86%{transform:translateY(-12px)}")
    if items:
        c.add(c.text(CX, CY + 12, f"{round(items[0][1] * 100)}%", "b8", 22, TEXT, "middle"))
    # legend
    lx, ly = 348, 132
    for i, (name, frac, col) in enumerate(items):
        y = ly + i * 40
        p = f"{frac * 100:.1f}%"
        c.add(f'<rect x="{lx}" y="{y - 11}" width="12" height="12" rx="3" fill="{col}"/>',
              c.text(lx + 22, y, c.trunc(name, "b7", 16, 160), "b7", 16, TEXT),
              c.text(W - 40, y, p, "m", 14, MUTED, "end"),
              f'<rect x="{lx}" y="{y + 10}" width="{W - 40 - lx}" height="4" rx="2" fill="{BORDER}"/>'
              f'<rect class="lg fxl" x="{lx}" y="{y + 10}" width="{n2(max(4, (W - 40 - lx) * frac))}" height="4" rx="2" '
              f'fill="{col}" style="animation-delay:{n2(.6 + i * .12)}s"/>')
    c.css.append(".fxl{transform-box:fill-box;transform-origin:0 50%}.lg{animation:lg 1s cubic-bezier(.2,.8,.3,1) both}")
    c.kf("lg", "from{transform:scaleX(0)}to{transform:scaleX(1)}")
    return c


def card_streak(d, cfg):
    W, H = 1280, 270
    c = Card("streak", W, H, "Contribution streaks")
    (cur, cs, ce), (lng, ls_, le) = streaks(d["days"])
    total = sum(d["days"].values())
    first = min((k for k, v in d["days"].items() if v > 0), default=d["created"])
    fd = lambda x: x.strftime("%b %d, %Y") if x else "—"  # noqa: E731
    cols = [213, 640, 1067]
    for x in (426, 853):
        c.add(f'<rect x="{x}" y="50" width="1" height="170" fill="{BORDER}"/>')
    c.add(f'<g class="fu">{c.text(cols[0], 128, fmt(total), "b8", 54, TEXT, "middle")}'
          f'{c.text(cols[0], 170, "Total Contributions", "b7", 19, TEXT, "middle")}'
          f'{c.text(cols[0], 200, f"{fd(first)} - Present", "m", 13, MUTED, "middle")}</g>')
    c.add(f'<g class="fu" style="animation-delay:.3s">{c.text(cols[2], 128, fmt(lng), "b8", 54, TEXT, "middle")}'
          f'{c.text(cols[2], 170, "Longest Streak", "b7", 19, TEXT, "middle")}'
          f'{c.text(cols[2], 200, f"{fd(ls_)} - {fd(le)}" if lng else "—", "m", 13, MUTED, "middle")}</g>')
    RX, RY, R = cols[1], 104, 60
    circ = 2 * math.pi * R
    prog = min(1.0, cur / lng) if lng else 0
    c.add(f'<circle cx="{RX}" cy="{RY}" r="{R}" fill="none" stroke="{BORDER}" stroke-width="9"/>'
          f'<circle class="ring" cx="{RX}" cy="{RY}" r="{R}" fill="none" stroke="{TAN}" stroke-width="9" '
          f'stroke-linecap="round" stroke-dasharray="{n2(circ)}" stroke-dashoffset="{n2(circ * (1 - prog))}" '
          f'transform="rotate(-90 {RX} {RY})"/>')
    c.css.append(f".ring{{animation:ring 1.8s cubic-bezier(.3,.7,.2,1) .3s both}}")
    c.kf("ring", f"from{{stroke-dashoffset:{n2(circ)}}}")
    c.add(f'<circle cx="{RX}" cy="{RY - R}" r="19" fill="{BG}"/>')
    c.defs.append(f'<linearGradient id="fl" x1="0" y1="1" x2="0" y2="0"><stop offset="0" stop-color="{TAN}"/>'
                  f'<stop offset="1" stop-color="{BUT}"/></linearGradient>')
    fx, fy = RX, RY - R + 13
    c.add(f'<g class="flame fxb"><path d="M{fx} {fy}C{fx - 12} {fy} {fx - 14} {fy - 12} {fx - 9} {fy - 20}C{fx - 7} {fy - 14} '
          f'{fx - 4} {fy - 14} {fx - 3} {fy - 16}C{fx - 4} {fy - 24} {fx + 1} {fy - 30} {fx + 5} {fy - 32}C{fx + 4} {fy - 26} '
          f'{fx + 13} {fy - 20} {fx + 11} {fy - 9}C{fx + 10} {fy - 3} {fx + 6} {fy} {fx} {fy}Z" fill="url(#fl)"/>'
          f'<path d="M{fx} {fy - 2}C{fx - 5} {fy - 2} {fx - 6} {fy - 8} {fx - 2} {fy - 13}C{fx - 1} {fy - 9} {fx + 2} {fy - 9} '
          f'{fx + 3} {fy - 12}C{fx + 6} {fy - 8} {fx + 5} {fy - 2} {fx} {fy - 2}Z" fill="#FFF1C2"/></g>')
    c.css.append(".flame{animation:flick 1.1s ease-in-out infinite alternate}")
    c.kf("flick", "0%{transform:scale(1,1) skewX(0)}50%{transform:scale(.94,1.08) skewX(-3deg)}100%{transform:scale(1.04,.96) skewX(2deg)}")
    c.add(f'<g class="fu" style="animation-delay:.15s">{c.text(RX, RY + 16, str(cur), "b8", 46, TEXT, "middle")}'
          f'{c.text(RX, 200, "Current Streak", "b7", 19, TAN, "middle")}'
          f'{c.text(RX, 228, f"{fd(cs)} - {fd(ce)}" if cur else "start one today", "m", 13, MUTED, "middle")}</g>')
    c.css.append(".fu{animation:fu .9s cubic-bezier(.2,.75,.25,1) both}")
    c.kf("fu", "from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:none}")
    if d["sample"]:
        c.add(c.chip(W - 24, 18, "SAMPLE DATA", BUT, mix(BUT, BG, .6)))
    return c


def card_tetris(d, cfg):
    W, H = 1280, 450
    c = Card("tetris", W, H, "Contribution Tetris")
    weeks = calendar_weeks(d["days"])
    vals = [x[1] for w in weeks for x in w if x]
    th = thresholds(vals)
    year = sum(vals)
    c.header(6, "contributions", "Contribution Tetris", sample=d["sample"])
    cs, gp = 17, 4
    step = cs + gp
    GX, GY = 124, 232
    GW = 53 * step - gp
    T = 16.0
    claw_y = 176
    tcol = lambda k: 0.35 + k * 0.13  # noqa: E731
    # gantry
    rail_y = 122
    lx, rx_ = GX - 30, GX + GW + 30
    c.add(f'<g opacity=".9"><rect x="{lx - 4}" y="{rail_y}" width="6" height="{GY + 7 * step - rail_y}" fill="#2A2D33"/>'
          f'<rect x="{rx_ - 2}" y="{rail_y}" width="6" height="{GY + 7 * step - rail_y}" fill="#2A2D33"/>'
          f'<rect x="{lx - 8}" y="{rail_y - 4}" width="{rx_ - lx + 16}" height="10" rx="3" fill="#2A2D33"/>')
    for k in range(int((rx_ - lx) / 26)):
        c.add(f'<path d="M{lx + k * 26} {rail_y + 6}l6 -10h6l-6 10z" fill="{BUT}" opacity=".18"/>')
    c.add("</g>")
    # cells
    mask_cells, cols, best, today_cell = [], [], (None, -1, 0, 0), None
    for k, w in enumerate(weeks):
        cells = []
        for r, cell in enumerate(w):
            if not cell:
                continue
            dd, v = cell
            x, y = GX + k * step, GY + r * step
            delay = (k + r) * 0.012
            cells.append(f'<rect class="cl" x="{x}" y="{y}" width="{cs}" height="{cs}" rx="4" fill="{heat(v, th)}" '
                         f'style="animation-delay:{n2(delay)}s"/>')
            mask_cells.append(f'<rect x="{x}" y="{y}" width="{cs}" height="{cs}" rx="4" fill="#fff"/>')
            if v > best[1]:
                best = (dd, v, x, y)
            if dd == TODAY:
                today_cell = (x, y)
        t0 = tcol(k)
        p0, p1, p2, p3 = pct(t0, T), pct(t0 + .24, T), pct(t0 + .31, T), pct(t0 + .38, T)
        c.kf(f"d{k}", f"0%,{p0}%{{transform:translateY({claw_y - GY}px);opacity:0}}{pct(t0 + .02, T)}%{{opacity:1}}"
                      f"{p1}%{{transform:translateY(0);opacity:1}}{p2}%{{transform:translateY(-6px)}}{p3}%,100%{{transform:translateY(0);opacity:1}}")
        cols.append(f'<g class="d{k}">{"".join(cells)}</g>')
        c.css.append(f".d{k}{{animation:d{k} {n2(T)}s cubic-bezier(.5,0,.75,1) infinite both}}")
    c.css.append(".cl{transform-box:fill-box;transform-origin:center;animation:clr 16s ease-in infinite both}")
    c.kf("clr", f"0%,{pct(12.3, T)}%{{transform:scale(1);opacity:1}}{pct(12.75, T)}%{{transform:scale(1.4);opacity:1}}"
                f"{pct(13.2, T)}%,100%{{transform:scale(0);opacity:0}}")
    c.add("".join(cols))
    # light sweep through the squares
    c.defs.append(f'<mask id="cm">{"".join(mask_cells)}</mask>'
                  '<linearGradient id="sw" x1="0" x2="1"><stop offset="0" stop-color="#fff" stop-opacity="0"/>'
                  '<stop offset=".5" stop-color="#FFF6DD" stop-opacity=".6"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>')
    c.add(f'<g mask="url(#cm)"><rect class="sweep" opacity="0" x="{GX - 160}" y="{GY}" width="140" height="{7 * step}" '
          f'fill="url(#sw)" transform="skewX(-18)"/></g>')
    c.css.append(".sweep{animation:sweep 16s linear infinite both}")
    c.kf("sweep", f"0%,{pct(8.4, T)}%{{transform:skewX(-18deg) translateX(0);opacity:0}}{pct(8.5, T)}%{{opacity:1}}"
                  f"{pct(10.6, T)}%{{transform:skewX(-18deg) translateX({GW + 360}px);opacity:1}}"
                  f"{pct(10.7, T)}%,100%{{transform:skewX(-18deg) translateX({GW + 360}px);opacity:0}}")
    # today pulse
    if today_cell:
        tx, ty = today_cell
        c.add(f'<rect class="fx today" x="{tx - 2}" y="{ty - 2}" width="{cs + 4}" height="{cs + 4}" rx="5" fill="none" '
              f'stroke="{BUT}" stroke-width="2"/>')
        c.css.append(".today{animation:today 1.6s ease-in-out infinite}")
        c.kf("today", "0%,100%{transform:scale(1);opacity:1}50%{transform:scale(1.25);opacity:.25}")
    # busiest-day tooltip
    if best[0]:
        bd, bv, bx, by = best
        label = f"{bv} contributions · {bd.strftime('%b %d')}"
        tw_ = c.w_(label, "b7", 13) + 24
        tx = min(max(bx + cs / 2 - tw_ / 2, 24), W - 24 - tw_)
        px_ = bx + cs / 2
        if by - GY >= 2 * step:  # room above: tooltip above the cell
            ty = by - 40
            shape = f"M{n2(tx)} {ty}h{n2(tw_)}v26H{n2(px_ + 6)}l-6 7-6-7H{n2(tx)}Z"
        else:  # top rows: flip below so it never hides the month labels
            ty = by + cs + 13
            shape = f"M{n2(tx)} {ty}H{n2(px_ - 6)}l6-7 6 7H{n2(tx + tw_)}v26H{n2(tx)}Z"
        c.add(f'<g class="tip"><path d="{shape}" fill="{TEXT}"/>{c.text(tx + tw_ / 2, ty + 18, label, "b7", 13, INK, "middle")}</g>')
        c.css.append(".tip{animation:tip 16s ease infinite both}")
        c.kf("tip", f"0%,{pct(7.6, T)}%{{opacity:0;transform:translateY(6px)}}{pct(8.0, T)}%,{pct(12.0, T)}%{{opacity:1;transform:none}}"
                    f"{pct(12.3, T)}%,100%{{opacity:0}}")
    # crane trolley, cable, claw
    x_first, x_last = GX + cs / 2, GX + 52 * step + cs / 2
    tr = (f'<g class="trolley"><rect x="{n2(x_first - 22)}" y="{rail_y + 8}" width="44" height="16" rx="4" fill="{BUT}"/>'
          f'<circle cx="{n2(x_first - 12)}" cy="{rail_y + 2}" r="4" fill="{BUT}"/><circle cx="{n2(x_first + 12)}" cy="{rail_y + 2}" r="4" fill="{BUT}"/>'
          f'<rect x="{n2(x_first - 16)}" y="{rail_y + 13}" width="32" height="3" fill="{INK}" opacity=".35"/>'
          f'<rect x="{n2(x_first - 1)}" y="{rail_y + 24}" width="2" height="{claw_y - rail_y - 30}" fill="#8B857C"/>'
          f'<path d="M{n2(x_first - 13)} {claw_y - 6}h26M{n2(x_first - 12)} {claw_y - 6}v9l3 4M{n2(x_first + 12)} {claw_y - 6}v9l-3 4" '
          f'fill="none" stroke="#C9C2B6" stroke-width="2.5" stroke-linecap="round"/>'
          f'<rect class="held" x="{n2(x_first - cs / 2)}" y="{claw_y - 2}" width="{cs}" height="{cs}" rx="4" fill="{TAN}"/></g>')
    c.add(tr)
    span = x_last - x_first
    c.css.append(".trolley{animation:trol 16s linear infinite both}.held{animation:held 16s steps(1) infinite both}")
    c.kf("trol", f"0%,{pct(tcol(0), T)}%{{transform:translateX(0)}}{pct(tcol(52), T)}%,{pct(11.8, T)}%{{transform:translateX({n2(span)}px)}}"
                 f"{pct(15.4, T)}%,100%{{transform:translateX(0)}}")
    c.kf("held", f"0%{{opacity:1}}{pct(tcol(52) + .1, T)}%{{opacity:0}}{pct(15.4, T)}%,100%{{opacity:1}}")
    # labels
    last_m, last_k = None, -9
    for k, w in enumerate(weeks):
        first = next((x for x in w if x), None)
        if first and first[0].month != last_m:
            if k - last_k >= 3 and k < 51:
                c.add(c.text(GX + k * step, GY - 12, first[0].strftime("%b"), "m", 12, MUTED))
                last_k = k
            last_m = first[0].month
    for r, lab in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        c.add(c.text(GX - 12, GY + r * step + 13, lab, "m", 12, MUTED, "end"))
    ly = GY + 7 * step + 34
    c.add(c.text(GX, ly, f"{year:,} contributions in the last year", "b7", 16, TEXT))
    lx2 = GX + GW - 6 * 21 - c.w_("More", "m", 12) - 8
    c.add(c.text(lx2 - 8, ly - 1, "Less", "m", 12, MUTED, "end"))
    for i, col in enumerate(HEAT):
        c.add(f'<rect x="{lx2 + i * 21}" y="{ly - 14}" width="{cs}" height="{cs}" rx="4" fill="{col}"/>')
    c.add(c.text(lx2 + 6 * 21 + 4, ly - 1, "More", "m", 12, MUTED))
    return c


def card_activity(d, cfg):
    W, H = 1280, 430
    c = Card("activity", W, H, "Contribution activity, last 60 days")
    series = [(TODAY - dt.timedelta(days=59 - i)) for i in range(60)]
    vals = [d["days"].get(x, 0) for x in series]
    c.header(7, "activity", "Contribution Activity", f"last 60 days · {sum(vals):,} contributions", sample=d["sample"])
    FY, X0, X1, DX, DY, MH = 348, 96, 1146, 26, -18, 168
    step = (X1 - X0) / 59
    mx = max(vals) or 1
    hs = [5 + (MH - 5) * (v / mx) ** 0.85 for v in vals]
    xs = [X0 + i * step for i in range(60)]
    ys = [FY - h for h in hs]
    # floor grid
    grid = [f'<path d="M{X0 - 30} {FY}H{X1 + 30}L{X1 + 30 + 3 * DX} {FY + 3 * DY}H{X0 - 30 + 3 * DX}Z" fill="#141619" stroke="{BORDER}"/>']
    for k in range(1, 3):
        grid.append(f'<path d="M{X0 - 30 + k * DX} {FY + k * DY}H{X1 + 30 + k * DX}" stroke="{BORDER}"/>')
    for i in range(0, 60, 5):
        grid.append(f'<path d="M{n2(xs[i])} {FY}l{3 * DX} {3 * DY}" stroke="{BORDER}"/>')
    c.add("".join(grid))
    c.defs.append(f'<linearGradient id="front" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{TAN}" stop-opacity=".95"/>'
                  f'<stop offset="1" stop-color="#3A2214" stop-opacity=".9"/></linearGradient>')
    roof = []
    for i in range(59):
        t = ((hs[i] + hs[i + 1]) / 2) / MH
        col = mix(BUT, TAN, min(1, t * 1.1))
        col = mix(col, "#000", 0.25 * (1 - t))
        roof.append(f'<path d="M{n2(xs[i])} {n2(ys[i])}L{n2(xs[i + 1])} {n2(ys[i + 1])}l{DX} {DY}L{n2(xs[i] + DX)} {n2(ys[i] + DY)}Z" '
                    f'fill="{col}" stroke="{col}" stroke-width=".6"/>')
    front = "M" + " L".join(f"{n2(x)} {n2(y)}" for x, y in zip(xs, ys))
    body = (f'<path d="M{X0} {FY}L{front[1:]}L{X1} {FY}Z" fill="url(#front)"/>'
            f'<path d="M{X1} {n2(ys[-1])}l{DX} {DY}V{FY + DY}L{X1} {FY}Z" fill="#7A3E16"/>'
            + "".join(roof) +
            f'<path d="{front}" fill="none" stroke="#FFE7B8" stroke-width="1.6" stroke-linejoin="round" opacity=".9"/>')
    c.add(f'<g class="rise fxb">{body}</g>')
    c.css.append(".rise{animation:rise 12s cubic-bezier(.2,.8,.2,1) infinite both}")
    c.kf("rise", "0%{transform:scaleY(0)}13%,90%{transform:scaleY(1)}98%,100%{transform:scaleY(0)}")
    # rider dot along the ridge
    ridge = "M" + " L".join(f"{n2(x + DX / 2)} {n2(y + DY / 2)}" for x, y in zip(xs, ys))
    dot = (f'<circle r="11" fill="{BUT}" opacity=".25"/><circle r="6" fill="{BUT}" stroke="{INK}" stroke-width="2"/>')
    anim = (f'<g opacity="0">{dot}<animateMotion dur="12s" repeatCount="indefinite" path="{ridge}" '
            f'keyPoints="0;0;1;1" keyTimes="0;.15;.88;1" calcMode="linear"/>'
            f'<animate attributeName="opacity" values="0;0;1;1;0;0" keyTimes="0;.14;.17;.86;.89;1" dur="12s" repeatCount="indefinite"/></g>')
    still = f'<g transform="translate({n2(xs[-1] + DX / 2)} {n2(ys[-1] + DY / 2)})">{dot}</g>'
    c.add(rm_pair(anim, still))
    # peak tag
    pi = max(range(60), key=lambda i: vals[i])
    label = f"Peak · {vals[pi]} on {series[pi].strftime('%b %d')}"
    tw_ = c.w_(label, "b7", 14) + 24
    px_, py_ = xs[pi] + DX / 2, ys[pi] + DY - 8
    bx = min(max(px_ - tw_ / 2, 24), W - 24 - tw_)
    c.add(f'<g class="peak"><path d="M{n2(px_)} {n2(py_)}V{n2(py_ - 10)}" stroke="{TEXT}" stroke-width="1.5"/>'
          f'<rect x="{n2(bx)}" y="{n2(py_ - 38)}" width="{n2(tw_)}" height="28" rx="14" fill="{TEXT}"/>'
          f'{c.text(bx + tw_ / 2, py_ - 19, label, "b7", 14, INK, "middle")}</g>')
    c.css.append(".peak{animation:peak 12s ease infinite both}")
    c.kf("peak", "0%,12%{opacity:0;transform:translateY(8px)}16%,88%{opacity:1;transform:none}92%,100%{opacity:0}")
    for i in range(0, 60, 10):
        c.add(c.text(xs[i], FY + 28, series[i].strftime("%b %d"), "m", 12, MUTED, "middle"))
    c.add(c.text(xs[59], FY + 28, "today", "m", 12, TAN, "middle"))
    return c


TROPHY_TIERS = ["C", "B", "A", "AA", "AAA", "S", "SS", "SSS"]
TROPHY_RULES = [
    ("Commits", "commits", [1, 10, 100, 200, 500, 1000, 2000, 4000]),
    ("Stars", "stars", [1, 10, 30, 50, 100, 200, 700, 2000]),
    ("Pull Requests", "prs", [1, 10, 20, 50, 100, 200, 500, 1000]),
    ("Repositories", "repos", [1, 10, 20, 30, 40, 50, 80, 100]),
    ("Followers", "followers", [1, 10, 20, 50, 100, 200, 400, 1000]),
    ("Issues", "issues", [1, 10, 20, 50, 100, 200, 500, 1000]),
    ("Experience", "years", [1, 2, 3, 4, 5, 7, 10, 15]),
]
METALS = {"gold": ("#7A5410", "#E8B23A", "#FFF1B8"), "silver": ("#5E5A55", "#BDB7AE", "#FFFFFF"),
          "bronze": ("#5A2E14", "#C9773C", "#FFD2A8"), "none": ("#2A2C30", "#4A4D53", "#7A7E85")}


def card_trophies(d, cfg):
    W, H = 1280, 430
    c = Card("trophies", W, H, "Trophy cabinet")
    years = max(0, (TODAY - d["created"]).days // 365)
    vals = dict(d, years=years)
    ranked = []
    for title, key, th in TROPHY_RULES:
        v = vals[key]
        lvl = sum(v >= t for t in th)
        nxt = th[lvl] if lvl < len(th) else None
        prev = th[lvl - 1] if lvl else 0
        prog = 1.0 if nxt is None else (v - prev) / max(1, nxt - prev)
        metal = "none" if lvl == 0 else ("gold" if lvl >= 6 else "silver" if lvl >= 3 else "bronze")
        ranked.append((lvl, title, v, metal, nxt, prog))
    ranked.sort(key=lambda r: -r[0])
    c.header(8, "trophies", "Trophy Cabinet", "auto-ranked from your GitHub", sample=d["sample"])
    for m, (dk, mid, hi) in METALS.items():
        c.defs.append(f'<linearGradient id="m-{m}" x1="0" x2="1" spreadMethod="repeat">'
                      f'<stop offset="0" stop-color="{dk}"/><stop offset=".22" stop-color="{mid}"/><stop offset=".33" stop-color="{hi}"/>'
                      f'<stop offset=".45" stop-color="{mid}"/><stop offset=".75" stop-color="{dk}"/><stop offset="1" stop-color="{dk}"/>'
                      + smil('<animateTransform attributeName="gradientTransform" type="translate" from="0" to="1" dur="3.6s" repeatCount="indefinite"/>')
                      + "</linearGradient>")
    c.defs += ['<linearGradient id="cyl" x1="0" x2="1"><stop offset="0" stop-color="#000" stop-opacity=".45"/>'
               '<stop offset=".3" stop-color="#000" stop-opacity="0"/><stop offset=".7" stop-color="#000" stop-opacity="0"/>'
               '<stop offset="1" stop-color="#000" stop-opacity=".5"/></linearGradient>',
               f'<linearGradient id="spot" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{BUT}" stop-opacity=".22"/>'
               f'<stop offset="1" stop-color="{BUT}" stop-opacity="0"/></linearGradient>']
    slot = 170
    x0 = (W - 7 * slot) / 2
    for i, (lvl, title, v, metal, nxt, prog) in enumerate(ranked):
        cx = x0 + slot * i + slot / 2
        dk, mid, hi = METALS[metal]
        fill = f"url(#m-{metal})"
        c.add(f'<path class="spot" style="animation-delay:{n2(-i * .7)}s" d="M{n2(cx - 12)} 104H{n2(cx + 12)}L{n2(cx + 66)} 300H{n2(cx - 66)}Z" fill="url(#spot)"/>'
              f'<ellipse cx="{n2(cx)}" cy="104" rx="14" ry="3" fill="{BUT}" opacity=".5"/>')
        # pedestal
        c.add(f'<path d="M{n2(cx - 55)} 300L{n2(cx - 43)} 289H{n2(cx + 67)}L{n2(cx + 55)} 300Z" fill="#24272C"/>'
              f'<path d="M{n2(cx + 55)} 300L{n2(cx + 67)} 289V335L{n2(cx + 55)} 346Z" fill="#121315"/>'
              f'<rect x="{n2(cx - 55)}" y="300" width="110" height="46" fill="#1A1C20" stroke="{BORDER}"/>',
              c.text(cx, 320, c.trunc(title, "b7", 14, 102), "b7", 14, TEXT, "middle"),
              c.text(cx, 337, fmt(v), "m", 12, MUTED, "middle"))
        c.add(f'<ellipse class="sh fx" style="animation-delay:{n2(-i * .55)}s" cx="{n2(cx + 6)}" cy="294" rx="30" ry="5" fill="#000" opacity=".55"/>')
        # trophy
        rank = TROPHY_TIERS[lvl - 1] if lvl else "?"
        y = 140
        cup = (f'M{n2(cx - 34)} {y}H{n2(cx + 34)}C{n2(cx + 34)} {y + 40} {n2(cx + 20)} {y + 62} {n2(cx)} {y + 66}'
               f'C{n2(cx - 20)} {y + 62} {n2(cx - 34)} {y + 40} {n2(cx - 34)} {y}Z')
        hnd = (f'M{n2(cx - 32)} {y + 10}C{n2(cx - 54)} {y + 10} {n2(cx - 52)} {y + 40} {n2(cx - 22)} {y + 44}'
               f'M{n2(cx + 32)} {y + 10}C{n2(cx + 54)} {y + 10} {n2(cx + 52)} {y + 40} {n2(cx + 22)} {y + 44}')
        base = (f'M{n2(cx - 9)} {y + 66}H{n2(cx + 9)}V{y + 84}H{n2(cx - 9)}Z'
                f'M{n2(cx - 26)} {y + 98}L{n2(cx - 20)} {y + 86}H{n2(cx + 20)}L{n2(cx + 26)} {y + 98}Z'
                f'M{n2(cx - 32)} {y + 98}H{n2(cx + 32)}V{y + 110}H{n2(cx - 32)}Z')
        rsz = 22 if len(rank) <= 2 else 17
        t = (f'<path d="{hnd}" fill="none" stroke="{mid}" stroke-width="6" stroke-linecap="round"/>'
             f'<path d="{cup}" fill="{fill}"/><path d="{cup}" fill="url(#cyl)"/>'
             f'<ellipse cx="{n2(cx)}" cy="{y}" rx="34" ry="6" fill="{hi}" opacity=".9"/>'
             f'<ellipse cx="{n2(cx)}" cy="{y + 1}" rx="28" ry="3.5" fill="{dk}" opacity=".7"/>'
             f'<path d="{base}" fill="{fill}"/><path d="{base}" fill="url(#cyl)"/>'
             f'<ellipse cx="{n2(cx)}" cy="{y + 85}" rx="13" ry="3" fill="{hi}" opacity=".6"/>'
             + c.text(cx, y + 32 + rsz * .35 + 1, rank, "b8", rsz, hi, "middle", attrs='opacity=".7"')
             + c.text(cx, y + 32 + rsz * .35, rank, "b8", rsz, dk, "middle"))
        c.add(f'<g class="flt" style="animation-delay:{n2(-i * .55)}s">{t}</g>')
        # progress to next tier
        c.add(f'<rect x="{n2(cx - 55)}" y="364" width="110" height="6" rx="3" fill="{BORDER}"/>'
              f'<rect class="pg fxl" style="animation-delay:{n2(.4 + i * .1)}s" x="{n2(cx - 55)}" y="364" width="{n2(max(4, 110 * prog))}" height="6" rx="3" fill="{mid}"/>',
              c.text(cx, 392, f"next {TROPHY_TIERS[lvl]} · {fmt(nxt)}" if nxt else "max tier", "m", 11, MUTED, "middle"))
    c.css.append(".flt{animation:flt 4s ease-in-out infinite}.sh{animation:sh 4s ease-in-out infinite}"
                 ".spot{animation:spot 5s ease-in-out infinite}.fxl{transform-box:fill-box;transform-origin:0 50%}"
                 ".pg{animation:pg 1.2s cubic-bezier(.2,.8,.3,1) both}")
    c.kf("flt", "0%,100%{transform:translateY(0)}50%{transform:translateY(-9px)}")
    c.kf("sh", "0%,100%{transform:scale(1);opacity:.55}50%{transform:scale(.8);opacity:.35}")
    c.kf("spot", "0%,100%{opacity:1}50%{opacity:.6}")
    c.kf("pg", "from{transform:scaleX(0)}to{transform:scaleX(1)}")
    return c


GLYPHS = {
    "pull-shark": '<path d="M-17 8C-8 6-3-5 1-18C5-6 9 3 17 8Z"/><path d="M-20 15q5-5 10 0t10 0 10 0 10 0" fill="none" stroke-width="3" stroke-linecap="round"/>',
    "starstruck": "STAR",
    "quickdraw": '<path d="M4-20L-12 3H-1L-5 20L12-4H1Z"/>',
    "yolo": '<path d="M-14 12C-14-6 2-14 12-6" fill="none" stroke-width="4" stroke-linecap="round"/><path d="M4-13L15-5L5 1Z"/>',
    "pair-extraordinaire": '<circle cx="-7" r="11" fill="none" stroke-width="4"/><circle cx="7" r="11" fill="none" stroke-width="4"/>',
    "galaxy-brain": '<ellipse rx="19" ry="7" fill="none" stroke-width="3.5" transform="rotate(-25)"/><circle r="7"/><circle cx="14" cy="-14" r="2.5"/><circle cx="-15" cy="13" r="2"/>',
    "arctic-code-vault-contributor": '<g fill="none" stroke-width="3.5" stroke-linecap="round"><path d="M0-19V19M-16.5-9.5L16.5 9.5M-16.5 9.5L16.5-9.5"/><path d="M-5-15L0-10L5-15M-5 15L0 10L5 15"/></g>',
    "public-sponsor": '<path d="M0 16C-18 4-18-12-8-14C-3-15 0-10 0-8C0-10 3-15 8-14C18-12 18 4 0 16Z"/>',
    "heart-on-your-sleeve": '<path d="M0 16C-18 4-18-12-8-14C-3-15 0-10 0-8C0-10 3-15 8-14C18-12 18 4 0 16Z"/>',
    "open-sourcerer": '<path d="M-2-20L12 11H-14Z"/><ellipse cy="12" rx="20" ry="4.5"/><path d="M12-14l1.6 4 4 1.6-4 1.6-1.6 4-1.6-4-4-1.6 4-1.6z"/>',
    "mars-2020-contributor": '<circle r="11"/><ellipse rx="20" ry="6" fill="none" stroke-width="3" transform="rotate(-18)"/>',
}
BADGE_COL = {"pull-shark": TAN, "starstruck": BUT, "quickdraw": SAGE, "yolo": BLUSH, "pair-extraordinaire": TAN,
             "galaxy-brain": SAGE, "arctic-code-vault-contributor": "#D9E4E6", "public-sponsor": BLUSH,
             "heart-on-your-sleeve": BLUSH, "open-sourcerer": BUT, "mars-2020-contributor": TAN}


def star_path(R=19, r=8):
    pts = []
    for k in range(10):
        rr = R if k % 2 == 0 else r
        a = -math.pi / 2 + k * math.pi / 5
        pts.append(f"{rr * math.cos(a):.1f} {rr * math.sin(a):.1f}")
    return '<path d="M' + "L".join(pts) + 'Z"/>'


def card_achievements(d, cfg):
    W, H = 1280, 330
    c = Card("achievements", W, H, "GitHub achievements")
    ach = d["achievements"][:8]
    c.header(9, "achievements", "GitHub Achievements", f"{len(d['achievements'])} unlocked",
             sample=d.get("achievements_sample", True))
    n = len(ach) or 1
    sp = 148
    x0 = W / 2 - (n - 1) * sp / 2
    R = 54
    hexp = lambda r: "M" + "L".join(f"{r * math.cos(math.radians(60 * k - 90)):.1f} {r * math.sin(math.radians(60 * k - 90)):.1f}" for k in range(6)) + "Z"  # noqa: E731
    tier_col = {2: "#D9925B", 3: "#D8D2C8", 4: BUT}
    for i, (slug, name, tier) in enumerate(ach):
        cx, cy = x0 + i * sp, 186
        col = BADGE_COL.get(slug, ACCENTS[i % 4])
        g = GLYPHS.get(slug, "STAR")
        g = star_path() if g == "STAR" else g
        gid = c.id("hg")
        c.defs.append(f'<linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{mix(col, "#fff", .3)}"/>'
                      f'<stop offset="1" stop-color="{mix(col, "#000", .25)}"/></linearGradient>')
        badge = (f'<path d="{hexp(R)}" fill="url(#{gid})" stroke="{mix(col, "#000", .45)}" stroke-width="2"/>'
                 f'<path d="{hexp(R - 9)}" fill="none" stroke="{INK}" stroke-opacity=".22" stroke-width="2"/>'
                 f'<path d="M{-R * .87:.1f} {-R / 2:.1f}L0 {-R}L{R * .87:.1f} {-R / 2:.1f}V-8C20-16-20-16-{R * .87:.1f}-8Z" fill="#fff" opacity=".14"/>'
                 f'<g fill="{INK}" stroke="{INK}" stroke-width="0" opacity=".88">{g}</g>')
        inner = f'<g class="hf" style="animation-delay:{n2(3 + i * 1.3)}s">{badge}</g>'
        chip = ""
        if tier and tier > 1:
            tc = tier_col.get(tier, BUT)
            chip = (f'<rect x="{R * .42:.1f}" y="{R * .5:.1f}" width="34" height="22" rx="11" fill="{tc}" stroke="{BG}" stroke-width="3"/>'
                    + c.text(R * .42 + 17, R * .5 + 15.5, f"x{tier}", "m", 12, INK, "middle"))
        c.add(f'<g transform="translate({n2(cx)} {cy})"><g class="hx" style="animation-delay:{n2(.15 + i * .12)}s">{inner}{chip}</g></g>')
        size = c.fit(name, "b7", 15, sp - 14)
        c.add(c.text(cx, cy + R + 36, name, "b7", max(11, size), TEXT, "middle"))
    c.css.append(".hx{transform-box:fill-box;transform-origin:center;animation:hx 1s cubic-bezier(.2,.8,.3,1.25) both}"
                 ".hf{transform-box:fill-box;transform-origin:center;animation:hf 10s ease-in-out infinite}")
    c.kf("hx", "from{opacity:0;transform:rotate(-200deg) scale(.2)}to{opacity:1;transform:none}")
    c.kf("hf", "0%,84%{transform:scaleX(1)}88%{transform:scaleX(-.05)}92%{transform:scaleX(1)}96%{transform:scaleX(.05)}100%{transform:scaleX(1)}")
    return c


def solid_card_fx(c, idx, x, y, w, h, rx=16):
    """Shine sweep clipped to a solid card."""
    cid = c.id("sc")
    c.defs.append(f'<clipPath id="{cid}"><rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}"/></clipPath>')
    if "shine" not in "".join(c.defs):
        c.defs.append('<linearGradient id="shine" x1="0" x2="1"><stop offset="0" stop-color="#fff" stop-opacity="0"/>'
                      '<stop offset=".5" stop-color="#fff" stop-opacity=".45"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>')
        c.css.append(".shine{animation:shine 7s ease-in-out infinite both}")
        c.kf("shine", "0%,62%{transform:translateX(0);opacity:0}64%{opacity:1}86%{transform:translateX(var(--sx));opacity:1}88%,100%{transform:translateX(var(--sx));opacity:0}")
    return cid, (f'<g clip-path="url(#{cid})"><rect class="shine" opacity="0" x="{x - 160}" y="{y - 40}" width="110" height="{h + 80}" '
                 f'fill="url(#shine)" transform="rotate(16 {x} {y})" style="--sx:{w + 260}px;animation-delay:{n2(idx * 1.3)}s"/></g>')


def card_coding(d, cfg):
    W, H = 1280, 372
    c = Card("coding", W, H, "Competitive programming")
    plats = cfg["coding"][:4]
    c.header(10, "coding", "Competitive Programming", "practice log",
             sample=any(p.get("sample") for p in plats))
    cw, ch, gap = 290, 222, 20
    x0, y0 = (W - 4 * cw - 3 * gap) / 2, 112
    for i, p in enumerate(plats):
        x, y = x0 + i * (cw + gap), y0
        col = ACCENTS[i % 4]
        cid, shine = solid_card_fx(c, i, x, y, cw, ch)
        prog = min(1.0, p["solved"] / max(1, p.get("goal", p["solved"] or 1)))
        name_w = cw - 58 - (96 if p.get("sample") else 22)
        nsz = max(16, c.fit(p["name"], "b8", 22, name_w))
        inner = [f'<rect x="{x}" y="{y}" width="{cw}" height="{ch}" rx="16" fill="{col}"/>',
                 f'<g clip-path="url(#{cid})" opacity=".13"><g transform="rotate(-14 {x + 220} {y + 120})">'
                 f'{c.icon(p["icon"], x + 150, y + 40, 170, INK)}</g></g>',
                 c.icon(p["icon"], x + 22, y + 22, 26, INK),
                 c.text(x + 58, y + 43, c.trunc(p["name"], "b8", nsz, name_w), "b8", nsz, INK),
                 c.text(x + 22, y + 122, fmt(p["solved"]), "b8", 56, INK),
                 c.text(x + 24, y + 147, "solved", "m", 13, mix(INK, col, .3)),
                 c.text(x + 24, y + 171, c.trunc(p.get("detail", ""), "m", 13, cw - 48), "m", 13, mix(INK, col, .15)),
                 f'<rect x="{x + 22}" y="{y + 190}" width="{cw - 44}" height="9" rx="4.5" fill="{INK}" opacity=".16"/>'
                 f'<rect class="pg fxl" style="animation-delay:{n2(.5 + i * .15)}s" x="{x + 22}" y="{y + 190}" '
                 f'width="{n2(max(9, (cw - 44) * prog))}" height="9" rx="4.5" fill="{INK}"/>',
                 c.text(x + cw - 22, y + 147, f"{round(prog * 100)}% of {fmt(p.get('goal', 0))}", "m", 12, mix(INK, col, .3), "end"),
                 shine]
        if p.get("sample"):
            inner.append(c.chip(x + cw - 18, y + 20, "SAMPLE", INK, mix(INK, col, .5)))
        c.add(f'<g class="flo" style="animation-delay:{n2(-i * 1.1)}s">{"".join(inner)}</g>')
    c.css.append(".flo{animation:flo 4.5s ease-in-out infinite}.fxl{transform-box:fill-box;transform-origin:0 50%}"
                 ".pg{animation:pg 1.4s cubic-bezier(.2,.8,.3,1) both}")
    c.kf("flo", "0%,100%{transform:translateY(0)}50%{transform:translateY(-5px)}")
    c.kf("pg", "from{transform:scaleX(0)}to{transform:scaleX(1)}")
    return c


def project_list(d, cfg):
    if cfg.get("projects"):
        return [dict(p, sample=False) for p in cfg["projects"][:4]], False
    out = []
    for r in d.get("pinned", [])[:4]:
        topics = [t["topic"]["name"] for t in r.get("repositoryTopics", {}).get("nodes", [])]
        tech = [t.replace(".", "dot").replace("-", "") for t in topics]
        tech = [t for t in tech if t in ICONS][:3]
        out.append({"name": r["name"], "description": r.get("description") or "", "url": r["url"],
                    "language": (r.get("primaryLanguage") or {}).get("name", ""), "tech": tech,
                    "stars": r.get("stargazerCount", 0), "private": r.get("isPrivate", False)})
    if out:
        return out, False
    return [
        {"name": "backstage-golden-paths", "description": "Software templates and scaffolder actions that spin up a production-ready service in minutes.",
         "url": f"https://github.com/{cfg['username']}", "language": "TypeScript", "tech": ["backstage", "react", "nodedotjs"]},
        {"name": "idp-scorecards", "description": "Tech-health scorecards for the software catalog, fed by CI and runtime signals.",
         "url": f"https://github.com/{cfg['username']}", "language": "TypeScript", "tech": ["backstage", "postgresql", "graphql"]},
        {"name": "k8s-plugin-kit", "description": "Backstage plugin that surfaces Kubernetes workloads, rollouts and logs per component.",
         "url": f"https://github.com/{cfg['username']}", "language": "TypeScript", "tech": ["kubernetes", "helm", "react"]},
        {"name": "platform-docs-site", "description": "TechDocs theme and MkDocs pipeline for docs-like-code across 200+ repos.",
         "url": f"https://github.com/{cfg['username']}", "language": "Python", "tech": ["python", "docker", "githubactions"]},
    ], True


def card_project(i, p, sample):
    W, H = 630, 210
    col = ACCENTS[i % 4]
    c = Card(f"project-{i + 1}", W, H, f"Project: {p['name']}", solid=col)
    _, shine = solid_card_fx(c, i, 0, 0, W, H, 18)
    sub = mix(INK, col, .25)
    if p.get("tech"):
        c.add(f'<g opacity=".1" transform="rotate(-12 520 120)">{c.icon(p["tech"][0], 430, 30, 180, INK)}</g>')
    c.add(f'<path d="M31 30h12a3 3 0 0 1 3 3v19H34a3 3 0 0 1-3-3zM31 49a3 3 0 0 1 3-3h12M36 35h5" fill="none" stroke="{INK}" '
          f'stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>')
    chip_w = c.w_("Public", "m", 12) + 22
    name = c.trunc(p["name"], "b8", 26, W - 60 - chip_w - 80)
    c.add(c.text(56, 50, name, "b8", 26, INK))
    cx = 56 + c.w_(name, "b8", 26) + 14
    c.add(f'<rect x="{n2(cx)}" y="31" width="{n2(chip_w)}" height="24" rx="12" fill="none" stroke="{INK}" stroke-opacity=".55"/>',
          c.text(cx + chip_w / 2, 47.5, "Private" if p.get("private") else "Public", "m", 12, INK, "middle"))
    if sample:
        c.add(c.chip(W - 26, 30, "SAMPLE", INK, mix(INK, col, .5)))
    elif p.get("stars"):
        c.add(star_path(9, 4).replace("<path", f'<path transform="translate({W - 74} 43)" fill="{INK}"'),
              c.text(W - 58, 48, fmt(p["stars"]), "m", 14, INK))
    for k, ln in enumerate(c.wrap(p.get("description", ""), "b5", 18, W - 60, 2)):
        c.add(c.text(30, 96 + k * 26, ln, "b5", 18, sub))
    x = 30
    if p.get("language"):
        c.add(f'<circle cx="{x + 7}" cy="167" r="7" fill="{INK}"/>', c.text(x + 20, 172, p["language"], "b7", 15, INK))
        x += 20 + c.w_(p["language"], "b7", 15) + 18
    for slug in p.get("tech", [])[:4]:
        label = ICONS.get(slug, {}).get("title", slug)
        w = c.w_(label, "m", 12) + 44
        if x + w > W - 24:
            break
        c.add(f'<rect x="{x}" y="152" width="{n2(w)}" height="30" rx="15" fill="{INK}" fill-opacity=".1"/>',
              c.icon(slug, x + 11, 159, 16, INK), c.text(x + 34, 172, label, "m", 12, INK))
        x += w + 8
    c.add(shine)
    c.add(f'<a href="{esc(p["url"])}" target="_blank"><rect width="{W}" height="{H}" fill="transparent"/></a>')
    return c


def card_button(i, link):
    W, H = 220, 84
    slug = link["icon"]
    c = Card(f"btn-{slug}", W, H, link["label"], radius=18)
    col = ACCENTS[i % 4]
    lc = on_dark(ICONS.get(slug, {}).get("hex", "F3EEE6"))
    size = c.fit(link["label"], "b7", 20, W - 80)
    tw_ = c.w_(link["label"], "b7", size)
    total = 28 + 12 + tw_
    x = (W - total) / 2
    c.add(c.icon(slug, x, 22, 28, lc), c.text(x + 40, 44, link["label"], "b7", size, TEXT))
    c.defs.append(f'<linearGradient id="ul" x1="0" x2="1"><stop offset="0" stop-color="{col}" stop-opacity="0"/>'
                  f'<stop offset=".5" stop-color="{col}"/><stop offset="1" stop-color="{col}" stop-opacity="0"/></linearGradient>'
                  '<filter id="glow" x="-20%" y="-200%" width="140%" height="500%"><feGaussianBlur stdDeviation="3"/></filter>')
    c.add(f'<rect class="glw" x="30" y="64" width="{W - 60}" height="4" rx="2" fill="url(#ul)" filter="url(#glow)"/>'
          f'<rect x="30" y="65" width="{W - 60}" height="2" rx="1" fill="url(#ul)"/>'
          f'<rect class="run" x="30" y="65" width="36" height="2" rx="1" fill="#fff" opacity=".9" style="animation-delay:{n2(i * .35)}s"/>')
    c.css.append(".glw{animation:glw 2.6s ease-in-out infinite}.run{animation:run 2.6s ease-in-out infinite both}")
    c.kf("glw", "0%,100%{opacity:.45}50%{opacity:1}")
    c.kf("run", f"0%{{transform:translateX(0);opacity:0}}20%{{opacity:.9}}80%{{opacity:.9}}100%{{transform:translateX({W - 96}px);opacity:0}}")
    c.add(f'<a href="{esc(link["url"])}" target="_blank"><rect width="{W}" height="{H}" fill="transparent"/></a>')
    return c


def card_footer(d, cfg):
    W, H = 1280, 120
    c = Card("footer", W, H, cfg["footer"])
    msg = cfg["footer"]
    size = c.fit(msg, "m", 24, W - 160)
    full = c.w_("> " + msg, "m", size)
    x = (W - full) / 2
    c.add(c.text(x, 58, ">", "m", size, TAN))
    a, s_ = typewriter(c, x + c.w_("> ", "m", size), 58, [msg], "m", size, TEXT, TAN, slot=12, type_t=3.6, hold=99,
                       del_t=None, delay=.4)
    c.add(rm_pair(a, s_))
    stamp = f"@{d['login']} · cards rendered daily by profile/render.py"
    c.add(c.text(W / 2, 94, stamp, "m", 12, MUTED, "middle", ls=.5))
    return c


# ----------------------------------------------------------------------------- README
def write_readme(cfg, projects):
    u = cfg["username"]
    p = "profile/cards"
    proj = []
    for i, pr in enumerate(projects):
        proj.append(f'<a href="{esc(pr["url"])}"><img src="{p}/project-{i + 1}.svg" width="49%" alt="{esc(pr["name"])}"></a>')
    btns = "\n".join(f'<a href="{esc(l["url"])}"><img src="{p}/btn-{l["icon"]}.svg" width="13.4%" alt="{esc(l["label"])}"></a>'
                     for l in cfg["links"])
    coding = f'<img src="{p}/coding.svg" width="100%" alt="Competitive programming">\n\n' if cfg["coding"] else ""
    readme =f"""<!-- Generated by profile/render.py. Edit profile/profile.json, not this file. -->
<div align="center">

<img src="{p}/header.svg" width="100%" alt="{esc(u)}">

<img src="https://komarev.com/ghpvc/?username={u}&amp;label=PROFILE%20VIEWS&amp;color=ff8a3d&amp;style=flat-square" alt="profile views">

<img src="{p}/about.svg" width="100%" alt="About me">

<img src="{p}/stack.svg" width="100%" alt="Tech stack">

<img src="{p}/stats.svg" width="49%" alt="GitHub stats"> <img src="{p}/languages.svg" width="49%" alt="Most used languages">

<img src="{p}/streak.svg" width="100%" alt="Contribution streak">

<img src="{p}/tetris.svg" width="100%" alt="Contribution Tetris">

<img src="{p}/activity.svg" width="100%" alt="Contribution activity">

<img src="{p}/trophies.svg" width="100%" alt="Trophy cabinet">

<img src="{p}/achievements.svg" width="100%" alt="GitHub achievements">

{coding}{proj[0] if len(proj) > 0 else ""} {proj[1] if len(proj) > 1 else ""}
{proj[2] if len(proj) > 2 else ""} {proj[3] if len(proj) > 3 else ""}

{btns}

<img src="{p}/footer.svg" width="100%" alt="{esc(cfg['footer'])}">

</div>
"""
    (REPO / "README.md").write_text(readme, encoding="utf-8")


# ----------------------------------------------------------------------------- main
def main():
    cfg = json.loads((ROOT / "profile.json").read_text(encoding="utf-8"))
    ICONS.update(json.loads((ROOT / "icons.json").read_text(encoding="utf-8"))["icons"])
    FONTS.update(load_fonts())
    print("fetching data…")
    d = fetch_data(cfg)
    print(f"rendering {'STATIC ' if STATIC else ''}cards → {OUT}")
    projects, proj_sample = project_list(d, cfg)
    cards = [card_header(d, cfg), card_about(d, cfg), card_stack(d, cfg), card_stats(d, cfg),
             card_languages(d, cfg), card_streak(d, cfg), card_tetris(d, cfg), card_activity(d, cfg),
             card_trophies(d, cfg), card_achievements(d, cfg)]
    if cfg["coding"]:
        cards.append(card_coding(d, cfg))
    cards += [card_project(i, p, proj_sample) for i, p in enumerate(projects)]
    cards += [card_button(i, l) for i, l in enumerate(cfg["links"][:7])]
    cards.append(card_footer(d, cfg))
    for c in cards:
        c.save()
    if not os.environ.get("NO_README"):
        write_readme(cfg, projects)
    print("done.")


if __name__ == "__main__":
    main()
