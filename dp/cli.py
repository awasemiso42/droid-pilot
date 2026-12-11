"""dp: commands. Each returns a Result whose first line is OK / NG / BLOCKED."""
import argparse
import contextlib
import fcntl
import json
import math
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import (actions, audit, build as buildmod, config, emu, flow as flowmod, ime, inject, javabuild, logs,
               perf, record, safety, shot, trace, ui)
from .device import Device, select
from .adb import list_devices
from .out import Blocked, Fail, Result, ok, ng, OK, NG, BLOCKED
from .state import State, rel

RESOLVE_WAIT_IN_FLOW = 5.0


class Ctx:
    def __init__(self, args):
        self.args = args
        self.app = config.find_app(getattr(args, "app", None))
        self.state = State(self.app)
        self._dev = None
        self.in_flow = False
        self.flow_yes = False

    @property
    def dev(self) -> Device:
        if self._dev is None:
            self._dev = select(getattr(self.args, "serial", None))
        return self._dev

    @property
    def dstate(self) -> dict:
        return self.state.dev(self.dev.serial)

    def need_app(self):
        if not self.app:
            names = ", ".join(config.apps())
            raise Fail("アプリが決まりません。-a で選ぶか、アプリのリポジトリの中で実行してください", [f"アプリ: {names}"])
        return self.app

    def capture(self, store=True) -> ui.Screen:
        sc = ui.capture(self.dev)
        if store:
            self.dstate["screen"] = sc.to_state()
            self.dstate["screen_t"] = time.time()
        return sc

    def step(self, desc: str):
        """Numbers the step and writes a marker into logcat. Returns (n, device time)."""
        n = self.state.next_step()
        msg = f"step {n}: {desc}"[:200]
        out = self.dev.adb.sh(f"log -t DP {shlex.quote(msg)}; date +%s.%N", timeout=10).strip()
        # Android 7-8 toybox prints "%N" as a literal, so take whatever number the line starts with
        m = re.match(r"\d+(?:\.\d+)?", out.splitlines()[-1].strip()) if out else None
        dev_t = float(m.group()) if m else None
        return n, dev_t

    def journal(self, n, cmd, res: Result, dev_t=None, **extra):
        self.state.journal({"n": n, "cmd": cmd, "status": res.first_line().split()[0],
                            "dev": self._dev.serial if self._dev else None,
                            "app": self.app.name if self.app else None, "dev_t": dev_t,
                            "flow": self.in_flow, **extra})


# --- helpers ---------------------------------------------------------------------

def _since_launch(ctx):
    t = ctx.dstate.get("launch_t")
    return t


def _resolve(ctx, screen: ui.Screen, target: str):
    """(node or None, device x, y, stable selector, note). Waits a little inside flows."""
    kind, *rest = ui.parse_target(target)
    s = screen.scale
    if kind == "index":
        i = rest[0]
        prev = ctx.dstate.get("screen")
        if not prev:
            raise Fail("番号を使う前に dp screen で画面を見てください")
        if not 1 <= i <= len(prev["elems"]):
            raise Fail(f"[{i}] はありません（前の画面は {len(prev['elems'])} 個）")
        old = prev["elems"][i - 1]
        note = ""
        if prev["hash"] == screen.hash and i <= len(screen.elems):
            e = screen.elems[i - 1]
        else:
            cand = [e for e in screen.elems if (e.kind, e.label, e.node.rid) == (old["kind"], old["label"], old["rid"])]
            if not cand:
                raise Fail(f"stale: [{i}] {old['kind']} 「{old['label']}」は今の画面にありません。dp screen で見直してください")
            ox = (old["bounds"][0] + old["bounds"][2]) / 2
            oy = (old["bounds"][1] + old["bounds"][3]) / 2
            e = min(cand, key=lambda c: abs(c.center[0] - ox) + abs(c.center[1] - oy))
            note = f"（画面が変わっていたので「{e.label}」を探し直しました）"
        x, y = e.center
        return e.node, x, y, ui.stable_selector(screen, e), note
    if kind == "point":
        x, xp, y, yp = rest
        dx = x / 100 * screen.width if xp else x / s
        dy = y / 100 * screen.height if yp else y / s
        dx, dy = int(min(max(dx, 0), screen.width - 1)), int(min(max(dy, 0), screen.height - 1))
        node = ui.node_at(screen, dx, dy)
        sel = target if xp else f"@{100 * dx / screen.width:.1f}%,{100 * dy / screen.height:.1f}%"
        return node, dx, dy, sel, ""
    value, nth = rest
    deadline = time.time() + (RESOLVE_WAIT_IN_FLOW if ctx.in_flow else 0)
    while True:
        nodes = ui.find(screen, kind, value)
        if len(nodes) >= nth or time.time() >= deadline:
            break
        time.sleep(0.8)
        screen = ctx.capture()
    if len(nodes) < nth:
        near = [e.label for e in screen.elems if e.label and value.casefold()[:2] in e.label.casefold()][:5]
        raise Fail(f"{kind}:{value} が見つかりません" + (f"（{nth} 番目）" if nth > 1 else ""),
                   [f"近いもの: {' / '.join(near)}"] if near else ["dp screen で今の画面を見てください"])
    node = nodes[nth - 1]
    x, y = node.center
    note = f"（{len(nodes)} 件一致、{nth} 番目）" if len(nodes) > 1 else ""
    sel = ui.q(f"{kind}:{value}" + (f"#{nth}" if nth > 1 else ""))
    return node, x, y, sel, note


def _act(ctx, verb, target, do, yes=False, extra_cmd=""):
    """Common path for actions that press somewhere: resolve, check, mark, act, summarize."""
    ctx.need_app()
    dev = ctx.dev
    before = ctx.capture(store=False)
    prev = ctx.dstate.get("screen")
    node, x, y, sel, note = _resolve(ctx, before, target)
    safety.check_unlocked(dev)
    approved = safety.check_press(dev, ctx.app, before, node, yes=yes or ctx.flow_yes)
    cmd = f"{verb} {sel}{extra_cmd}"
    n, dev_t = ctx.step(cmd)
    t0 = time.time()
    do(x, y)
    by_position = ui.parse_target(target)[0] in ("index", "point")
    head = f"{verb} [{target}]" if target.isdigit() else f"{verb} {target}" if by_position else cmd
    return _after(ctx, n, cmd, dev_t, t0, prev or before.to_state(), note, approved=approved,
                  label=_label_of(before, node) if by_position else "", head=head)


def _label_of(screen, node):
    e = ui.elem_for(screen, node) if node is not None else None
    return f' "{e.label}"' if e is not None and e.label else ""


def _after(ctx, n, cmd, dev_t, t0, before_state, note="", approved="", label="", extra=None, head=None):
    time.sleep(0.3)
    try:
        after = ctx.capture()
        lines = actions.summarize(before_state, after, time.time() - t0)
    except ui.IdleError:
        lines = [f"→ 画面が動き続けているため UI ツリーなし（{time.time() - t0:.1f}s）。dp shot で確認を"]
    if extra:
        lines.insert(0, extra)
    if approved:
        lines.append(f"人の確認済み: {approved}")
    res = ok(f"{head or cmd}{label} {note}".rstrip(), lines)
    ctx.journal(n, cmd, res, dev_t, approved=approved or None)
    return res


# --- commands ----------------------------------------------------------------------

def c_devices(ctx, a):
    lines = []
    for d in list_devices():
        if d["state"] != "device":
            lines.append(f"  {d['serial']}  {d['state']}")
            continue
        dev = Device(d["serial"], d.get("model", "").replace("_", " "))
        hint = "  （テスト用なら人が dp register で登録）" if dev.kind == "safe" else ""
        lines.append(f"  {dev.serial}  {dev.kind:<4}  {dev.model or dev.prop('ro.product.model')}  "
                     f"API {dev.api}  {dev.abi}{hint}")
    if not lines:
        return ng("端末がつながっていません。タブレットを USB でつなぎ、画面で USB デバッグを許可してください")
    return ok(f"{len(lines)} 台", lines)


def c_doctor(ctx, a):
    lines, bad = [], 0

    def add(good, text):
        nonlocal bad
        lines.append(("ok " if good else "NG ") + text)
        bad += 0 if good else 1

    p = subprocess.run([config.adb_path(), "version"], capture_output=True, text=True)
    add(p.returncode == 0, "adb " + (p.stdout.splitlines()[1] if p.returncode == 0 else config.adb_path()))
    mem = _mem_available_gb()
    add(mem >= 2, f"PC の空きメモリ {mem:.1f} GB" + ("（2 GB 未満。使っていない Gradle デーモンを止めて）" if mem < 2 else ""))
    try:
        dev = ctx.dev
    except Fail as e:
        add(False, e.msg)
        return Result(f"{bad} 件の問題", lines, NG)
    add(True, f"端末 {dev.label()}  ABI {dev.abi}")
    why = dev.locked()
    add(not why, "画面ロック: " + (why or "なし"))
    t0 = time.time()
    try:
        sc = ctx.capture()
        add(True, f"UI ツリー {time.time() - t0:.1f}s（{len(sc.elems)} 要素、前面 {sc.package}）")
    except Fail as e:
        add(False, f"UI ツリー: {e.msg}")
    if dev.kind in safety.OPS["install"]:
        have = ime.installed_version(dev)
        want = javabuild.source_hash(ime.PROJECT)
        kb = "入っている" if have == want else ("古い（dp setup で更新）" if have else "まだ無し（人が端末の前で dp setup）")
        lines.append(f"-- dp のキーボード（日本語の入力）: {kb}")
    probe = dev.adb.sh("logcat -d -t 1 --uid=1000 2>&1 | head -2", timeout=10)
    add(True, "logcat --uid " + ("使えない（pid で絞ります）" if "nrecognized" in probe or "invalid" in probe else "使える"))
    if ctx.app:
        app = ctx.app
        info = _installed(dev, app.package)
        if info:
            add(True, f"{app.name}: 入っている {info.get('name', '?')} (versionCode {info.get('code', '?')})"
                      + ("、debuggable" if info.get("debuggable") else "、debuggable でない"))
        else:
            add(True, f"{app.name}: まだ入っていない")
        apk = buildmod.find_apk(app, dev.abi)
        if apk:
            age = (time.time() - apk.stat().st_mtime) / 3600
            add(True, f"APK {rel(apk)}（{age:.1f} 時間前）")
        else:
            add(True, "APK まだ無し（dp build）")
        lines.append("-- probe: 未対応（第 2 段階）")
    return Result("問題なし" if not bad else f"{bad} 件の問題", lines, OK if not bad else NG)


def _mem_available_gb():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return 99.0


def _installed(dev, package):
    out = dev.adb.sh(f"dumpsys package {shlex.quote(package)} | grep -E 'versionCode=|versionName=|pkgFlags=' | head -3",
                     timeout=15)
    if "versionCode" not in out:
        return None
    m = re.search(r"versionCode=(\d+)", out)
    n = re.search(r"versionName=(\S+)", out)
    return {"code": int(m.group(1)) if m else None, "name": n.group(1) if n else None,
            "debuggable": "DEBUGGABLE" in out}


def c_build(ctx, a):
    app = ctx.need_app()
    good, took, errors, log = buildmod.run(app, ctx.state.run_dir("build"))
    if good:
        return ok(f"build {took:.0f}s", data={"log": str(log)})
    lines = errors[:buildmod.MAX_ERRORS]
    if len(errors) > buildmod.MAX_ERRORS:
        lines.append(f"(+{len(errors) - buildmod.MAX_ERRORS} 件)")
    lines.append(f"全文: {rel(log)}")
    return ng(f"build {took:.0f}s  エラー {len([e for e in errors if not e.startswith('（')])} 件", lines)


