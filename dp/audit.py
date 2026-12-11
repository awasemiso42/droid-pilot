"""dp audit: checks one screen for problems a person would notice, and points at the code.

Everything here only reads: the UI tree, one screenshot and the app's repository. The checks are
heuristics. Each finding says what was seen, so the AI (or a person) can look before acting on it.

Severity: high = some users cannot use it (no label for a screen reader, a very small target, text that
is hard to read), mid = likely to cause mis-taps or confusion, low = worth a look.
"""
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import ui

MIN_TARGET_DP = 48      # Material / Android accessibility guideline
TINY_TARGET_DP = 32
CONTRAST_TEXT = 4.5     # WCAG AA for normal text
CONTRAST_LARGE = 3.0    # WCAG AA for large text (about 18sp, or 14sp bold)

SEVERITY_ORDER = {"high": 0, "mid": 1, "low": 2}
SEVERITY_JA = {"high": "高", "mid": "中", "low": "低"}


@dataclass
class Finding:
    rule: str
    severity: str
    message: str
    node: ui.Node
    label: str = ""
    elem: int = 0                 # number in the dp screen list, 0 when the node is not listed
    detail: dict = field(default_factory=dict)
    code: list = field(default_factory=list)  # "path:line: text"
    i: int = 0                    # finding number on the marked screenshot

    def to_dict(self):
        return {"i": self.i, "rule": self.rule, "severity": self.severity, "message": self.message,
                "label": self.label, "elem": self.elem, "rid": self.node.rid,
                "bounds": list(self.node.bounds), "detail": self.detail, "code": self.code}


# --- helpers ------------------------------------------------------------------------------

def _px(dp, density):
    return dp * density / 160.0


def _to_dp(px, density):
    return px * 160.0 / max(1, density)


def _ancestors(n):
    p = n.parent
    while p is not None:
        yield p
        p = p.parent


def _in_scroller(n):
    return next((p for p in _ancestors(n) if p.scrollable), None)


def _touches_scroller_edge(n, scroller, tol=2):
    """A row cut off by the edge of its list shows a clipped (smaller) bound: not a real small target."""
    if scroller is None:
        return False
    x1, y1, x2, y2 = n.bounds
    sx1, sy1, sx2, sy2 = scroller.bounds
    return abs(y1 - sy1) <= tol or abs(y2 - sy2) <= tol or abs(x1 - sx1) <= tol or abs(x2 - sx2) <= tol


def _label(n):
    return ui._own(n) or ui._inner_label(n)


def _is_control(n):
    return (n.clickable or n.long_clickable or n.checkable) and not n.scrollable and not ui._is_input(n)


def _elem_no(screen, n):
    e = ui.elem_for(screen, n)
    return e.i if e else 0