def c_install(ctx, a):
    app = ctx.need_app()
    dev = ctx.dev
    safety.require(dev, "install")
    apk = Path(a.apk) if getattr(a, "apk", None) else buildmod.find_apk(app, dev.abi)
    if not apk or not apk.exists():
        return ng("APK がありません。dp build でビルドしてください", [f"探した場所: {', '.join(app.apk)}"])
    new_code, new_name = buildmod.apk_info(apk, config.sdk_dir())
    cur = _installed(dev, app.package)
    flags = ["-r", "-t"]
    notes = []
    if cur and new_code is not None and cur.get("code") is not None and new_code < cur["code"]:
        safety.require(dev, "reinstall")
        flags.append("-d")
        notes.append(f"versionCode が下がるので -d（{cur['code']} → {new_code}）")
    if getattr(a, "reinstall", False):
        safety.require(dev, "reinstall")
        dev.adb.run("uninstall", app.package, timeout=60)
        notes.append("入れ直し（データは消えました）")
    n, dev_t = ctx.step(f"install {apk.name}")
    t0 = time.time()
    p = dev.adb.run("install", *flags, str(apk), timeout=600)
    out = (p.stdout + p.stderr).strip()
    took = time.time() - t0
    if "Success" not in out:
        m = re.search(r"(INSTALL_[A-Z_]+)[^\n\]]*", out)
        why = m.group(0) if m else out.splitlines()[-1] if out else "?"
        hint = []
        if "UPDATE_INCOMPATIBLE" in why:
            hint.append("署名が違います。dp install --reinstall で入れ直せます（データが消えます）"
                        if dev.kind != "safe" else "署名が違います。人に聞いてください")
        if "USER_RESTRICTED" in why:
            hint.append("端末に「USB経由でインストール」の確認が出ます。人が端末の前で同じコマンドを実行し、"
                        "「インストール」を押してください（数秒で「拒否」になります）")
        if "NO_MATCHING_ABIS" in why:
            hint.append(f"この APK は端末の ABI（{dev.abi}）に合いません")
        res = ng(f"install {why[:120]}", hint)
        ctx.journal(n, "install", res, dev_t)
        return res
    ver = f"{new_name or '?'} (versionCode {new_code})" if new_code is not None else apk.name
    res = ok(f"install {ver} → {dev.serial}（{took:.0f}s）", notes)
    ctx.journal(n, "install", res, dev_t)
    return res


def _launch_activity(dev, app):
    if app.launch:
        return app.launch if "/" in app.launch else f"{app.package}/{app.launch}"
    out = dev.adb.sh(f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {app.package}",
                     timeout=15)
    last = [l.strip() for l in out.splitlines() if "/" in l]
    if not last:
        raise Fail(f"{app.package} の起動画面が見つかりません（入っていますか？）")
    return last[-1]


def c_setup(ctx, a):
    """Builds dp's device helpers and puts them on the device. Run by a person at the device:
    some phones ask to confirm the keyboard install on screen."""
    dev = ctx.dev
    lines = []
    jar = inject.build()
    lines.append(f"線を引く補助  {jar.name}（端末には最初に描くときに送ります）")
    if dev.kind not in safety.OPS["install"]:
        lines.append("dp のキーボード  入れません（safe 端末。日本語の入力は emu / test 端末だけ）")
        return ok(f"setup {dev.serial} ({dev.kind})", lines)
    t0 = time.time()
    ime.ensure(dev)
    lines.append(f"dp のキーボード  入っています（{ime.installed_version(dev)}、{time.time() - t0:.0f}s）")
    return ok(f"setup {dev.serial} ({dev.kind})", lines)


def c_launch(ctx, a):
    app = ctx.need_app()
    dev = ctx.dev
    target = getattr(a, "target", None)
    if target and "://" in target:
        start = f"am start -W -a android.intent.action.VIEW -d {shlex.quote(target)} {app.package}"
        cmd = f"launch {shlex.quote(target)}"
    else:
        comp = (f"{app.package}/{target}" if target else _launch_activity(dev, app))
        start = f"am start -W -n {shlex.quote(comp)}"
        cmd = f"launch {target}" if target else "launch"
    n, dev_t = ctx.step(cmd)
    ctx.dstate["launch_t"] = dev_t
    t0 = time.time()
    out = dev.adb.sh(start, timeout=60)
    if "Error" in out or "Exception" in out:
        res = ng(f"{cmd}: 起動できません", [l for l in out.splitlines() if "Error" in l or "Exception" in l][:3])
        ctx.journal(n, cmd, res, dev_t)
        return res
    m = re.search(r"TotalTime: (\d+)", out)
    took = f" {int(m.group(1)) / 1000:.1f}s" if m else ""
    res = _after(ctx, n, cmd, dev_t, t0, None)
    res.head = f"{cmd}{took}"
    return res


def c_stop(ctx, a):
    app = ctx.need_app()
    n, dev_t = ctx.step("stop")
    ctx.dev.adb.sh(f"am force-stop {app.package}", timeout=15)
    res = ok(f"stop {app.name}")
    ctx.journal(n, "stop", res, dev_t)
    return res


def c_reset(ctx, a):
    app = ctx.need_app()
    safety.require(ctx.dev, "clear")
    n, dev_t = ctx.step("reset")
    out = ctx.dev.adb.sh(f"pm clear {app.package}", timeout=30).strip()
    res = ok(f"reset {app.name}（データを消しました）") if "Success" in out else ng(f"reset: {out[:120]}")
    ctx.journal(n, "reset", res, dev_t)
    return res


def c_up(ctx, a):
    app = ctx.need_app()
    dev = ctx.dev
    lines = [f"端末 {dev.label()}"]
    if not a.no_build:
        r = c_build(ctx, a)
        if not r.ok:
            return r
        lines.append(f"build    ok {r.head.split()[-1]}")
    if not a.no_install:
        a.apk = None
        a.reinstall = False
        r = c_install(ctx, a)
        if not r.ok:
            r.lines = lines + r.lines
            return r
        lines.append("install  ok " + r.head.split(" ", 1)[1])
        lines += ["         " + x for x in r.lines]
    a.target = None
    r = c_launch(ctx, a)
    if not r.ok:
        r.lines = lines + r.lines
        return r
    lines.append(f"launch   ok {r.head.split(' ', 1)[1] if ' ' in r.head else ''}".rstrip())
    sc = ctx.dstate.get("screen", {})
    lines.append(f"screen   {sc.get('activity', '?')}  {sc.get('width')}x{sc.get('height')} "
                 f"rot{sc.get('rotation')}  #{sc.get('hash')}")
    lines += r.lines
    if a.shot:
        lines.append("shot: " + _save_shot(ctx, mark_elems=True))
    time.sleep(1.0)
    mine, crashes, anr, markers, dropped = logs.collect(dev, app.package, ctx.dstate.get("launch_t"),
                                                        config.log_ignore())
    log_lines, counts = logs.report(mine, crashes, anr, markers, app.code)
    if counts["crash"] or counts["anr"] or counts["E"]:
        lines.append(f"log      crash {counts['crash']}、ANR {counts['anr']}、エラー {counts['E']}"
                     f"{_noise_note(dropped, '（', '）')}")
        lines += ["  " + l for l in log_lines[:12]]
        return Result(f"up {app.name}（起動後にエラーあり）", lines, NG)
    lines.append(f"log      エラーなし（警告 {counts['W']}{_noise_note(dropped, '、')}）")
    return ok(f"up {app.name} → {dev.serial} ({dev.kind})", lines)


def _save_shot(ctx, mark_elems=False, grid=False, region=None) -> str:
    img = shot.grab(ctx.dev)
    path = ctx.state.next_shot()
    if region:
        x, y, w, h = region
        sc_w, sc_h = img.size
        s = ui.scale_for(sc_w, sc_h)
        box = [round(x / s), round(y / s), round((x + w) / s), round((y + h) / s)]
        crop = img.crop(box)
        k = min(1.0, ui.SHOT_EDGE / max(crop.size))
        if k < 1:
            crop = crop.resize((round(crop.width * k), round(crop.height * k)))
        crop.save(path)
        per = crop.width / w
        return (f"{rel(path)} {crop.width}x{crop.height}（shot 座標 {x},{y} から {w}x{h} を切り抜き。"
                f"画像の 1px = shot {1 / per:.2f}）")
    small, s = shot.to_shot(img)
    if mark_elems:
        sc = ctx.dstate.get("screen")
        live = ctx.capture() if not sc else None
        elems = live.elems if live else [_ElemView(d) for d in sc["elems"]]
        shot.mark(small, elems, s)
    if grid:
        shot.grid(small)
    small.save(path)
    what = "（番号入り）" if mark_elems else ""
    what += "（目盛り入り）" if grid else ""
    return f"{rel(path)} {small.width}x{small.height}{what}"


class _ElemView:
    """A stored element, enough for drawing marks."""

    def __init__(self, d):
        self.i, self.kind, self.label = d["i"], d["kind"], d["label"]
        self.bounds = tuple(d["bounds"])


def c_screen(ctx, a):
    dev = ctx.dev
    try:
        sc = ctx.capture()
    except ui.IdleError as e:
        path = _save_shot(ctx, grid=a.grid)
        return ng(e.msg, [f"shot: {path}"])
    elems = sc.elems
    if a.find:
        f = a.find.casefold()
        elems = [e for e in elems if f in e.label.casefold() or f in e.node.rid.casefold()]
    lines = ui.render(elems, sc.scale, all_=a.all or bool(a.find), bounds=a.bounds)
    if not lines:
        lines = ["（表示できる要素がありません。キャンバスだけの画面なら dp shot --grid）"]
    if a.shot or a.mark or a.grid:
        lines.append("shot: " + _save_shot(ctx, mark_elems=a.mark, grid=a.grid))
    head = sc.header(ctx.app.package if ctx.app else None)
    return ok(head, lines)


def c_shot(ctx, a):
    region = None
    if a.region:
        region = _shot_box(a.region)
    if a.mark:
        ctx.capture()
    return ok("shot " + _save_shot(ctx, mark_elems=a.mark, grid=a.grid, region=region))