def _overlap(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    w = min(ax2, bx2) - max(ax1, bx1)
    h = min(ay2, by2) - max(ay1, by1)
    return max(0, w) * max(0, h)


def _area(b):
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


# --- tree checks -----------------------------------------------------------------------------

def check_tree(screen, density, package=None):
    out = []
    nodes = [n for n in screen.all_nodes() if n.area > 0 and (not package or not n.pkg or n.pkg == package)]
    controls = [n for n in nodes if _is_control(n)]
    min_px, tiny_px = _px(MIN_TARGET_DP, density), _px(TINY_TARGET_DP, density)

    for n in controls:
        x1, y1, x2, y2 = n.bounds
        w, h = x2 - x1, y2 - y1
        label = _label(n)
        # 1. no label: a screen reader says only "button"
        if not label and n.enabled:
            big = n.area > 0.4 * screen.width * screen.height
            out.append(Finding("no-label", "low" if big else "high",
                               "ラベルがない大きな押せる領域（背景タップなど。意図したものか確認）" if big else
                               "ラベルがない操作要素（TalkBack では「ボタン」としか読まれない）",
                               n, n.rid_short or n.short_cls))
        # 2. small touch target
        if min(w, h) < min_px and not _touches_scroller_edge(n, _in_scroller(n)):
            # A small control inside a large clickable parent still is its own target: keep it.
            sev = "high" if min(w, h) < tiny_px else "mid"
            out.append(Finding("small-target", sev,
                               f"押せる範囲が {_to_dp(w, density):.0f}x{_to_dp(h, density):.0f}dp（{MIN_TARGET_DP}dp 未満）",
                               n, label or n.rid_short, detail={"w_dp": round(_to_dp(w, density)),
                                                               "h_dp": round(_to_dp(h, density))}))

    # 3. input without any label
    for n in nodes:
        if (ui._is_input(n) and not n.text.strip() and not n.hint.strip() and not n.desc.strip()
                and not ui._inner_label(n)):  # a Compose TextField shows its label / placeholder as a child
            # A label next to the field (a TextView sibling) is not linked for TalkBack either.
            out.append(Finding("input-no-label", "mid", "入力欄にヒントもラベルもない（空のとき何を入れるか分からない）",
                               n, n.rid_short or n.short_cls))

    # 4. overlapping targets (not nested): a tap meant for one can land on the other
    seen = set()
    for i, a in enumerate(controls):
        for b in controls[i + 1:]:
            if a in _ancestors(b) or b in _ancestors(a):
                continue
            if (_in_scroller(a) is None) != (_in_scroller(b) is None):
                continue  # a floating button over scrolling rows is meant to cover them
            inter = _overlap(a.bounds, b.bounds)
            small = min(_area(a.bounds), _area(b.bounds))
            if small and inter / small > 0.3:
                key = (id(a), id(b))
                if key in seen:
                    continue
                seen.add(key)
                la, lb = _label(a) or a.rid_short, _label(b) or b.rid_short
                out.append(Finding("overlap", "mid", f"押せる要素が重なっている: 「{ui._clip(la)}」と「{ui._clip(lb)}」",
                                   b, lb, detail={"other": la, "other_bounds": list(a.bounds),
                                                  "share": round(inter / small, 2)}))

    # 5. the same label on different controls outside lists: a screen reader cannot tell them apart
    by_label = {}
    for n in controls:
        if _in_scroller(n):
            continue
        lab = _label(n)
        if lab:
            by_label.setdefault(lab, []).append(n)
    for lab, ns in by_label.items():
        if len(ns) > 1:
            out.append(Finding("dup-label", "low", f"同じラベル「{ui._clip(lab)}」の操作要素が {len(ns)} 個（読み上げで区別できない）",
                               ns[1], lab, detail={"count": len(ns)}))

    for f in out:
        f.elem = _elem_no(screen, f.node)
    return out


# --- contrast ---------------------------------------------------------------------------------

def _lin(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def luminance(rgb):
    r, g, b = rgb[:3]
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast_ratio(l1, l2):
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def estimate_contrast(img, box):
    """(ratio, fg, bg) for the text inside box, or None. Background = the most common colour;
    text = the colour farthest from it that still covers a few percent of the box (anti-aliased
    edges are skipped that way)."""
    x1, y1, x2, y2 = (int(v) for v in box)
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(img.width, x2), min(img.height, y2)
    if x2 - x1 < 6 or y2 - y1 < 6:
        return None
    crop = img.crop((x1, y1, x2, y2)).convert("RGB")
    k = min(1.0, 160 / max(crop.width, crop.height))
    if k < 1:
        crop = crop.resize((max(1, round(crop.width * k)), max(1, round(crop.height * k))))
    # Quantize to 4 bits per channel so anti-aliasing noise falls into a few buckets; each bucket's
    # colour is the mean of its pixels.
    counts, sums = {}, {}
    for p in crop.getdata():
        q = (p[0] >> 4, p[1] >> 4, p[2] >> 4)
        counts[q] = counts.get(q, 0) + 1
        s = sums.setdefault(q, [0, 0, 0])
        s[0] += p[0]
        s[1] += p[1]
        s[2] += p[2]
    total = sum(counts.values())
    bg_q, bg_n = max(counts.items(), key=lambda kv: kv[1])
    if bg_n / total > 0.985:
        return None  # one flat colour: no text drawn here (or it is not on screen)
    mean = lambda q: tuple(round(v / counts[q]) for v in sums[q])
    bg = mean(bg_q)
    lbg = luminance(bg)
    # Candidates: buckets with at least 2% of the pixels (thin strokes still reach that), farthest first.
    cands = sorted((q for q, n in counts.items() if q != bg_q and n / total >= 0.02),
                   key=lambda q: abs(luminance(mean(q)) - lbg), reverse=True)
    if not cands:
        return None
    fg = mean(cands[0])
    return contrast_ratio(luminance(fg), lbg), fg, bg


def check_contrast(screen, img, package=None):
    """img is the full-resolution screenshot (device pixels, same as the tree's bounds)."""
    out = []
    for n in screen.all_nodes():
        if not n.text.strip() or n.children or not n.enabled or ui._is_input(n):
            continue
        if package and n.pkg and n.pkg != package:
            continue
        est = estimate_contrast(img, n.bounds)
        if not est:
            continue
        ratio, fg, bg = est
        # The tree does not say the text size, so hold every text to the normal-text level and say so.
        if ratio < CONTRAST_TEXT:
            sev = "high" if ratio < CONTRAST_LARGE else "mid"
            hexc = lambda c: "#%02x%02x%02x" % c
            out.append(Finding("contrast", sev,
                               f"文字のコントラスト {ratio:.1f}:1（基準 4.5:1、18sp 以上の大きい文字なら 3:1。"
                               f"文字 {hexc(fg)} / 背景 {hexc(bg)}、スクショからの推定）",
                               n, n.text.strip(), detail={"ratio": round(ratio, 2), "fg": hexc(fg), "bg": hexc(bg)}))
    for f in out:
        f.elem = _elem_no(screen, f.node)
    return out


# --- code locations ---------------------------------------------------------------------------

_SKIP_DIRS = {".git", "build", ".gradle", ".dp", "node_modules", ".idea", "out"}


def _rg(pattern, root, globs, fixed=False, limit=20):
    if shutil.which("rg"):
        cmd = ["rg", "-n", "--no-heading", "-m", "3", "--max-columns", "160"]
        for d in _SKIP_DIRS:
            cmd += ["-g", f"!{d}/"]
        for g in globs:
            cmd += ["-g", g]
        cmd += (["-F"] if fixed else []) + ["-e", pattern]
        cmd.append(str(root))
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return []
        return p.stdout.splitlines()[:limit]
    # Fallback without ripgrep: a plain walk.
    rx = re.compile(re.escape(pattern) if fixed else pattern)
    exts = tuple(g.lstrip("*") for g in globs)
    hits = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for fn in files:
            if exts and not fn.endswith(exts):
                continue
            path = Path(dirpath) / fn
            try:
                for no, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{path}:{no}:{line.strip()[:160]}")
                        if len(hits) >= limit:
                            return hits
            except OSError:
                continue
    return hits


def _rel_hit(hit, root):
    """"path:line:text" with the path relative to the repository and the text trimmed."""
    try:
        path, no, text = hit.split(":", 2)
        return f"{Path(path).resolve().relative_to(Path(root).resolve())}:{no}:{text.strip()}"
    except (ValueError, OSError):
        return hit


_SRC = ["*.kt", "*.java", "*.xml"]


def locate(root, rid="", label="", limit=3):
    """Lines in the app's repository that probably make this element: its id first (XML id, R.id,
    Compose testTag), then its text (string resource name and its uses, or a literal)."""
    root = Path(root)
    if not root.exists():
        return []
    hits = []
    if rid:
        name = re.escape(rid)
        hits += _rg(rf'@\+?id/{name}\b|R\.id\.{name}\b|testTag\(\s*"{name}"', root, _SRC)
    if label and len(hits) < limit:
        text = label.split(", ")[0].strip()
        if 1 < len(text) <= 60:
            # string resources whose value is exactly the label
            res = _rg(rf">{re.escape(text)}</string>", root, ["*.xml"])
            names = []
            for h in res:
                m = re.search(r'name="([^"]+)"', h)
                if m and m.group(1) not in names:
                    names.append(m.group(1))
            for nm in names[:2]:
                hits += _rg(rf"R\.string\.{re.escape(nm)}\b|@string/{re.escape(nm)}\b", root, _SRC)
            if not names:
                hits += _rg(f'"{text}"', root, ["*.kt", "*.java"], fixed=True)
            hits += res[:1]
    # The app's own code first; tests, previews and generated files last. One line per file.
    def rank(h):
        low = h.lower()
        return (2 if re.search(r"/(test|androidtest|testfixtures)/", low) else
                1 if "preview" in low or "/res/values" in low else 0)
    out, files = [], set()
    for h in sorted((_rel_hit(h, root) for h in hits), key=rank):
        f = h.split(":", 1)[0]
        if f in files:
            continue
        files.add(f)
        out.append(h)
        if len(out) >= limit:
            break
    return out


# --- running --------------------------------------------------------------------------------

def run(screen, img, density, package=None, repo=None, contrast=True):
    findings = check_tree(screen, density, package)
    if contrast and img is not None:
        findings += check_contrast(screen, img, package)
    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], f.node.bounds[1], f.node.bounds[0]))
    for i, f in enumerate(findings, 1):
        f.i = i
        if repo:
            f.code = locate(repo, f.node.rid_short, f.label if f.rule not in ("no-label",) else "")
    return findings