def _audit_since(spec):
    """'all', or 90s / 30m / 2h back from now. Returns an epoch time."""
    if not spec or spec == "all":
        return 0.0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh])", spec)
    if not m:
        raise Fail("--since は all か 90s / 30m / 2h")
    return time.time() - float(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def _audit_report(ctx, a):
    """Merges the audits of a sweep into one list: the same problem on the same element counts once,
    with every screen and look (dark, font, rotate) it showed up in."""
    since = _audit_since(a.since)
    runs = sorted((ctx.state.dir / "runs").glob("*/audit.json"))
    merged, used = {}, 0
    for path in runs:
        if path.stat().st_mtime < since:
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        used += 1
        where = data.get("note") or data.get("activity") or "?"
        for f in data.get("findings", []):
            key = (f["rule"], data.get("activity"), f.get("rid") or f.get("label"))
            m = merged.setdefault(key, {**f, "activity": data.get("activity"), "seen": [], "shots": []})
            if audit.SEVERITY_ORDER[f["severity"]] < audit.SEVERITY_ORDER[m["severity"]]:
                m["severity"], m["message"] = f["severity"], f["message"]
            if where not in m["seen"]:
                m["seen"].append(where)
            if data.get("shot") and data["shot"] not in m["shots"]:
                m["shots"].append(data["shot"])
            for c in f.get("code", []):
                if c not in m["code"]:
                    m["code"].append(c)
    if not used:
        return ng("まとめる audit がありません", ["画面ごとに dp audit を実行してから dp audit report"])
    items = sorted(merged.values(), key=lambda m: (audit.SEVERITY_ORDER[m["severity"]], m["activity"] or "", m["rule"]))
    out_dir = ctx.state.run_dir("audit-report")
    md = [f"# dp audit のまとめ（{used} 回分）", "",
          "| # | 重さ | 種類 | 画面 | 要素 | 内容 | 出た場所 | コード |", "|---|---|---|---|---|---|---|---|"]
    esc = lambda t: str(t).replace("|", "\\|").replace("\n", " ")
    for i, m in enumerate(items, 1):
        code = "<br>".join(esc(c) for c in m["code"][:2])
        md.append(f"| {i} | {audit.SEVERITY_JA[m['severity']]} | {m['rule']} | {esc(m['activity'] or '')} | "
                  f"{esc(ui._clip(m.get('label') or m.get('rid') or ''))} | {esc(m['message'])} | "
                  f"{esc('、'.join(m['seen']))} | {code} |")
    (out_dir / "findings.md").write_text("\n".join(md) + "\n")
    (out_dir / "findings.json").write_text(json.dumps(items, ensure_ascii=False, indent=1))
    c = {"high": 0, "mid": 0, "low": 0}
    for m in items:
        c[m["severity"]] += 1
    lines = [f"{audit.SEVERITY_JA[m['severity']]} {m['rule']} {m['activity']}: {m['message']}（{len(m['seen'])} か所）"
             for m in items[:20]]
    if len(items) > 20:
        lines.append(f"(+{len(items) - 20} 件。findings.md に全部)")
    lines.append(f"表: {rel(out_dir / 'findings.md')}")
    return ok(f"audit report {used} 回分 → {len(items)} 件（高 {c['high']}・中 {c['mid']}・低 {c['low']}）", lines)


def c_audit(ctx, a):
    """Reads the current screen and lists problems a user would hit. Changes nothing on the device."""
    if a.what == "report":
        return _audit_report(ctx, a)
    dev = ctx.dev
    try:
        sc = ctx.capture()
    except ui.IdleError as e:
        return ng(e.msg, [f"shot: {_save_shot(ctx)}"])
    img = None if a.no_contrast else shot.grab(dev)
    try:
        density = dev.density()
    except Fail:
        density = 160
    notes = []
    if img is not None and img.size != (sc.width, sc.height):
        notes.append(f"スクショ {img.width}x{img.height} と画面 {sc.width}x{sc.height} が合わないため、コントラストは見ていません")
        img = None
    package = ctx.app.package if ctx.app else sc.package
    if sc.package and package and sc.package != package:
        notes.append(f"前面は {sc.package}（対象アプリの外）です。そのアプリの要素だけを見ています")
        package = sc.package
    repo = None if a.no_code or not ctx.app else ctx.app.repo
    findings = audit.run(sc, img, density, package=package, repo=repo, contrast=img is not None)
    if a.min:
        findings = [f for f in findings if audit.SEVERITY_ORDER[f.severity] <= audit.SEVERITY_ORDER[a.min]]
        for i, f in enumerate(findings, 1):
            f.i = i
    run_dir = ctx.state.run_dir("audit")
    small, s = shot.to_shot(img if img is not None else shot.grab(dev))
    audit.mark(small, findings, s)
    shot_path = run_dir / "audit.png"
    small.save(shot_path)
    audit.save_json(run_dir / "audit.json", sc, findings, density, rel(shot_path), note=a.note)
    c = audit.summary(findings)
    head = f"audit {sc.header(ctx.app.package if ctx.app else None)}  高 {c['high']}・中 {c['mid']}・低 {c['low']}"
    lines = notes + (audit.render(findings, sc.scale) or ["機械的に見つかる問題はありません（見た目と使い勝手は shot を見て判断）"])
    lines.append(f"shot: {rel(shot_path)}（#番号入り、density {density}）")
    return ok(head, lines)


def c_tap(ctx, a):
    return _act(ctx, "tap", a.target, lambda x, y: actions.tap(ctx.dev.adb, x, y), yes=a.yes)


def c_long(ctx, a):
    extra = f" --ms {a.ms}" if a.ms != 800 else ""
    return _act(ctx, "long", a.target, lambda x, y: actions.long_press(ctx.dev.adb, x, y, a.ms),
                yes=a.yes, extra_cmd=extra)


def c_type(ctx, a):
    ctx.need_app()
    dev = ctx.dev
    # The droid-pilot keyboard types any language. It is an install, so only on emu / test devices.
    use_ime = dev.kind in safety.OPS["install"]
    if not use_ime and (not a.text.isascii() or a.clear):
        raise Fail("safe 端末では ASCII の追記だけです（dp のキーボードを入れないため）",
                   ["日本語や --clear は emu / test 端末で使えます", safety.REGISTER_HINT])
    before = ctx.capture(store=False)
    prev = ctx.dstate.get("screen") or before.to_state()
    safety.check_unlocked(dev)
    safety.check_foreground(dev, ctx.app, before)
    node = x = y = None
    sel = ""
    approved = ""
    if a.into:
        node, x, y, sel, _ = _resolve(ctx, before, a.into)
        approved = safety.check_press(dev, ctx.app, before, node, yes=a.yes or ctx.flow_yes)
    approved = safety.check_type(before, node, yes=a.yes or ctx.flow_yes) or approved
    cmd = (f"type {ui.q(a.text)}" + (f" --into {sel}" if a.into else "") + (" --clear" if a.clear else "")
           + (" --enter" if a.enter else ""))
    if use_ime:
        ime.ensure(dev)
    n, dev_t = ctx.step(cmd)
    t0 = time.time()
    if a.into:
        actions.tap(dev.adb, x, y)
        time.sleep(0.4)
    if use_ime:
        ime.type_text(dev, a.text, clear=a.clear, enter=a.enter)
    else:
        actions.text(dev.adb, a.text)
        if a.enter:
            actions.key(dev.adb, "enter")
    return _after(ctx, n, cmd, dev_t, t0, prev, approved=approved)


def c_key(ctx, a):
    ctx.need_app()
    dev = ctx.dev
    for k in a.keys:
        actions.keycode(k)
    before = ctx.dstate.get("screen")
    safety.check_unlocked(dev)
    cmd = "key " + " ".join(a.keys)
    n, dev_t = ctx.step(cmd)
    t0 = time.time()
    for k in a.keys:
        actions.key(dev.adb, k)
    return _after(ctx, n, cmd, dev_t, t0, before)


def _region(ctx, screen, target):
    whole = (0, 0, *screen.app_area)  # no target: the app's own area (a split-screen pane), not the display
    if not target:
        return None, whole, ""
    node, x, y, sel, _ = _resolve(ctx, screen, target)
    return node, (node.bounds if node is not None else whole), sel


def c_swipe(ctx, a, scroll=False):
    ctx.need_app()
    dev = ctx.dev
    before = ctx.capture(store=False)
    prev = ctx.dstate.get("screen") or before.to_state()
    safety.check_unlocked(dev)
    safety.check_foreground(dev, ctx.app, before)
    node, box, sel = _region(ctx, before, a.on)
    finger = a.direction
    if scroll:  # content direction -> finger moves the other way
        finger = {"up": "down", "down": "up", "left": "right", "right": "left"}[a.direction]
    x1, y1, x2, y2 = box
    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
    dx, dy = int((x2 - x1) * a.dist / 2), int((y2 - y1) * a.dist / 2)
    vec = {"up": (0, dy), "down": (0, -dy), "left": (dx, 0), "right": (-dx, 0)}[finger]
    sx, sy, ex, ey = cx + vec[0], cy + vec[1], cx - vec[0], cy - vec[1]
    verb = "scroll" if scroll else "swipe"
    cmd = f"{verb} {a.direction}" + (f" --on {sel}" if a.on else "") + (f" --dist {a.dist}" if a.dist != 0.6 else "")
    n, dev_t = ctx.step(cmd)
    t0 = time.time()
    actions.swipe(dev.adb, sx, sy, ex, ey, 300)
    return _after(ctx, n, cmd, dev_t, t0, prev)


def c_scroll(ctx, a):
    if not a.to:
        if not a.direction:
            raise Fail("dp scroll down / up / left / right、または dp scroll --to 対象")
        return c_swipe(ctx, a, scroll=True)
    # Scroll until the target is on screen.
    ctx.need_app()
    kind, *rest = ui.parse_target(a.to)
    if kind in ("index", "point"):
        raise Fail("--to には text: / id: / desc: を使ってください")
    direction = a.direction or "down"
    t0 = time.time()
    n, dev_t = ctx.step(f"scroll --to {a.to}")
    for i in range(a.max + 1):
        sc = ctx.capture()
        if ui.find(sc, kind, rest[0]):
            cmd = f"scroll {direction} --to {ui.q(a.to)}"
            res = ok(f"{cmd}（{i} 回）", ui.render(sc.elems, sc.scale, max_lines=12))
            ctx.journal(n, cmd, res, dev_t)
            return res
        safety.check_foreground(ctx.dev, ctx.app, sc)
        finger = {"up": "down", "down": "up", "left": "right", "right": "left"}[direction]
        x1, y1, x2, y2 = 0, 0, *sc.app_area
        lists = [e for e in sc.elems if e.kind == "list"]
        if lists:
            x1, y1, x2, y2 = max(lists, key=lambda e: e.node.area).bounds
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        dx, dy = int((x2 - x1) * 0.3), int((y2 - y1) * 0.3)
        vec = {"up": (0, dy), "down": (0, -dy), "left": (dx, 0), "right": (-dx, 0)}[finger]
        actions.swipe(ctx.dev.adb, cx + vec[0], cy + vec[1], cx - vec[0], cy - vec[1], 300)
        time.sleep(0.3)
    res = ng(f"{a.max} 回送っても {a.to} が出ません（{time.time() - t0:.0f}s）")
    ctx.journal(n, f"scroll --to {a.to}", res, dev_t)
    return res


def _shot_box(spec):
    try:
        v = [int(float(t)) for t in spec.split(",")]
        assert len(v) == 4 and v[2] > 0 and v[3] > 0
        return v
    except (ValueError, AssertionError):
        raise Fail("x,y,w,h（shot 座標）で書いてください", [f"受け取った値: {spec}"])


def _pixels_line(pct, what):
    if pct < 0.02:
        return f"→ {what}の画素が変わっていません（効いていない？ dp shot --region で確認を）"
    return f"→ {what}の画素の変化 {pct:.1f}%"


def c_draw(ctx, a):
    ctx.need_app()
    dev = ctx.dev
    before = ctx.capture(store=False)
    prev = ctx.dstate.get("screen") or before.to_state()
    safety.check_unlocked(dev)
    safety.check_foreground(dev, ctx.app, before)
    target = a.inside
    if a.shape.startswith("in:"):
        raise Fail("dp draw 形 in:対象 の順で書いてください")
    node, box, sel = _region(ctx, before, target[3:] if target and target.startswith("in:") else target)
    if a.box:
        x, y, w, h = _shot_box(a.box)
        k = before.scale
        box = (x / k, y / k, (x + w) / k, (y + h) / k)
    if a.shape in actions.PRESETS:
        strokes = actions.preset(a.shape, box)
        what = a.shape
    else:
        strokes = actions.parse_points(a.shape, before.scale)
        what = ui.q(a.shape)
    if a.pressure is not None and not 0 < a.pressure <= 1:
        raise Fail("--pressure は 0 より大きく 1 以下で")
    cmd = (f"draw {what}" + (f" in:{sel}" if target else "") + (f" --box {a.box}" if a.box else "")
           + (" --stylus" if a.stylus else "")
           + (f" --pressure {a.pressure:g}" if a.pressure is not None else ""))
    xs = [x for pts in strokes for x, _ in pts]
    ys = [y for pts in strokes for _, y in pts]
    span = (max(0, min(xs) - 40), max(0, min(ys) - 40),
            min(before.width, max(xs) + 40), min(before.height, max(ys) + 40))
    img0 = shot.grab(dev)
    n, dev_t = ctx.step(cmd)
    t0 = time.time()
    actions.draw(dev, strokes, stylus=a.stylus, pressure=a.pressure)
    time.sleep(0.3)
    pct = shot.region_change(img0, shot.grab(dev), span)
    return _after(ctx, n, cmd, dev_t, t0, prev, extra=_pixels_line(pct, "線のまわり"),
                  note=f"（{len(strokes)} 本）")


def c_zoom(ctx, a):
    ctx.need_app()
    dev = ctx.dev
    before = ctx.capture(store=False)
    prev = ctx.dstate.get("screen") or before.to_state()
    safety.check_unlocked(dev)
    safety.check_foreground(dev, ctx.app, before)
    if a.factor <= 1:
        raise Fail("--factor は 1 より大きく（2 で 2 倍）")
    node, box, sel = _region(ctx, before, a.on)
    x1, y1, x2, y2 = box
    vertical = (y2 - y1) > (x2 - x1)
    big = 0.6 * max(x2 - x1, y2 - y1)
    small = max(80, big / a.factor)
    d0, d1 = (small, big) if a.direction == "in" else (big, small)
    cmd = f"zoom {a.direction}" + (f" --on {sel}" if a.on else "") + (f" --factor {a.factor:g}" if a.factor != 2 else "")
    img0 = shot.grab(dev)
    n, dev_t = ctx.step(cmd)
    t0 = time.time()
    actions.pinch(dev, (x1 + x2) / 2, (y1 + y2) / 2, d0, d1, vertical=vertical)
    time.sleep(0.4)
    pct = shot.region_change(img0, shot.grab(dev), box)
    return _after(ctx, n, cmd, dev_t, t0, prev, extra=_pixels_line(pct, "対象の範囲"))


def _check(ctx, cond: str, screen=None):
    """(met, description) for wait / expect conditions."""
    if cond in ("nocrash", "noanr") or cond.startswith("nolog"):
        app = ctx.need_app()
        since = ctx.dstate.get("launch_t")
        mine, crashes, anr, markers, _ = logs.collect(ctx.dev, app.package, since, config.log_ignore())
        if cond == "nocrash":
            return not crashes, f"クラッシュ {len(crashes)} 件"
        if cond == "noanr":
            return not anr, f"ANR {len(anr)} 件"
        level = cond.split(":", 1)[1] if ":" in cond else "E"
        bad = [l for l in mine if l.level in logs.LEVELS[logs.LEVELS.index(level):]]
        return not bad and not crashes, f"{level} 以上のログ {len(bad)} 行" + (
            f"（最初: {bad[0].tag}: {bad[0].msg[:80]}）" if bad else "")
    screen = screen or ctx.capture()
    if cond.startswith("activity:"):
        want = cond.split(":", 1)[1]
        return screen.activity.endswith(want), f"今は {screen.activity}"
    state = next((f for f in STATE_CONDS if cond.startswith(f + ":")), None)
    neg = cond.startswith("gone:")
    sel = cond[len(state) + 1:] if state else cond[5:] if neg else cond
    kind, *rest = ui.parse_target(sel)
    if kind in ("index", "point"):
        raise Fail("条件には text: / text~: / id: / desc: / activity: / gone: / enabled: / disabled: / "
                   "checked: / selected: / nocrash / noanr / nolog を使ってください")
    found = ui.find(screen, kind, rest[0])
    if state:
        nth = rest[1] if len(rest) > 1 else 1
        if len(found) < nth:
            return False, f"{sel} が見つかりません"
        n = found[nth - 1]
        have = {"enabled": n.enabled, "disabled": not n.enabled, "checked": n.checked,
                "selected": n.selected, "unchecked": not n.checked}[state]
        now = [w for w, v in (("押せる", n.enabled), ("チェックあり", n.checked), ("選択中", n.selected)) if v]
        return have, "今は " + ("・".join(now) or "押せない")
    return (not found) if neg else bool(found), f"{len(found)} 件"


STATE_CONDS = ("enabled", "disabled", "checked", "unchecked", "selected")


def c_wait(ctx, a):
    ctx.need_app()
    n, dev_t = ctx.step(f"wait {a.cond}")
    t0 = time.time()
    met, why = False, ""
    while True:
        try:
            met, why = _check(ctx, a.cond)
        except ui.IdleError:
            met, why = False, "画面が動き続けています"
        if met or time.time() - t0 > a.timeout:
            break
        time.sleep(0.5)
    cmd = f"wait {ui.q(a.cond)}" + (f" --timeout {a.timeout:g}" if a.timeout != 10 else "")
    if met:
        sc = ctx.dstate.get("screen")
        res = ok(f"{cmd}（{time.time() - t0:.1f}s）", [f"→ {sc.get('activity')} #{sc.get('hash')}"] if sc else [])
    else:
        res = ng(f"{cmd}: {a.timeout:g} 秒待っても満たされません（{why}）")
    ctx.journal(n, cmd, res, dev_t)
    return res


def c_expect(ctx, a):
    ctx.need_app()
    n, dev_t = ctx.step(f"expect {a.cond}")
    try:
        met, why = _check(ctx, a.cond)
    except ui.IdleError:
        met, why = False, "画面が動き続けていて UI ツリーが取れません"
    cmd = f"expect {ui.q(a.cond)}"
    res = ok(cmd) if met else ng(f"{cmd}: 満たされません（{why}）")
    ctx.journal(n, cmd, res, dev_t)
    return res


def _since(ctx, spec):
    dev = ctx.dev
    if spec in (None, "launch"):
        t = ctx.dstate.get("launch_t")
        return (t, "起動後") if t else (dev.epoch() - 120, "直近 120 秒（起動の記録なし）")
    if spec == "all":
        return None, "全部"
    m = re.fullmatch(r"(\d+)([sm])", spec)
    if m:
        sec = int(m.group(1)) * (60 if m.group(2) == "m" else 1)
        return dev.epoch() - sec, f"直近 {spec}"
    m = re.fullmatch(r"step(\d+)", spec.replace(" ", ""))
    if m:
        want = int(m.group(1))
        for e in reversed(ctx.state.read_journal()):
            if e.get("n") == want and e.get("dev_t"):
                return e["dev_t"] - 0.05, f"step {want} から"
        raise Fail(f"step {want} の時刻が記録にありません")
    raise Fail("--since は launch / step12 / 60s / 5m / all のどれか")


def c_log(ctx, a):
    app = ctx.need_app()
    since, what = _since(ctx, a.since)
    mine, crashes, anr, markers, dropped = logs.collect(ctx.dev, app.package, since,
                                                        () if a.raw else config.log_ignore())
    lines, counts = logs.report(mine, crashes, anr, markers, app.code, level=a.level, grep=a.grep)
    if a.full:
        path = ctx.state.run_dir("log") / "log.txt"
        path.write_text(logs.full_text(mine, markers))
        lines.append(f"全文: {rel(path)}")
    parts = []
    if counts["W"] and a.level == "E":
        parts.append(f"警告 {counts['W']} 行は --level W")
    if dropped:
        parts.append(f"端末のノイズ {dropped} 行は --raw")
    note = f"（{what}。" + "、".join(parts) + " で表示）" if parts else f"（{what}）"
    if counts["crash"] or counts["anr"] or counts["E"]:
        return Result(f"crash {counts['crash']}、ANR {counts['anr']}、エラー {counts['E']}{note}", lines, NG)
    return ok(f"エラーなし{note}", lines)


def _noise_note(dropped, before="", after=""):
    return f"{before}端末のノイズ {dropped} 行を除外{after}" if dropped else ""


def c_journal(ctx, a):
    entries = [e for e in ctx.state.read_journal() if e.get("n")]
    if not entries:
        return ok("記録はまだありません")
    lines = []
    for e in entries[-a.last:]:
        flag = "" if e.get("status") == "OK" else f" [{e.get('status')}]"
        src = " (flow)" if e.get("flow") else ""
        lines.append(f"{e['n']:>4} {e['cmd']}{flag}{src}")
    return ok(f"最近の {len(lines)} 件（dp flow save 名前 範囲 で手順にできます）", lines)


def c_mark(ctx, a):
    n, dev_t = ctx.step(f"mark {a.text}")
    res = ok(f"mark {n}: {a.text}")
    ctx.journal(n, f"mark {ui.q(a.text)}", res, dev_t)
    return res


def c_flow(ctx, a):
    app = ctx.need_app()
    if a.action == "list":
        items = flowmod.listing(app)
        if not items:
            return ok("手順はまだありません（dp flow save 名前 範囲）")
        return ok(f"{len(items)} 本（{rel(flowmod.flow_dir(app))}）", [f"{n}  {k} 手順  {c}" for n, k, c in items])
    if a.action == "show":
        p = flowmod.path_for(app, _one(a.names))
        return ok(rel(p), p.read_text().splitlines())
    if a.action == "save":
        name = _one(a.names)
        if not a.range:
            raise Fail("範囲が要ります（例: dp flow save 名前 31-36,38）。dp journal で番号を見られます")
        wanted = flowmod.parse_range(a.range, 0)
        by_n = {e["n"]: e for e in ctx.state.read_journal() if e.get("n")}
        steps, skipped = [], []
        for k in wanted:
            e = by_n.get(k)
            if not e:
                skipped.append(f"{k}（記録なし）")
            elif e.get("status") != "OK":
                skipped.append(f"{k}（{e.get('status')}: {e['cmd']}）")
            elif e["cmd"].split()[0] not in flowmod.STEP_COMMANDS:
                skipped.append(f"{k}（{e['cmd'].split()[0]} は手順に入れません）")
            else:
                steps.append(e)
        if not steps:
            return ng("入れられる手順がありません", skipped)
        path = flowmod.save(app, name, steps, force=a.force, note=a.note)
        lines = [s["cmd"] for s in steps]
        if skipped:
            lines.append("除いたもの: " + "、".join(skipped))
        return ok(f"{rel(path)} に {len(steps)} 手順を保存", lines)
    if a.action == "run":
        names = [p for p, _, _ in flowmod.listing(app)] if a.all else a.names
        if not names:
            raise Fail("手順の名前か --all が要ります")
        results = [_run_flow(ctx, app, name, a) for name in names]
        if len(results) == 1:
            return results[0]
        lines = [r.first_line().replace("OK flow", "✓").replace("NG flow", "✗").replace("BLOCKED", "-")
                 for r in results]
        bad = sum(1 for r in results if r.code == NG)
        return Result(f"{len(results)} 本中 {len(results) - bad} 本成功", lines, NG if bad else OK)
    raise Fail(f"flow {a.action} は分かりません")


def _one(names):
    if not names or len(names) != 1:
        raise Fail("手順の名前を 1 つ書いてください")
    return names[0]


def _run_flow(ctx, app, name, a):
    path = flowmod.path_for(app, name)
    if not path.exists():
        return ng(f"flow {name}: ありません")
    steps = flowmod.load(path)
    run_dir = None
    t0 = time.time()
    done = 0
    sub_parser = build_parser()
    ctx.in_flow, ctx.flow_yes = True, bool(a.yes)
    try:
        for lineno, argv in steps:
            if argv[0] == "app":
                if argv[1:] and argv[1] != app.name:
                    return ng(f"flow {name}: アプリ {argv[1]} 用の手順です")
                continue
            if argv[0] not in flowmod.STEP_COMMANDS:
                return ng(f"flow {name}:{lineno} 「{argv[0]}」は手順に使えません")
            try:
                sub = sub_parser.parse_args(argv)
            except SystemExit:
                return ng(f"flow {name}:{lineno} が読めません: {' '.join(argv)}")
            for key in ("serial", "app"):
                setattr(sub, key, getattr(ctx.args, key, None))
            try:
                res = sub.func(ctx, sub)
            except Blocked as e:
                res = e.result()
            except Fail as e:
                res = e.result()
            if res.code == OK:
                done += 1
                continue
            run_dir = ctx.state.run_dir(f"flow-{name}")
            evidence = _evidence(ctx, run_dir, lineno)
            if res.code == BLOCKED:
                return Result(f"flow {name}: {lineno} 行目で止まりました（{res.rule}）",
                              [res.first_line(), *res.lines], BLOCKED, rule="flow")
            return ng(f"flow {name}  {len(steps) - 1} 手順中 {done} まで成功（{time.time() - t0:.0f}s）",
                      [f"✗ {lineno} 行目 {' '.join(argv)}", "  " + res.first_line(), *("  " + l for l in res.lines[:6]),
                       *evidence])
    finally:
        ctx.in_flow, ctx.flow_yes = False, False
    return ok(f"flow {name}  {done} 手順（{time.time() - t0:.0f}s）")


def _evidence(ctx, run_dir: Path, lineno):
    out = []
    try:
        img, _ = shot.to_shot(shot.grab(ctx.dev))
        p = run_dir / f"line{lineno}.png"
        img.save(p)
        out.append(f"  shot: {rel(p)}")
    except Fail:
        pass
    try:
        raw = ui.dump_xml(ctx.dev)
        (run_dir / f"line{lineno}.xml").write_text(raw)
        out.append(f"  tree: {rel(run_dir / f'line{lineno}.xml')}")
    except Fail:
        pass
    return out


READONLY_SHELL = ("dumpsys", "getprop", "pm list", "pm path", "pm dump", "cat /proc", "ls", "ps", "top -n",
                  "wm size", "wm density", "settings get", "cmd package list", "df", "uptime", "date")


def c_raw(ctx, a):
    args = a.args
    if not args:
        raise Fail("dp raw の後に adb の引数を書いてください（例: dp raw shell dumpsys meminfo）")
    dev = ctx.dev
    readonly = args[0] in ("logcat", "get-state", "get-serialno") or (
        args[0] in ("shell", "exec-out") and " ".join(args[1:]).strip().startswith(READONLY_SHELL))
    if not readonly:
        safety.require(dev, "raw-write")
    p = dev.adb.run(*args, timeout=120)
    out = (p.stdout + p.stderr).rstrip().splitlines()
    path = ctx.state.run_dir("raw") / "out.txt"
    path.write_text("\n".join(out))
    lines = out[:60] + ([f"(+{len(out) - 60} 行。全文: {rel(path)})"] if len(out) > 60 else [])
    return Result(f"adb {' '.join(args)[:80]}（終了コード {p.returncode}）", lines, OK if p.returncode == 0 else NG)


# --- measurements and device look ------------------------------------------------

def _gfx(ctx, app, reset=False):
    return ctx.dev.adb.sh(f"dumpsys gfxinfo {app.package}" + (" reset" if reset else ""), timeout=30)


def c_perf(ctx, a):
    """Numbers about the app under test. Reads only the app's own package, so no confirmation is needed."""
    app = ctx.need_app()
    dev = ctx.dev
    what = a.what
    if what == "start":
        comp = _launch_activity(dev, app)
        n, dev_t = ctx.step(f"perf start --runs {a.runs}")
        runs = []
        for _ in range(max(1, a.runs)):
            dev.adb.sh(f"am force-stop {app.package}", timeout=15)
            time.sleep(1.0)
            out = dev.adb.sh(f"am start -W -n {shlex.quote(comp)}", timeout=60)
            if "Error" in out or "Exception" in out:
                res = ng("perf start: 起動できません", [l for l in out.splitlines() if "Error" in l or "Exception" in l][:3])
                ctx.journal(n, "perf start", res, dev_t)
                return res
            runs.append(perf.parse_start(out))
            time.sleep(1.5)
        ctx.dstate["launch_t"] = dev_t
        s = perf.start_summary(runs)
        if s["median"] is None:
            res = ng("perf start: TotalTime が読めません")
        else:
            lines = [f"{len(s['runs'])} 回: {' '.join(str(t) for t in s['runs'])} ms（止めてからの起動。TotalTime）"]
            if s["not_cold"]:
                lines.append(f"{s['not_cold']} 回はコールドスタートではありませんでした")
            res = ok(f"perf start 中央値 {s['median']}ms", lines, median_ms=s["median"], runs_ms=s["runs"])
        ctx.journal(n, f"perf start --runs {a.runs}", res, dev_t)
        return res
    if what == "reset":
        _gfx(ctx, app, reset=True)
        return ok("perf reset（フレームの記録を 0 にしました）")
    if what == "frames":
        f = perf.parse_frames(_gfx(ctx, app))
        return ok("perf frames（前の reset から）", perf.frames_lines(f), **f)
    if what == "idle":
        _gfx(ctx, app, reset=True)
        time.sleep(a.secs)
        f = perf.parse_frames(_gfx(ctx, app))
        total = f["total"] or 0
        note = "何も描いていません" if total == 0 else "触っていないのに描き続けています"
        return ok(f"perf idle {a.secs:g} 秒で {total} フレーム（{note}）", perf.frames_lines(f) if total else [], **f)
    if what == "mem":
        m = perf.parse_mem(dev.adb.sh(f"dumpsys meminfo {app.package}", timeout=30))
        return ok("perf mem", perf.mem_lines(m), **m)
    if what == "apk":
        apk = buildmod.find_apk(app, dev.abi)
        if not apk or not apk.exists():
            return ng("APK がありません。dp build でビルドしてください", [f"探した場所: {', '.join(app.apk)}"])
        r = perf.apk_report(apk, depth=a.depth, top=a.top)
        lines = [f"{k:<44} {c / 1e6:6.2f}MB（展開 {u / 1e6:.2f}MB）" for k, u, c in r["groups"]]
        return ok(f"perf apk {rel(apk)} {r['size'] / 1e6:.2f}MB（{r['files']} ファイル）", lines,
                  size=r["size"], groups=r["groups"])
    raise Fail(f"perf {what} は分かりません")


# --- trace (Perfetto) ----------------------------------------------------------------------------------

TRACE_WAIT = 15
PERFETTO_WARMUP = 1.5  # seconds between starting perfetto and the app launch, so the data sources are on
LAUNCH_TIMEOUT = 60  # seconds `am start -W` may take in trace launch
TRACE_LAUNCH_SLACK = 15  # trace launch stops perfetto itself; the safety stop (if dp dies) covers the whole run plus this
BOOT_ID = "/proc/sys/kernel/random/boot_id"


def _perfetto_alive(dev, cur) -> bool:
    """True only when the recorded pid is still our perfetto: same boot, and its cmdline says perfetto.

    A pid can be reused by another process (or after a reboot), so a bare /proc/<pid> check is not enough.
    """
    out = dev.adb.sh(f"cat {BOOT_ID}; tr '\\0' ' ' < /proc/{int(cur['pid'])}/cmdline 2>/dev/null", timeout=10)
    boot, _, cmdline = out.partition("\n")
    return boot.strip() == cur.get("boot_id") and "perfetto" in cmdline


def _trace_analyze(package, path, steps=(), auto_stop=None):
    """(head, lines, fields) for a trace file, plus the download note when trace_processor had to be fetched."""
    notes = []
    head, lines, fields = trace.analyze(package, path, steps, notify=notes.append)
    if auto_stop:
        # The process can also be gone because another `dp trace stop` ended it; only a full-length trace was --max.
        if isinstance(auto_stop, (int, float)) and fields.get("seconds", 0) >= auto_stop * 0.9:
            notes.append(f"--max {auto_stop} 秒で自動で止まっていました。そのあとの操作は入っていません")
        else:
            notes.append("dp trace stop の前に記録が終わっていました（別の dp trace stop と重なったかもしれません）。"
                         "そのあとの操作は入っていません")
    return head, notes + lines + [f"trace: {rel(path)}", f"{trace.UI_URL} で開けます"], fields


def _trace_refusal(ctx, label):
    """An NG result when a trace cannot be started now (one is already recorded, or the device is too old); else None."""
    dev = ctx.dev
    cur = ctx.dstate.get("trace")
    if cur:
        state = "記録中です" if _perfetto_alive(dev, cur) else "終わった記録が端末に残っているかもしれません"
        return ng(f"{label}: {state}（{cur['step']}）", ["dp trace stop で取り出してください"])
    if dev.api < trace.MIN_API:
        return ng(f"{label}: API {trace.MIN_API} 以上の端末が必要です（この端末は API {dev.api}）")
    return None


def _perfetto_begin(ctx, app, secs, n, dev_t, step_name="trace start"):
    """Starts perfetto in the background and records it in the trace state. Returns the error lines, or None when it runs."""
    dev = ctx.dev
    cfg = trace.perfetto_config(app.package, secs)
    remote = trace.remote_path(app.package, dev_t or time.time())
    p = dev.adb.run("shell", f"perfetto --background --txt -c - -o {remote}", input=cfg, timeout=30)
    m = re.search(r"^\s*(\d+)\s*$", p.stdout, re.M)
    if p.returncode != 0 or not m:
        return [l.strip() for l in (p.stderr + p.stdout).splitlines() if l.strip()][:3] or ["perfetto が pid を返しませんでした"]
    ctx.dstate["trace"] = {"pid": int(m.group(1)), "remote": remote, "start_t": dev_t or dev.epoch(), "n": n,
                           "step": f"step {n}: {step_name}", "max": secs,
                           "boot_id": dev.adb.sh(f"cat {BOOT_ID}", timeout=10).strip()}
    return None


def _trace_start(ctx, a, app):
    dev = ctx.dev
    refused = _trace_refusal(ctx, "trace start")
    if refused:
        return refused
    secs = max(1, a.max)
    trace.perfetto_config(app.package, secs)  # a bad package name fails before the step is counted
    n, dev_t = ctx.step("trace start")
    err = _perfetto_begin(ctx, app, secs, n, dev_t)
    if err is not None:
        res = ng("trace start: perfetto を始められません", err)
    else:
        pid = ctx.dstate["trace"]["pid"]
        res = ok(f"trace start（step {n}。最大 {secs} 秒）",
                 ["操作したあと dp trace stop で取り出して調べます"], pid=pid, max_secs=secs)
    ctx.journal(n, f"trace start --max {secs}", res, dev_t)
    return res


def _trace_steps(ctx, cur, stop_n, stop_t, stop_cmd="trace stop"):
    """The journal steps of this device from the start step to the stop step: [{n, cmd, dev_t}]."""
    serial = ctx.dev.serial
    steps = [{"n": e["n"], "cmd": e["cmd"], "dev_t": e["dev_t"]} for e in ctx.state.read_journal()
             if e.get("n") and e.get("dev_t") and e.get("dev") == serial and cur["n"] <= e["n"] < stop_n]
    return steps + [{"n": stop_n, "cmd": stop_cmd, "dev_t": stop_t}]


def _trace_collect(ctx, app, cur, n, dev_t, label, journal_cmd, steps, redo, launch=None):
    """Stops our perfetto, pulls the file, analyzes it. Shared by `trace stop` and `trace launch`.

    `label` prefixes the messages, `journal_cmd` is what the journal gets, `redo` is the command to start over with.
    """
    dev = ctx.dev
    pid = int(cur["pid"])
    ended_early = not _perfetto_alive(dev, cur)  # --max may have stopped it already
    if not ended_early:
        dev.adb.sh(f"kill -TERM {pid} 2>/dev/null", timeout=10)
        for _ in range(TRACE_WAIT * 2):
            if not _perfetto_alive(dev, cur):
                break
            time.sleep(0.5)
        else:
            res = ng(f"{label}: perfetto が {TRACE_WAIT} 秒たっても終わりません",
                     [f"もう一度 dp trace stop を実行してください（pid {pid}）"])
            ctx.journal(n, journal_cmd, res, dev_t)
            return res
    if "yes" not in dev.adb.sh(f"[ -f {cur['remote']} ] && echo yes || echo no", timeout=10):
        ctx.dstate.pop("trace", None)
        res = ng(f"{label}: 記録のファイルが端末にありません（再起動などで消えました）", [f"{redo} からやり直してください"])
        ctx.journal(n, journal_cmd, res, dev_t)
        return res
    path = ctx.state.run_dir("trace") / "trace.pftrace"
    p = dev.adb.run("pull", cur["remote"], str(path), timeout=180)
    if p.returncode != 0 or not path.exists():
        err = [l.strip() for l in (p.stderr + p.stdout).splitlines() if l.strip()][:3]
        res = ng(f"{label}: トレースを取り出せません（もう一度 dp trace stop できます）", err)
        ctx.journal(n, journal_cmd, res, dev_t)
        return res
    dev.adb.sh(f"rm -f {cur['remote']}", timeout=15)
    ctx.dstate.pop("trace", None)
    auto_stop = cur.get("max", "?") if ended_early else None
    meta = {"package": app.package, "steps": steps, "auto_stop": auto_stop}
    if launch:
        meta["launch"] = launch
    path.with_name("trace.json").write_text(json.dumps(meta, ensure_ascii=False))
    try:
        head, lines, fields = _trace_analyze(app.package, path, steps, auto_stop)
        if launch:
            head, lines = _launch_head(head, lines, fields, launch)
        res = ok(head, lines, **fields)
    except Fail as e:
        res = ng(f"{label}: {e.msg}", [*e.lines, f"取り出し済み: {rel(path)}（dp trace report で読み直せます）"])
    ctx.journal(n, journal_cmd, res, dev_t)
    return res


def _trace_stop(ctx, app):
    cur = ctx.dstate.get("trace")
    if not cur:
        return ng("trace stop: 記録していません", ["dp trace start から始めてください",
                                                 "直前に別の dp trace stop が取り出していれば dp trace report で見られます"])
    n, dev_t = ctx.step("trace stop")
    return _trace_collect(ctx, app, cur, n, dev_t, "trace stop", "trace stop", _trace_steps(ctx, cur, n, dev_t),
                          "dp trace start")


def _launch_head(head, lines, fields, launch):
    """(head, lines) of `trace launch`: the startup first; the plain trace head moves to the first line."""
    am = (launch.get("am_start") or {}).get("total")
    sts = fields.get("startups")
    if not sts:
        extra = [f"am start の TotalTime は {am}ms でした" if am is not None else "am start の TotalTime は読めませんでした",
                 "アプリがもう動いていたか、起動がトレースの始まる前だったかもしれません（dp stop してからもう一度）"]
        return "trace launch: トレースに起動が見つかりません", [head, *extra, *lines]
    s = sts[0]
    parts = []
    if s["ttid_ms"]:
        parts.append(f"最初の表示 {s['ttid_ms']:.0f}ms")
    if am is not None:
        parts.append(f"am start {am}ms")
    tail = f"（{'・'.join(parts)}）" if parts else ""
    return f"trace launch {s['type'] or '?'} {s['dur_ms']:.0f}ms{tail}", [head, *lines]


def _trace_launch(ctx, a, app):
    """Stop the app, record, start it, wait, then stop and analyze: one command for a startup trace."""
    dev = ctx.dev
    refused = _trace_refusal(ctx, "trace launch")
    if refused:
        return refused
    wait = max(0.0, a.wait)
    secs = math.ceil(PERFETTO_WARMUP + LAUNCH_TIMEOUT + wait) + TRACE_LAUNCH_SLACK  # a slow start is never cut off
    comp = _launch_activity(dev, app)
    cmd = f"trace launch --wait {wait:g}"
    n, dev_t = ctx.step(cmd)
    dev.adb.sh(f"am force-stop {app.package}", timeout=15)
    time.sleep(1.0)
    err = _perfetto_begin(ctx, app, secs, n, dev_t, "trace launch")
    if err is not None:
        res = ng("trace launch: perfetto を始められません", err)
        ctx.journal(n, cmd, res, dev_t)
        return res
    cur = ctx.dstate["trace"]
    time.sleep(PERFETTO_WARMUP)  # perfetto --background returns before the data sources are running
    ctx.dstate["launch_t"] = dev_t
    try:
        # run(), not sh(): am start reports some failures only on stderr and with a nonzero exit code
        p = dev.adb.run("shell", f"am start -W -n {shlex.quote(comp)}", timeout=LAUNCH_TIMEOUT)
        out, bad = p.stdout, [l.strip() for l in (p.stdout + p.stderr).splitlines()
                              if "Error" in l or "Exception" in l][:3]
        if p.returncode != 0 and not bad:
            bad = [l.strip() for l in (p.stderr + p.stdout).splitlines() if l.strip()][:3] or [f"am start が {p.returncode} で終わりました"]
    except Fail as e:  # adb timed out
        out, bad = "", [e.msg, *e.lines]
    if bad:
        dev.adb.sh(f"kill -TERM {int(cur['pid'])} 2>/dev/null", timeout=10)
        dev.adb.sh(f"rm -f {cur['remote']}", timeout=15)
        ctx.dstate.pop("trace", None)
        res = ng("trace launch: 起動できません", bad)
        ctx.journal(n, cmd, res, dev_t)
        return res
    launch = {"am_start": perf.parse_start(out), "wait": wait}
    time.sleep(wait)
    steps = [{"n": n, "cmd": cmd, "dev_t": dev_t}]
    return _trace_collect(ctx, app, cur, n, dev_t, "trace launch", cmd, steps, "dp trace launch", launch)


@contextlib.contextmanager
def _dev_lock(ctx, key, busy):
    """One dp process at a time for the per-device state `key` (trace, record) of this app.

    Inside the lock that state is read again from disk (another stop may have just finished and
    cleared it) and saved before the lock is released, so the next one sees the result.
    """
    f = open(ctx.state.dir / f"{key}.lock", "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            ctx.skip_final_save = True  # do not write this process's stale copy over the other one's result
            raise Fail(busy, ["終わるのを待って、その結果を見てください"])
        disk = State(ctx.app).data
        cur = disk.get("devices", {}).get(ctx.dev.serial, {}).get(key)
        if cur is None:
            ctx.dstate.pop(key, None)
        else:
            ctx.dstate[key] = cur
        ctx.state.data["step_seq"] = max(ctx.state.data.get("step_seq", 0), disk.get("step_seq", 0))
        try:
            yield
        finally:
            ctx.state.save()
            ctx.skip_final_save = True  # main()'s final save would run after the lock is gone: skip it
    finally:
        f.close()  # closing the file releases the lock


def _trace_lock(ctx):
    """One `dp trace start` / `stop` at a time per app."""
    return _dev_lock(ctx, "trace", "trace: 別の dp trace start / stop が実行中です")


def _trace_report(ctx, a, app):
    path = Path(a.file).expanduser() if a.file else trace.latest_trace(app)
    if not path.is_file():
        raise Fail(f"ファイルがありません: {a.file}")
    try:
        meta = json.loads(path.with_name("trace.json").read_text())
    except (OSError, json.JSONDecodeError):
        meta = {}
    head, lines, fields = _trace_analyze(app.package, path, meta.get("steps", []), meta.get("auto_stop"))
    if meta.get("launch"):
        head, lines = _launch_head(head, lines, fields, meta["launch"])
    return ok(head, lines, **fields)


def c_trace(ctx, a):
    """Perfetto trace of the app: start / stop on the device, then a short summary read on the PC."""
    app = ctx.need_app()
    if a.what == "report":
        return _trace_report(ctx, a, app)
    with _trace_lock(ctx):
        if a.what == "start":
            return _trace_start(ctx, a, app)
        if a.what == "launch":
            return _trace_launch(ctx, a, app)
        return _trace_stop(ctx, app)


# --- record (screenrecord) -------------------------------------------------------------------------------

RECORD_WAIT = 15  # seconds screenrecord may take to finish the mp4 after SIGINT
RECORD_SLACK = 30  # --for: the device-side limit covers the command too, plus this
RECORD_AFTER = 1.5  # --for: seconds kept after the action ends, so what it starts is in the video
# Commands that may run inside `dp record --for N -- …`: actions on the screen and looking at it.
RECORD_NESTED = {"tap", "long", "type", "key", "swipe", "scroll", "draw", "zoom", "wait", "expect", "launch",
                 "stop", "mark", "screen", "shot"}


def _rec_alive(dev, cur) -> bool:
    """True only when the recorded pid is still our screenrecord: same boot, and writing our own file."""
    if not cur.get("pid"):
        return False
    out = dev.adb.sh(f"cat {BOOT_ID}; tr '\\0' ' ' < /proc/{int(cur['pid'])}/cmdline 2>/dev/null", timeout=10)
    boot, _, cmdline = out.partition("\n")
    return bool(cur.get("boot_id")) and boot.strip() == cur["boot_id"] and "screenrecord" in cmdline \
        and cur["remote"] in cmdline


def _rec_remove(dev, remote) -> str:
    """Removes the recording and its log from the device. Returns "" only when the device confirmed both are
    gone; otherwise what is left (or why it could not tell), so the entry is kept for another try."""
    out = dev.adb.sh(f"rm -f {remote} {remote}.log; if [ -e {remote} ] || [ -e {remote}.log ]; "
                     f"then ls {remote} {remote}.log 2>/dev/null; else echo DP_CLEAN; fi", timeout=15).strip()
    if out == "DP_CLEAN":
        return ""
    return out.replace("\n", " ") or "端末から返事がありません"


def _rec_package(ctx):
    return ctx.app.package if ctx.app else "screen"


def _rec_check_numbers(a):
    for name in ("for_", "bitrate", "from_", "to"):
        v = getattr(a, name, None)
        if v is not None and not math.isfinite(v):
            raise Fail(f"record: --{name.rstrip('_')} は数で: {v}")


def _rec_start(ctx, a, label="record start", secs=None):
    dev = ctx.dev
    cur = ctx.dstate.get("record")
    if cur:
        state = "録画中です" if _rec_alive(dev, cur) else "終わった録画が端末に残っているかもしれません"
        return ng(f"{label}: {state}（{cur['step']}）", ["dp record stop で取り出してください"])
    if dev.api < record.MIN_API:
        return ng(f"{label}: API {record.MIN_API} 以上の端末が必要です（この端末は API {dev.api}）")
    secs = record.clamp_secs(a.max if secs is None else secs)
    record.command("/x", secs, a.size, a.bitrate)  # bad options fail before the step is counted
    n, dev_t = ctx.step(label)
    remote = record.remote_path(_rec_package(ctx), dev_t or time.time(), n)
    cmd = f"record start --max {secs}"
    boot = dev.adb.sh(f"cat {BOOT_ID}", timeout=10).strip()
    # Saved before the recorder starts, so a later `dp record stop` can always find and clean it up.
    cur = {"pid": 0, "remote": remote, "start_t": dev_t, "n": n, "step": f"step {n}: {label}", "max": secs,
           "boot_id": boot}
    ctx.dstate["record"] = cur
    ctx.state.save()
    def give_up():
        log = dev.adb.sh(f"pkill -f {record.find_pattern(remote)} 2>/dev/null; sleep 0.5; cat {remote}.log 2>/dev/null; "
                         f"rm -f {remote} {remote}.log; ls {remote} {remote}.log 2>/dev/null | sed 's/^/LEFT /'",
                         timeout=10)
        if "LEFT " not in log:  # keep the entry while files remain, so dp record stop can clean up again
            ctx.dstate.pop("record", None)
        ctx.state.save()
        return "\n".join(l for l in log.splitlines() if not l.startswith("LEFT "))

    try:
        out = dev.adb.sh(record.command(remote, secs, a.size, a.bitrate) + "; date +%s.%N", timeout=15)
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        if lines and lines[0].isdigit():
            cur["pid"] = int(lines[0])
            m = re.match(r"\d+(?:\.\d+)?", lines[1]) if len(lines) > 1 else None  # Android 7-8: no fraction
            cur["start_t"] = float(m.group()) if m else (dev_t if dev_t is not None else dev.epoch())
            ctx.state.save()
            time.sleep(0.8)
        alive = bool(cur["pid"]) and _rec_alive(dev, cur)
    except BaseException:  # Ctrl-C or adb trouble while starting: do not leave a recorder running
        try:
            give_up()
        except Fail:
            pass
        raise
    if not alive:
        log = give_up()
        hint = ["大きな画面で失敗するときは --size 1280x800 のように小さくしてみてください"]
        why = [l.strip() for l in (log + ("" if cur["pid"] else out)).splitlines() if l.strip()][:3]
        res = ng(f"{label}: screenrecord を始められません", why + hint)
        ctx.journal(n, cmd, res, dev_t)
        return res
    res = ok(f"{label}（step {n}。最大 {secs} 秒）", ["操作したあと dp record stop で取り出します"], max_secs=secs)
    ctx.journal(n, cmd, res, dev_t)
    return res


def _rec_stop(ctx, a, label="record stop", extra=()):
    dev = ctx.dev
    cur = ctx.dstate.get("record")
    if not cur:
        return ng(f"{label}: 録画していません", ["dp record start から始めてください",
                                               "直前に別の dp record stop が取り出していれば dp record frames で見られます"])
    n, dev_t = ctx.step(label)
    remote = cur["remote"]
    if not cur.get("pid"):  # the start was cut off before it saw the pid: look for our screenrecord
        found = dev.adb.sh(f"pgrep -f {record.find_pattern(remote)} 2>/dev/null", timeout=10).split()
        cur["pid"] = int(found[0]) if found and found[0].isdigit() else 0
    if cur.get("pulled"):  # an earlier stop saved the video but could not remove the device files
        left = _rec_remove(dev, remote)
        if left:
            res = ng(f"{label}: 端末からファイルを消せません: {left}", [f"動画: {rel(cur['pulled'])}"])
        else:
            ctx.dstate.pop("record", None)
            res = ok(f"{label}: 端末に残っていたファイルを消しました", [f"動画: {rel(cur['pulled'])}"])
        ctx.journal(n, label, res, dev_t)
        return res
    pid = int(cur["pid"])
    ended_early = not cur.get("signalled") and (not pid or not _rec_alive(dev, cur))
    if not ended_early and _rec_alive(dev, cur):
        cur["signalled"] = True
        ctx.state.save()
        dev.adb.sh(f"kill -INT {pid} 2>/dev/null", timeout=10)  # SIGINT lets screenrecord finish the mp4
        deadline = time.monotonic() + RECORD_WAIT
        while _rec_alive(dev, cur):
            if time.monotonic() > deadline:
                res = ng(f"{label}: screenrecord が {RECORD_WAIT} 秒たっても終わりません",
                         [f"もう一度 dp record stop を実行してください（pid {pid}）"])
                ctx.journal(n, label, res, dev_t)
                return res
            time.sleep(0.5)
    if dev.adb.sh(f"[ -s {remote} ] && echo yes || echo no", timeout=10).strip() != "yes":
        log = dev.adb.sh(f"cat {remote}.log 2>/dev/null; rm -f {remote} {remote}.log; "
                         f"ls {remote} {remote}.log 2>/dev/null | sed 's/^/LEFT /'", timeout=10)
        if "LEFT " not in log:  # keep the entry while files remain, so another stop can clean up again
            ctx.dstate.pop("record", None)
        kept = "LEFT " in log
        log = "\n".join(l for l in log.splitlines() if not l.startswith("LEFT "))
        res = ng(f"{label}: 録画のファイルが端末にありません", [l.strip() for l in log.splitlines() if l.strip()][:3]
                 + ["端末のファイルを消せませんでした。dp record stop でもう一度片付けます" if kept
                    else "dp record start からやり直してください"])
        ctx.journal(n, label, res, dev_t)
        return res
    run = ctx.state.run_dir(f"record-{n}")  # the step number keeps two stops in one second apart
    part, video = run / "video.mp4.part", run / "video.mp4"
    p = dev.adb.run("pull", remote, str(part), timeout=180)
    if p.returncode != 0 or not part.exists():
        part.unlink(missing_ok=True)
        err = [l.strip() for l in (p.stderr + p.stdout).splitlines() if l.strip()][:3]
        res = ng(f"{label}: 動画を取り出せません（もう一度 dp record stop できます）", err)
        ctx.journal(n, label, res, dev_t)
        return res
    steps = _trace_steps(ctx, cur, n, dev_t, label)
    meta = {"package": _rec_package(ctx), "start_t": cur["start_t"], "steps": steps}
    video.with_name("record.json").write_text(json.dumps(meta, ensure_ascii=False))
    part.replace(video)  # only a complete pull is ever called video.mp4
    cur["pulled"] = str(video)
    ctx.state.save()
    left = _rec_remove(dev, remote)
    if not left:
        ctx.dstate.pop("record", None)
    lines = list(extra)
    if left:
        lines.append(f"端末からファイルを消せませんでした: {left}（dp record stop でもう一度消します）")
    if ended_early:
        lines.append(f"--max {cur.get('max', '?')} 秒で自動で止まっていました。そのあとの操作は入っていません")
    lines.append("動画は最後に画面が変わったところで終わります（止めた時刻より短いことがあります）")
    offsets = record.step_offsets(steps, cur["start_t"])
    lines += [f"{at:5.2f}s  {name}" for at, name in offsets]
    try:
        flines, fields = record.frames(video, a.frames, a.from_, a.to, offsets)
    except Fail as e:
        flines, fields = [e.msg, *e.lines], {}
    lines += [*flines, f"動画: {rel(video)}"]
    if fields.get("frames"):
        lines.append("動きを細かく見るなら dp record frames --from 秒 --to 秒 --frames 枚")
    res = ok(f"{label}（{fields['duration']:.1f} 秒）" if fields.get("duration") else label, lines,
             video=str(video), **fields)
    ctx.journal(n, label, res, dev_t)
    return res


def _rec_frames(ctx, a):
    ctx.skip_final_save = True  # reads only; its state copy may be older than a recording started meanwhile
    if a.file:
        video = Path(a.file).expanduser()
    else:
        runs = list((ctx.state.dir / "runs").glob("*-record*/video.mp4"))
        if not runs:
            raise Fail("録画がありません", ["dp record start → 操作 → dp record stop で録ってください"])
        video = max(runs, key=lambda p: p.stat().st_mtime)  # names sort record-9 after record-10
    if not video.is_file():
        raise Fail(f"ファイルがありません: {a.file}")
    try:
        meta = json.loads(video.with_name("record.json").read_text())
    except (OSError, json.JSONDecodeError):
        meta = {}
    offsets = record.step_offsets(meta.get("steps", []), meta.get("start_t"))
    tag = "" if a.from_ is None and a.to is None else f"_{a.from_ or 0:g}-{a.to if a.to is not None else 'end'}"
    lines, fields = record.frames(video, a.frames, a.from_, a.to, offsets, tag)
    return ok(f"record frames（{rel(video)}）", [*[f"{at:5.2f}s  {name}" for at, name in offsets], *lines],
              video=str(video), **fields)


def _rec_for(ctx, a):
    """Record for --for seconds; with `-- <dp command>` the command runs right after the recording starts."""
    sub = None
    if a.then is not None:
        if not a.then:
            return ng("record --for: -- のあとに dp の操作を書いてください（例 dp record --for 3 -- tap 5）")
        try:
            sub = build_parser().parse_args(_fix_flow_save_args(a.then))
        except SystemExit:
            return ng(f"record --for: -- のあとの操作が読めません: {' '.join(a.then)}")
        if getattr(sub, "cmd", None) not in RECORD_NESTED:
            return ng(f"record --for: -- のあとには画面の操作を 1 つ（{' '.join(sorted(RECORD_NESTED))}）")
        for key in ("serial", "app", "json"):
            if hasattr(sub, key):
                return ng(f"record --for: -s / -a / --json は record の前に書いてください（{' '.join(a.then[:3])} …）")
        sub.serial, sub.app = a.serial, a.app
    secs = a.for_
    if not 0 < secs <= record.MAX_SECS - RECORD_SLACK:
        return ng(f"record --for: 0 より大きく {record.MAX_SECS - RECORD_SLACK} 秒までにしてください")
    res = _rec_start(ctx, a, "record start", secs + RECORD_SLACK)
    if not res.ok:
        return res
    t0 = time.time()
    r = None
    try:
        if sub:
            try:
                r = sub.func(ctx, sub)
            except Fail as e:
                r = e.result()
        left = secs - (time.time() - t0)
        if r is not None:
            left = max(left, RECORD_AFTER)  # a slow action (tap reads the screen first) still gets its aftermath
        if left > 0:
            time.sleep(left)
    except BaseException:
        try:  # stop the recording, but report what interrupted the action
            _rec_stop(ctx, a, "record stop")
        except Fail:
            pass
        raise
    extra = [f"操作: {r.first_line()}", *[f"  {l}" for l in r.lines[:6]]] if r else []
    try:
        res = _rec_stop(ctx, a, "record stop", extra)
    except Fail as e:
        res = e.result()
    if r is not None and not r.ok:
        # the action failed: its status and rule come first, with what happened to the recording below
        note = "録画は取り出しました" if res.ok else f"録画: {res.first_line()}"
        res = Result(f"record --for: 操作が {r.first_line().split()[0]} でした（{note}）", res.lines,
                     r.code, rule=r.rule, data=res.data)
    return res


def c_record(ctx, a):
    """Screen recording: start / stop on the device, the mp4 pulled into .dp/, and frames cut out on the PC."""
    if a.what == "frames":
        ctx.skip_final_save = True  # reads only; its state copy may be older than a recording started meanwhile
    _rec_check_numbers(a)
    if a.then is not None and a.for_ is None:
        return ng("record: -- のあとの操作には --for 秒 が要ります（例 dp record --for 5 -- tap 3）")
    if a.what == "frames":
        if a.for_ is not None:
            return ng("record frames: --for は使えません")
        return _rec_frames(ctx, a)
    if (a.what is None) == (a.for_ is None):
        return ng("record: start / stop / frames か、--for 秒 のどちらかにしてください")
    with _dev_lock(ctx, "record", "record: 別の dp record が実行中です"):
        if a.for_ is not None:
            return _rec_for(ctx, a)
        if a.what == "start":
            return _rec_start(ctx, a)
        return _rec_stop(ctx, a)


ENV_KEYS = {"dark": "night", "font": "font_scale", "rotate": "rotation"}


def _env_read(dev):
    night = dev.adb.sh("cmd uimode night", timeout=10)
    m = re.search(r"Night mode:\s*(\w+)", night)
    get = lambda key: dev.adb.sh(f"settings get system {key}", timeout=10).strip()
    font = get("font_scale")
    return {"night": m.group(1) if m else "?", "font_scale": "1.0" if font in ("null", "") else font,
            "accelerometer_rotation": get("accelerometer_rotation"), "user_rotation": get("user_rotation")}


def _env_text(env):
    rot = "auto" if env["accelerometer_rotation"] == "1" else {"0": "port", "1": "land", "2": "port（逆）",
                                                              "3": "land（逆）"}.get(env["user_rotation"], "?")
    return f"dark {'on' if env['night'] == 'yes' else 'auto' if env['night'] == 'auto' else 'off'}  font {env['font_scale']}  rotate {rot}"


def _env_apply(dev, env):
    dev.adb.sh(f"cmd uimode night {shlex.quote(env['night'])}", timeout=10)
    for key in ("font_scale", "accelerometer_rotation", "user_rotation"):
        if env[key] not in ("null", ""):
            dev.adb.sh(f"settings put system {key} {shlex.quote(env[key])}", timeout=10)


def c_env(ctx, a):
    """Dark theme, font size and rotation of an emu / test device, with a way back (`dp env reset`)."""
    dev = ctx.dev
    now = _env_read(dev)
    if a.what == "show":
        saved = ctx.dstate.get("env_orig")
        return ok(f"env {_env_text(now)}", [f"元の設定: {_env_text(saved)}（dp env reset で戻す）"] if saved else [])
    safety.require(dev, "settings")
    if a.what == "reset":
        saved = ctx.dstate.pop("env_orig", None)
        if not saved:
            return ok(f"env は変えていません: {_env_text(now)}")
        _env_apply(dev, saved)
        time.sleep(1.0)
        return ok(f"env reset {_env_text(_env_read(dev))}")
    new = dict(now)
    v = (a.value or "").lower()
    if a.what == "dark":
        if v not in ("on", "off"):
            raise Fail("dp env dark on | off")
        new["night"] = "yes" if v == "on" else "no"
    elif a.what == "font":
        try:
            scale = float(v)
        except ValueError:
            scale = 0
        if not 0.8 <= scale <= 2.0:
            raise Fail("dp env font 0.8〜2.0（1.0 が標準、1.3 で大きい文字）")
        new["font_scale"] = f"{scale:g}"
    elif a.what == "rotate":
        if v not in ("land", "port", "auto"):
            raise Fail("dp env rotate land | port | auto")
        new["accelerometer_rotation"] = "1" if v == "auto" else "0"
        if v != "auto":
            new["user_rotation"] = "1" if v == "land" else "0"
    ctx.dstate.setdefault("env_orig", now)
    _env_apply(dev, new)
    time.sleep(1.5)
    after = _env_read(dev)
    lines = ["終わったら dp env reset で元に戻してください"]
    try:
        ctx.capture()
    except (ui.IdleError, Fail):
        pass
    return ok(f"env {_env_text(after)}", lines)



def c_register(ctx, a):
    if a.policy not in ("test", "safe"):
        raise Fail("--policy は test か safe")
    path = config.register_device(a.serial_to_register, a.policy, a.note or "")
    return ok(f"{a.serial_to_register} を {a.policy} として登録（{path}）")


def c_emu(ctx, a):
    if a.action == "create":
        return ok(emu.create(a.name, ram=a.ram))
    if a.action == "start":
        serial, started = emu.start(a.name, headless=a.headless)
        return ok(f"{a.name} {'を起動' if started else 'は起動済み'}: {serial}",
                  ["アニメーション 0・画面を消さない・ロックなしにしました"])
    if a.action == "stop":
        run = emu.running()
        if a.name not in run:
            return ok(f"{a.name} は起動していません")
        emu.stop(run[a.name])
        return ok(f"{a.name} を止めました")
    if a.action == "list":
        run = emu.running()
        return ok("AVD", [f"{n}  {'起動中 ' + run[n] if n in run else '停止'}" for n in emu.avds()])
    raise Fail(f"emu {a.action} は分かりません")


# --- parser -------------------------------------------------------------------------

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-s", dest="serial", default=argparse.SUPPRESS, help="端末（serial、emu、real）")
    common.add_argument("-a", dest="app", default=argparse.SUPPRESS, help="アプリ（apps.toml の名前）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON で出力")

    p = argparse.ArgumentParser(prog="dp", parents=[common],
                                description="droid-pilot: AI が Android 端末を操作するための道具")
    sp = p.add_subparsers(dest="cmd", metavar="コマンド")

    def cmd(name, func, help):
        s = sp.add_parser(name, parents=[common], help=help)
        s.set_defaults(func=func)
        return s

    cmd("devices", c_devices, "つながっている端末")
    cmd("doctor", c_doctor, "点検")
    cmd("build", c_build, "ビルド（エラーだけ表示）")
    s = cmd("install", c_install, "インストール")
    s.add_argument("apk", nargs="?")
    s.add_argument("--reinstall", action="store_true", help="入れ直す（データが消える）")
    s = cmd("launch", c_launch, "起動")
    s.add_argument("target", nargs="?", help="Activity か deeplink")
    cmd("stop", c_stop, "停止")
    cmd("reset", c_reset, "データを消す（safe 以外）")
    s = cmd("up", c_up, "ビルド → インストール → 起動 → 画面 → ログ")
    s.add_argument("--no-build", action="store_true")
    s.add_argument("--no-install", action="store_true")
    s.add_argument("--shot", action="store_true")
    s = cmd("screen", c_screen, "番号付きの UI ツリー")
    s.add_argument("--shot", action="store_true")
    s.add_argument("--mark", action="store_true", help="スクショに番号を描く")
    s.add_argument("--grid", action="store_true", help="スクショに目盛りを描く")
    s.add_argument("--all", action="store_true")
    s.add_argument("--bounds", action="store_true")
    s.add_argument("--find")
    s = cmd("shot", c_shot, "スクショ")
    s.add_argument("--region", help="x,y,w,h（shot 座標）")
    s.add_argument("--mark", action="store_true")
    s.add_argument("--grid", action="store_true")
    s = cmd("audit", c_audit, "今の画面の問題（小さいボタン・ラベルなし・コントラスト…）とコードの場所。読むだけ")
    s.add_argument("what", nargs="?", choices=["report"], help="report: これまでの audit をまとめる")
    s.add_argument("--note", help="この画面の名前や条件（例: ライブラリ ダーク）。report に出る")
    s.add_argument("--min", choices=["high", "mid", "low"], help="この重さ以上だけ")
    s.add_argument("--no-contrast", action="store_true", help="スクショを使うコントラストの確認をしない")
    s.add_argument("--no-code", action="store_true", help="リポジトリでコードの場所を探さない")
    s.add_argument("--since", default="all", help="report の範囲: all / 90s / 30m / 2h")
    s = cmd("tap", c_tap, "タップ")
    s.add_argument("target")
    s.add_argument("--yes", action="store_true", help="外に出る操作を人の確認つきで通す")
    s = cmd("long", c_long, "長押し")
    s.add_argument("target")
    s.add_argument("--ms", type=int, default=800)
    s.add_argument("--yes", action="store_true")
    s = cmd("type", c_type, "文字入力（日本語も可。safe 端末は ASCII だけ）")
    s.add_argument("text")
    s.add_argument("--into")
    s.add_argument("--clear", action="store_true", help="先に欄を空にする")
    s.add_argument("--enter", action="store_true", help="入力後に決定（検索・送信キー）")
    s.add_argument("--yes", action="store_true")
    s = cmd("key", c_key, "キー")
    s.add_argument("keys", nargs="+")
    for name, func in (("swipe", c_swipe), ("scroll", c_scroll)):
        s = cmd(name, func, "指の向きにスワイプ" if name == "swipe" else "中身を送る（--to で目的まで）")
        s.add_argument("direction", nargs="?" if name == "scroll" else None,
                       choices=["up", "down", "left", "right"])
        s.add_argument("--on")
        s.add_argument("--dist", type=float, default=0.6)
        if name == "scroll":
            s.add_argument("--to")
            s.add_argument("--max", type=int, default=10)
    s = cmd("draw", c_draw, "線を引く（形か点列）")
    s.add_argument("shape", help="line zigzag wave circle check cross か \"x,y x,y …\"")
    s.add_argument("inside", nargs="?", help="in:対象")
    s.add_argument("--box", help="形を描く範囲 x,y,w,h（shot 座標。in: より優先）")
    s.add_argument("--stylus", action="store_true", help="ペンとして描く")
    s.add_argument("--pressure", type=float, help="筆圧 0〜1（ペンは既定 0.6）")
    s = cmd("zoom", c_zoom, "2 本指で拡大（in）・縮小（out）")
    s.add_argument("direction", choices=["in", "out"])
    s.add_argument("--on")
    s.add_argument("--factor", type=float, default=2.0)
    s = cmd("wait", c_wait, "条件まで待つ")
    s.add_argument("cond")
    s.add_argument("--timeout", type=float, default=10)
    s = cmd("expect", c_expect, "確かめる")
    s.add_argument("cond")
    s = cmd("log", c_log, "自アプリのログ")
    s.add_argument("--since")
    s.add_argument("--level", default="E", choices=list("EWID"))
    s.add_argument("--grep")
    s.add_argument("--full", action="store_true")
    s.add_argument("--raw", action="store_true", help="端末のノイズ（config/logs.toml）も出す")
    s = cmd("journal", c_journal, "最近の操作")
    s.add_argument("--last", type=int, default=15)
    s = cmd("mark", c_mark, "目印")
    s.add_argument("text")
    s = cmd("flow", c_flow, "手順の保存・再生")
    s.add_argument("action", choices=["save", "run", "list", "show"])
    s.add_argument("names", nargs="*")
    s.add_argument("--range", "-r", dest="range")
    s.add_argument("--all", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--note")
    s.add_argument("--yes", action="store_true")
    cmd("setup", c_setup, "dp の補助（線を引く補助・キーボード）を用意する。人が端末の前で")
    s = cmd("raw", c_raw, "adb をそのまま（safe 端末は読み取りだけ）")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s = cmd("perf", c_perf, "計測（起動時間・フレーム・メモリ・APK の大きさ）")
    s.add_argument("what", choices=["start", "frames", "reset", "idle", "mem", "apk"])
    s.add_argument("--runs", type=int, default=3, help="start: 回数（中央値を出す）")
    s.add_argument("--secs", type=float, default=10, help="idle: 触らずに待つ秒数")
    s.add_argument("--depth", type=int, default=2, help="apk: まとめるフォルダの深さ")
    s.add_argument("--top", type=int, default=8, help="apk: 表示する件数")
    s = cmd("trace", c_trace, "Perfetto のトレース（start → 操作 → stop、または launch で起動を、遅い原因を調べる）")
    s.add_argument("what", choices=["start", "stop", "launch", "report"])
    s.add_argument("--max", type=int, default=60, help="start: 止め忘れても自動で止まる秒数")
    s.add_argument("--wait", type=float, default=5, help="launch: 起動してから止めるまでの秒数")
    s.add_argument("file", nargs="?", help="report: 調べるトレース（省略すると最新）")
    s = cmd("record", c_record, "画面の録画（start → 操作 → stop、または --for 秒 -- 操作）。mp4 とコマの画像")
    s.add_argument("what", nargs="?", choices=["start", "stop", "frames"])
    s.add_argument("file", nargs="?", help="frames: 切り出す mp4（省略すると最新）")
    s.add_argument("--max", type=int, default=30, help=f"start: 止め忘れても自動で止まる秒数（最大 {record.MAX_SECS}）")
    s.add_argument("--for", dest="for_", type=float, help="この秒数だけ録る。-- のあとに dp の操作を書くと録りながら実行")
    s.add_argument("--frames", type=int, default=record.DEFAULT_FRAMES, help=f"切り出すコマの数（最大 {record.MAX_FRAMES}）")
    s.add_argument("--from", dest="from_", type=float, help="コマを切り出す範囲の始め（動画の秒）")
    s.add_argument("--to", type=float, help="コマを切り出す範囲の終わり（動画の秒）")
    s.add_argument("--size", help="録画の大きさ 幅x高さ（既定は画面の大きさ）")
    s.add_argument("--bitrate", type=float, help="ビットレート（Mbps）")
    s.set_defaults(then=None)
    s = cmd("env", c_env, "端末の見た目（ダーク・文字の大きさ・向き）。safe 以外")
    s.add_argument("what", choices=["show", "dark", "font", "rotate", "reset"])
    s.add_argument("value", nargs="?")
    s = cmd("register", c_register, "実機をテスト用として登録（人がする）")
    s.add_argument("serial_to_register")
    s.add_argument("--policy", default="test")
    s.add_argument("--note")
    s = cmd("emu", c_emu, "エミュレータ（今は使っていない）")
    s.add_argument("action", choices=["create", "start", "stop", "list"])
    s.add_argument("--name", default=emu.AVD)
    s.add_argument("--headless", action="store_true")
    s.add_argument("--ram", type=int, default=emu.RAM_MB)
    return p


def _fix_flow_save_args(argv):
    """`dp flow save NAME 31-36` reads more naturally than --range."""
    if len(argv) >= 4 and argv[0] == "flow" and argv[1] == "save" and re.fullmatch(r"[\d,\-]+", argv[3]):
        return argv[:3] + ["--range", argv[3]] + argv[4:]
    return argv


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # Allow "dp -s emu tap 4" and "dp tap 4 -s emu" alike; keep flow save's positional range.
    i = 0
    while i < len(argv) and argv[i].startswith("-") and argv[i] not in ("-h", "--help"):
        i += 2 if argv[i] in ("-s", "-a") else 1
    argv = argv[:i] + _fix_flow_save_args(argv[i:])
    then = None
    if argv[i:i + 1] == ["record"] and "--" in argv[i:] and any(w == "--for" or w.startswith("--for=") for w in argv[i:argv.index("--", i)]):
        j = argv.index("--", i)
        argv, then = argv[:j], argv[j + 1:]  # `dp record --for 5 -- tap 3`: the command to run while recording
    parser = build_parser()
    args = parser.parse_args(argv)
    if then is not None:
        args.then = then
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    as_json = getattr(args, "json", False)
    for key in ("serial", "app"):
        if not hasattr(args, key):
            setattr(args, key, None)
    try:
        ctx = Ctx(args)
        try:
            res = args.func(ctx, args)
        finally:
            if not getattr(ctx, "skip_final_save", False):  # trace / record saved under their lock already
                ctx.state.save()
    except Fail as e:
        res = e.result()
    except KeyboardInterrupt:
        res = ng("中断しました")
    print(res.render(as_json))
    return res.code