def summary(findings):
    c = {"high": 0, "mid": 0, "low": 0}
    for f in findings:
        c[f.severity] += 1
    return c


def render(findings, scale, max_lines=30):
    lines = []
    for f in findings:
        x1, y1, x2, y2 = f.node.bounds
        where = f"[{f.elem}]" if f.elem else f"@{round((x1 + x2) / 2 * scale)},{round((y1 + y2) / 2 * scale)}"
        lines.append(f"#{f.i} {SEVERITY_JA[f.severity]} {f.rule} {where} {f.message}")
        for c in f.code[:2]:
            lines.append(f"     {c}")
    if len(lines) > max_lines:
        cut = len(lines) - max_lines
        lines = lines[:max_lines] + [f"(+{cut} 行省略。audit.json に全部)"]
    return lines


def mark(img_small, findings, scale):
    """Boxes numbered by finding (#n), coloured by severity."""
    from PIL import ImageDraw
    from .shot import _font
    d = ImageDraw.Draw(img_small)
    f = _font(13)
    colors = {"high": (220, 30, 30), "mid": (230, 140, 0), "low": (30, 110, 220)}
    for fd in findings:
        x1, y1, x2, y2 = (round(v * scale) for v in fd.node.bounds)
        c = colors[fd.severity]
        d.rectangle([x1, y1, max(x1 + 1, x2 - 1), max(y1 + 1, y2 - 1)], outline=c, width=2)
        label = f"#{fd.i}"
        tw = d.textlength(label, font=f)
        ty = max(0, y1 - 16)
        d.rectangle([x1, ty, x1 + tw + 6, ty + 16], fill=c)
        d.text((x1 + 3, ty + 1), label, fill=(255, 255, 255), font=f)
    return img_small


def save_json(path, screen, findings, density, shot_rel, note=None):
    data = {"note": note, "activity": screen.activity, "package": screen.package, "hash": screen.hash,
            "size": [screen.width, screen.height], "rotation": screen.rotation, "density": density,
            "shot": shot_rel, "summary": summary(findings), "findings": [f.to_dict() for f in findings]}
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1))
