"""Offline tests: run with `python3 -m unittest discover -s tests` from the repository."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import re  # noqa: E402

from PIL import Image, ImageDraw  # noqa: E402

from dp import actions, build, inject, logs, perf, record, safety, shot, trace, ui, flow  # noqa: E402
from dp.out import Blocked, Fail  # noqa: E402

FIX = ROOT / "tests" / "fixtures"


def screen_from(xml_name, package="com.example.notes", activity="LibraryActivity"):
    roots, rot = ui.parse((FIX / xml_name).read_text())
    w, h = ui.screen_size(roots)
    elems = ui.compact(roots, w, h)
    return ui.Screen(roots, elems, w, h, rot, package, activity, ui.fingerprint(elems), 0.0)


class FakeDev:
    def __init__(self, kind):
        self.kind = kind

    def locked(self):
        return ""


class UiTest(unittest.TestCase):
    def setUp(self):
        self.sc = screen_from("library.xml")

    def test_compact_keeps_buttons_and_merges_row_texts(self):
        labels = [(e.kind, e.label) for e in self.sc.elems]
        self.assertIn(("btn", "検索"), labels)
        self.assertIn(("btn", "新しいノート"), labels)
        self.assertIn(("btn", "化学 3ページ"), labels)
        # Row texts are folded into the row, not listed again.
        self.assertNotIn(("text", "化学"), labels)
        self.assertEqual(self.sc.width, 2560)
        self.assertEqual(self.sc.rotation, 1)

    def test_canvas_and_list(self):
        kinds = {e.kind for e in self.sc.elems}
        self.assertIn("canvas", kinds)
        lst = [e for e in self.sc.elems if e.kind == "list"][0]
        self.assertEqual(lst.items, 12)

    def test_render_is_short_and_in_shot_space(self):
        lines = ui.render(self.sc.elems, self.sc.scale)
        text = "\n".join(lines)
        self.assertIn("(+4件。--all で全部)", text)
        self.assertLessEqual(len(lines), ui.MAX_LINES + 1)
        # 2560 wide -> 1024 shot space: the search button centre 2340 -> 936
        self.assertIn('btn "検索" @936,32', text)
        # Toolbar items share a line.
        self.assertTrue(any('"検索"' in l and '"設定"' in l for l in lines))

    def test_render_all(self):
        text = "\n".join(ui.render(self.sc.elems, self.sc.scale, all_=True))
        self.assertIn("音楽", text)

    def test_find_and_selectors(self):
        nodes = ui.find(self.sc, "text", "新しいノート")
        self.assertEqual(len(nodes), 1)
        e = ui.elem_for(self.sc, nodes[0])
        self.assertEqual(ui.stable_selector(self.sc, e), "text:新しいノート")
        self.assertEqual(len(ui.find(self.sc, "text~", "ノート")), 2)
        self.assertEqual(len(ui.find(self.sc, "desc", "検索")), 1)
        self.assertEqual(len(ui.find(self.sc, "id", "settings")), 1)
        row = ui.find(self.sc, "text", "化学")[0]
        self.assertEqual(ui.elem_for(self.sc, row).label, "化学 3ページ")

    def test_parse_target(self):
        self.assertEqual(ui.parse_target("4"), ("index", 4))
        self.assertEqual(ui.parse_target("@50%,40%"), ("point", 50.0, True, 40.0, True))
        self.assertEqual(ui.parse_target("text:'a b'#2"), ("text", "a b", 2))
        with self.assertRaises(Exception):
            ui.parse_target("なにか")

    def test_fingerprint_changes_with_state(self):
        before = self.sc.hash
        self.sc.elems[0].flags.append("sel")
        self.assertNotEqual(before, ui.fingerprint(self.sc.elems))

    def test_bad_xml_chars(self):
        raw = (FIX / "library.xml").read_text().replace("ライブラリ", "ラ&#1;イブ\x07ラリ")
        roots, _ = ui.parse(raw)
        self.assertTrue(any(n.text == "ライブラリ" for r in roots for n in r.walk()))


class SummaryTest(unittest.TestCase):
    def test_change_summary(self):
        sc = screen_from("library.xml")
        before = sc.to_state()
        self.assertEqual(actions.summarize(before, sc, 0.5), ["→ 変化なし（0.5s）"])
        sc2 = screen_from("library.xml")
        sc2.elems[1].flags.append("disabled")
        sc2.hash = ui.fingerprint(sc2.elems)
        lines = actions.summarize(before, sc2, 0.5)
        self.assertIn("変化 2 か所", lines[0])
        sc3 = screen_from("library.xml", activity="EditorActivity")
        self.assertIn("LibraryActivity → EditorActivity", actions.summarize(before, sc3, 1.0)[0])


class SafetyTest(unittest.TestCase):
    def setUp(self):
        self.sc = screen_from("library.xml")
        from dp import config
        self.app = config.App(name="notes", package="com.example.notes", repo=Path("."), build="",
                              apk=[], code=["com.example.notes"], outward=[], launch="")

    def node(self, sel):
        kind, value, nth = ui.parse_target(sel)
        return ui.find(self.sc, kind, value)[0]

    def test_outward_needs_yes_on_every_device(self):
        for kind in ("emu", "test", "safe"):
            with self.assertRaises(Blocked) as cm:
                safety.check_press(FakeDev(kind), self.app, self.sc, self.node("desc:共有"))
            self.assertEqual(cm.exception.rule, "needs-human")
            note = safety.check_press(FakeDev(kind), self.app, self.sc, self.node("desc:共有"), yes=True)
            self.assertIn("--yes", note)

    def test_plain_button_passes(self):
        self.assertEqual(safety.check_press(FakeDev("safe"), self.app, self.sc, self.node("text:新しいノート")), "")

    def test_foreground_outside_app(self):
        sc = screen_from("library.xml", package="com.android.vending")
        with self.assertRaises(Blocked) as cm:
            safety.check_press(FakeDev("emu"), self.app, sc, None)
        self.assertEqual(cm.exception.rule, "foreground")

    def test_ops_by_kind(self):
        safety.require(FakeDev("emu"), "clear")
        safety.require(FakeDev("test"), "reinstall")
        with self.assertRaises(Blocked):
            safety.require(FakeDev("safe"), "clear")
        with self.assertRaises(Blocked):
            safety.require(FakeDev("safe"), "install")


class LogsTest(unittest.TestCase):
    def test_crash_and_errors(self):
        lines = logs.parse((FIX / "crash.logcat").read_text())
        self.assertEqual(len(lines), 16)
        names = logs.uid_names(10213)
        self.assertIn("u0_a213", names)
        mine = [l for l in lines if l.uid in names]
        crashes = logs.crash_blocks([l for l in mine if l.tag == "AndroidRuntime"],
                                    "com.example.notes", names)
        crash_keys = {(c.t, c.msg) for b in crashes for c in b}
        rest = [l for l in mine if (l.t, l.msg) not in crash_keys]
        out, counts = logs.report(rest, crashes, [], [], ["com.example.notes"])
        text = "\n".join(out)
        self.assertIn("CRASH", out[0])
        self.assertIn("IllegalStateException: page index -1", out[0])
        self.assertIn("at com.example.notes.ui.PageView.scrollTo(PageView.java:812)", text)
        self.assertIn("Caused by: java.lang.ArrayIndexOutOfBoundsException", text)
        self.assertIn("at com.example.notes.model.Book.page(Book.java:90)", text)
        self.assertNotIn("Instrumentation", text)
        self.assertIn("E x2 CoEdit", text)
        self.assertEqual(counts["E"], 2)
        self.assertEqual(counts["W"], 1)
        self.assertNotIn("NoteSync", text)
        out_w, _ = logs.report(rest, crashes, [], [], ["com.example.notes"], level="W")
        self.assertIn("NoteSync", "\n".join(out_w))


    def test_noise_filter(self):
        lines = logs.parse((FIX / "crash.logcat").read_text())
        kept, dropped = logs.noise(lines, [re.compile("^CoEdit: ")])
        self.assertEqual(dropped, 2)
        self.assertFalse(any(l.tag == "CoEdit" for l in kept))
        self.assertEqual(logs.noise(lines, []), (lines, 0))

    def test_device_noise_is_narrow(self):
        from dp import config
        pats = config.log_ignore()
        L = lambda tag, msg, lv="E": logs.Line(0.0, "", 1, 1, lv, tag, msg)  # noqa: E731
        lines = [L("BinderMonitor", "err open binder_delay errno=2"),
                 L("ImeBackDispatcher", "Ime callback not found. Ignoring unregisterReceivedCallback. "
                                        "callbackId: 232825731"),
                 L("BinderMonitor", "binder transaction to com.example.notes took 900ms"),
                 L("ImeBackDispatcher", "something the app caused")]
        kept, dropped = logs.noise(lines, pats)
        self.assertEqual(dropped, 2)
        self.assertEqual([l.msg for l in kept], [lines[2].msg, lines[3].msg])

    def test_errors_name_the_step_before(self):
        L = lambda t, tag, msg, lv="E": logs.Line(t, "", 1, 1, lv, tag, msg)  # noqa: E731
        t0 = 1_700_000_000.0
        markers = [L(t0, "DP", "step 11: launch", "I"),
                   L(t0 + 10, "DP", "step 12: tap 元に戻す", "I"),
                   L(t0 + 15, "DP", "step 13: tap やり直す", "I")]
        mine = [L(t0 + 5, "Once", "boom"),
                L(t0 + 10.2, "RippleDrawable", "anim error 1"),
                L(t0 + 10.3, "RippleDrawable", "anim error 2"),
                L(t0 + 15.1, "RippleDrawable", "anim error 3"),
                L(t0 + 16.4, "RippleDrawable", "anim error 4")]
        out, counts = logs.report(mine, [], [], markers, ["com.example.notes"])
        text = "\n".join(out)
        self.assertEqual(counts["E"], 5)
        once = out.index(next(l for l in out if "Once: boom" in l))
        self.assertEqual(out[once + 1], "  直前の操作: step 11: launch")
        self.assertIn("E x4 RippleDrawable", text)
        c = logs._clock
        self.assertIn(f"  直前の操作: step 12: tap 元に戻す（{c(t0 + 10.2)} x2）", out)
        self.assertIn(f"  直前の操作: step 13: tap やり直す（{c(t0 + 15.1)}、{c(t0 + 16.4)}）", out)
        # No markers (or none before the line): nothing is added.
        self.assertNotIn("直前の操作", "\n".join(logs.report(mine, [], [], [], [])[0]))
        early = [L(t0 - 1, "Early", "x")]
        self.assertNotIn("直前の操作", "\n".join(logs.report(early, [], [], markers, [])[0]))

    def test_full_text_mixes_in_markers(self):
        L = lambda t, tag, msg, lv="E": logs.Line(t, "", 1, 1, lv, tag, msg)  # noqa: E731
        t0 = 1_700_000_000.0
        text = logs.full_text([L(t0 + 1, "RippleDrawable", "anim error"), L(t0, "Same", "same time")],
                              [L(t0, "DP", "step 12: tap 元に戻す", "I")])
        c = logs._clock
        self.assertEqual(text.splitlines(), [f"{c(t0)} ---- step 12: tap 元に戻す ----",
                                             f"{c(t0)} E Same: same time",
                                             f"{c(t0 + 1)} E RippleDrawable: anim error"])


class InjectTest(unittest.TestCase):
    def test_stroke_keeps_corners_and_pace(self):
        lines = inject.stroke_lines([[(0, 0), (100, 0), (100, 50)]], stylus=True)
        self.assertEqual(lines[:3], ["src stylus", "dt 8", "down 0.0 0.0 0.60"])
        self.assertIn("move 100.0 0.0", lines)  # the corner itself is sent
        moves = [l for l in lines if l.startswith("move")]
        self.assertGreaterEqual(len(moves), 150 // 8)
        self.assertEqual(lines[-2], "up 100.0 50.0")

    def test_long_strokes_are_capped(self):
        lines = inject.stroke_lines([[(0, 0), (20000, 0)]])
        self.assertLessEqual(len([l for l in lines if l.startswith("move")]), 300)
        self.assertEqual(lines[2], "down 0.0 0.0 1.00")

    def test_pinch(self):
        lines = inject.pinch_lines(500, 500, 100, 400, steps=4)
        self.assertEqual(lines[2], "down2 450.0 500.0 550.0 500.0")
        self.assertEqual(lines[-1], "up2 300.0 500.0 700.0 500.0")
        v = inject.pinch_lines(500, 500, 100, 400, steps=4, vertical=True)
        self.assertEqual(v[2], "down2 500.0 450.0 500.0 550.0")

    def test_wave_stays_flat_in_a_tall_box(self):
        # A tall wave reads as a scratch-out scribble in note apps.
        (pts,) = actions.preset("wave", (0, 0, 1000, 3000))
        ys = [y for _, y in pts]
        self.assertLess(max(ys) - min(ys), (1000 * 0.6) / 4)

    def test_region_change_sees_thin_lines(self):
        a = Image.new("RGB", (1800, 2880), "white")
        b = a.copy()
        ImageDraw.Draw(b).line([(400, 900), (1400, 1500)], fill=(150, 170, 40), width=3)
        pct = shot.region_change(a, b, (300, 800, 1500, 1600))
        self.assertGreater(pct, 0.1)
        self.assertEqual(shot.region_change(a, a.copy(), (300, 800, 1500, 1600)), 0)


class BuildTest(unittest.TestCase):
    def test_errors(self):
        errs = build.parse_errors((FIX / "kotlin-error.txt").read_text(), Path("/home/u/apps/cards"))
        self.assertEqual(errs[0], "app/src/main/kotlin/com/example/cards/Deck.kt:12:5: Unresolved reference 'foo'.")
        self.assertEqual(len([e for e in errs if "Deck.kt" in e]), 1)
        self.assertTrue(any(e.startswith("app/src/main/java/com/example/cards/A.java:40: cannot find symbol") for e in errs))
        self.assertTrue(any(e.startswith("Gradle: Execution failed for task ':app:compileDebugKotlin'.") for e in errs))
        self.assertFalse(any("Old.kt" in e for e in errs))


class FlowTest(unittest.TestCase):
    def test_range(self):
        self.assertEqual(flow.parse_range("31-33,38", 0), [31, 32, 33, 38])

    def test_presets_inside_box(self):
        for name in actions.PRESETS:
            for stroke in actions.preset(name, (100, 100, 300, 200)):
                for x, y in stroke:
                    self.assertTrue(100 <= x <= 300 and 100 <= y <= 200, (name, x, y))


class PerfTest(unittest.TestCase):
    GFX = """Applications Graphics Acceleration Info:
** Graphics info for pid 1234 [com.example.notes] **

Stats since: 123456789ns
Total frames rendered: 1204
Janky frames: 825 (68.52%)
Janky frames (legacy): 31 (2.57%)
50th percentile: 10ms
90th percentile: 15ms
95th percentile: 18ms
99th percentile: 24ms
Number Missed Vsync: 15
Number High input latency: 168
Number Slow UI thread: 825
Number Slow bitmap uploads: 0
Number Slow issue draw commands: 391
Number Frame deadline missed: 825
Number Frame deadline missed (legacy): 12
"""
    MEM = """Applications Memory Usage (in Kilobytes):
 App Summary
                       Pss(KB)                        Rss(KB)
                        ------                         ------
           Java Heap:    19968                          31000
         Native Heap:    51600                          52000
                Code:    88064                         120000
               Stack:     1900                           1900
            Graphics:    96768                          96768
       Private Other:     8700
              System:    16500
             Unknown:                                    2000

           TOTAL PSS:   283572            TOTAL RSS:   303668       TOTAL SWAP PSS:      120

 Objects
               Views:       10         ViewRootImpl:        1
         AppContexts:        5           Activities:        1
            WebViews:        0
"""

    def test_start(self):
        out = "Starting: Intent { cmp=a/.Main }\nStatus: ok\nLaunchState: COLD\nTotalTime: 1491\nWaitTime: 1503\nComplete"
        r = perf.parse_start(out)
        self.assertEqual((r["total"], r["wait"], r["state"]), (1491, 1503, "COLD"))
        s = perf.start_summary([r, {"total": 1672, "wait": 1, "state": "COLD"}, {"total": 1473, "wait": 1, "state": "WARM"}])
        self.assertEqual((s["median"], s["not_cold"]), (1491, 1))
        self.assertIsNone(perf.start_summary([perf.parse_start("Error: Activity class does not exist")])["median"])

    def test_frames_ignores_the_legacy_lines(self):
        f = perf.parse_frames(self.GFX)
        self.assertEqual((f["total"], f["janky"], f["janky_pct"]), (1204, 825, 68.52))
        self.assertEqual(f["pct"], {50: 10, 90: 15, 95: 18, 99: 24})
        self.assertEqual(f["counts"]["Frame deadline missed"], 825)
        self.assertEqual(f["counts"]["Slow bitmap uploads"], 0)
        text = "\n".join(perf.frames_lines(f))
        self.assertIn("68.52%", text)
        self.assertNotIn("Slow bitmap uploads", text)
        self.assertFalse(perf.parse_frames("No process found for: com.example")["found"])

    def test_mem(self):
        m = perf.parse_mem(self.MEM)
        self.assertEqual(m["total_pss"], 283572)
        self.assertEqual(m["summary"]["Java Heap"], 19968)
        self.assertEqual(m["summary"]["Graphics"], 96768)
        self.assertEqual((m["objects"]["Views"], m["objects"]["ViewRootImpl"], m["objects"]["Activities"]), (10, 1, 1))
        self.assertIsNone(perf.parse_mem("No process found for: com.example")["total_pss"])

    def test_apk_groups(self):
        files = [("classes.dex", 900, 400), ("classes2.dex", 100, 50), ("lib/arm64-v8a/a.so", 500, 300),
                 ("lib/arm64-v8a/b.so", 100, 60), ("assets/dict/x/y.bin", 9000, 2500), ("res/a.xml", 10, 5)]
        g = perf.apk_groups(files, depth=2, top=3)
        self.assertEqual(g[0], ("assets/dict/", 9000, 2500))
        self.assertEqual(g[1], ("*.dex", 1000, 450))
        self.assertEqual(g[2], ("lib/arm64-v8a/", 600, 360))


class TraceTest(unittest.TestCase):
    # The journal steps of a real run (device epoch seconds); the fixture's trace starts at realtime 1795210555.13.
    STEPS = [{"n": 160, "cmd": "trace start --max 60", "dev_t": 1795210555.0647554},
             {"n": 161, "cmd": "tap text:ページ一覧を開く", "dev_t": 1795210560.9172237},
             {"n": 162, "cmd": "scroll down", "dev_t": 1795210568.5490625},
             {"n": 163, "cmd": "tap 'text:ページ 2'", "dev_t": 1795210576.9170756},
             {"n": 166, "cmd": "trace stop", "dev_t": 1795210594.434743}]

    def rows(self):
        rows = trace.parse_rows((FIX / "trace-rows.csv").read_text())
        return rows, trace.step_markers(rows, self.STEPS)

    def test_frames_are_counted_once_per_app_frame_not_per_layer(self):
        # A SurfaceView frame has a row per layer (the view, its background, BLAST) with one surface frame
        # token; on a real trace that listed the same 126 ms frame three times and counted 145 frames, not 134.
        q = re.sub(r"\s+", " ", trace.QUERY)
        self.assertIn("GROUP BY f.upid, coalesce(f.surface_frame_token, -f.id)", q)
        self.assertIn("SELECT min(f.ts) AS ts, max(f.dur) AS dur, f.jank_type FROM actual_frame_timeline_slice", q)

    def test_config_has_package_duration_and_known_fields(self):
        cfg = trace.perfetto_config("com.example.notes", 45)
        self.assertIn('atrace_apps: "com.example.notes"', cfg)
        self.assertIn("duration_ms: 45000", cfg)
        self.assertEqual(cfg.count("fill_policy: RING_BUFFER"), 2)
        self.assertNotIn("android.log", cfg)
        self.assertIn('ftrace_events: "sched/sched_blocked_reason"', cfg)
        self.assertIn('atrace_categories: "binder_driver"', cfg)
        self.assertIn('ftrace_events: "sched/sched_switch"', cfg)
        with self.assertRaises(Fail):
            trace.perfetto_config("bad'pkg", 5)

    def test_query_quotes_the_package(self):
        sql = trace.query_sql("com.example.notes")
        self.assertIn("name = 'com.example.notes'", sql)
        self.assertIn("substr(name, 1, 18) = 'com.example.notes:'", sql)

    def test_parse_rows_reads_quoted_csv_and_blank_lines(self):
        text = '"k","name","n","dur","tot","ts"\n"work","a, ""b""",2,5,7,9\n\n"k","name","n","dur","tot","ts"\n"gc","",1,2,3,4\n'
        rows = trace.parse_rows(text)
        self.assertEqual([r["k"] for r in rows], ["work", "gc"])
        self.assertEqual(rows[0]["name"], 'a, "b"')
        self.assertEqual(rows[0]["tot"], 7)

    def test_query_strips_quotes_from_names(self):
        # trace_processor_shell prints quotes inside a CSV field unescaped, which would break parsing.
        self.assertIn("replace(replace(name, '\"', ''''), char(10), ' ')", trace.query_sql("com.example.notes"))

    def startup_rows(self, ttid=1400_000_000, extra=()):
        base = trace.parse_rows((FIX / "trace-rows.csv").read_text())
        ms = 1_000_000
        rows = [{"k": "startup", "name": "cold", "n": 7, "dur": 1000 * ms, "tot": ttid, "ts": base[0]["ts"] + 3 * 10**9}]
        parts = [("activity_start", 300), ("verify_class", 250), ("open_dex_files_from_oat", 150), ("binder", 100),
                 ("io", 50), ("Running", 40), ("bind_application", 30), ("choreographer_do_frame", 30),
                 ("inflate", 20), ("S", 20), ("mystery", 10)]
        rows += [{"k": "sbreak", "name": r, "n": 7, "dur": d * ms, "tot": 1, "ts": 0} for r, d in parts]
        rows += [{"k": "sbreak", "name": "binder", "n": 8, "dur": 5 * ms, "tot": 1, "ts": 0}, *extra]
        return base + rows

    def test_startup_section_comes_first_with_labels_and_percentages(self):
        rows = self.startup_rows()
        head, lines, fields = trace.summarize(rows, trace.step_markers(rows, self.STEPS))
        self.assertEqual(lines[0], "起動 cold 1000ms（+3.0s）  最初の表示（TTID）1400ms（step 160: trace start --max 60）")
        self.assertEqual(lines[1], "  起動の内訳:")
        self.assertEqual(lines[2], "    Activity の開始 activity_start 300ms（30%）")
        self.assertEqual(lines[3], "    クラスの検証 verify_class 250ms（25%）")
        self.assertEqual(lines[7], "    メインスレッド実行（ほかに当たらない分） Running 40ms（4%）")
        self.assertEqual(lines[10], "    その他 50ms（5%）")  # 8 shown, the other three folded
        self.assertTrue(lines[11].startswith("フレーム"))
        self.assertEqual(fields["startups"], [{"id": 7, "type": "cold", "dur_ms": 1000.0, "ttid_ms": 1400.0, "ts_s": 3.0}])
        bd = fields["startup_breakdown"]
        self.assertEqual(bd[0], {"reason": "activity_start", "label": "Activity の開始", "ms": 300.0, "pct": 30.0})
        self.assertEqual(bd[-1]["reason"], "other")
        self.assertEqual(len(bd), 9)

    def test_unknown_reason_is_shown_as_is(self):
        rows = self.startup_rows()
        for r in rows:
            if r["name"] == "mystery":
                r["dur"] = 999_000_000  # biggest now, so it is in the top 8
        _, lines, _ = trace.summarize(rows, [])
        self.assertIn("    mystery 999ms（100%）", lines)

    def test_late_ttid_gets_a_note_and_a_missing_one_is_left_out(self):
        _, lines, _ = trace.summarize(self.startup_rows(ttid=3758_000_000), [])
        self.assertTrue(lines[1].startswith("  最初の表示が起動の終わりよりだいぶ後です（3758ms と 1000ms）"))
        _, lines, fields = trace.summarize(self.startup_rows(ttid=0), [])
        self.assertEqual(lines[0], "起動 cold 1000ms（+3.0s）")
        self.assertIsNone(fields["startups"][0]["ttid_ms"])
        self.assertEqual(lines[1], "  起動の内訳:")

    def test_no_startup_rows_means_no_startup_section(self):
        rows, markers = self.rows()
        _, lines, fields = trace.summarize(rows, markers)
        self.assertNotIn("startups", fields)
        self.assertFalse(any("起動" in l for l in lines))
        self.assertTrue(lines[0].startswith("フレーム") or "プロセス" in lines[0])

    def test_query_includes_the_startup_modules_and_the_package(self):
        sql = trace.query_sql("com.example.notes")
        for mod in ("startups", "time_to_display", "startup_breakdowns"):
            self.assertIn(f"INCLUDE PERFETTO MODULE android.startup.{mod};", sql)
        self.assertTrue(sql.lstrip().startswith("INCLUDE PERFETTO MODULE"))
        self.assertIn("a.package = 'com.example.notes'", sql)
        self.assertIn("'sbreak'", sql)

    def test_remote_path_is_unique_per_app_and_run(self):
        a = trace.remote_path("com.example.a", 1795210555.9)
        self.assertEqual(a, "/data/misc/perfetto-traces/dp-com.example.a-1795210555.pftrace")
        self.assertNotEqual(a, trace.remote_path("com.example.b", 1795210555.9))
        self.assertNotEqual(a, trace.remote_path("com.example.a", 1795210600))

    def test_steps_are_placed_by_device_realtime(self):
        rows, markers = self.rows()
        self.assertEqual([(round(m.t, 1), m.msg) for m in markers][:3],
                         [(-0.1, "step 160: trace start --max 60"), (5.8, "step 161: tap text:ページ一覧を開く"),
                          (13.4, "step 162: scroll down")])

    def test_no_realtime_anchor_means_no_steps(self):
        rows, _ = self.rows()
        rows = [dict(r, dur=0) if r["k"] == "anchor" else r for r in rows]
        self.assertEqual(trace.step_markers(rows, self.STEPS), [])

    def test_summarize_frames_states_and_work(self):
        rows, markers = self.rows()
        head, lines, fields = trace.summarize(rows, markers)
        # Steps 163 and 166 come after this 16.3 s span ended, so they are not in the range.
        self.assertEqual(head, "trace 16.3 秒（step 160–162）")
        self.assertEqual(fields["frames"]["total"], 379)
        self.assertEqual(fields["frames"]["janky"], 4)
        self.assertEqual(fields["frames"]["types"], {"App Deadline Missed": 4})
        self.assertEqual(fields["main_thread_s"]["Runnable"], 0.08)
        self.assertEqual(fields["work"][0]["name"], "traversal")
        self.assertEqual(len(fields["work"]), trace.MAX_WORK)
        self.assertEqual(fields["binder"]["count"], 52)
        self.assertEqual(fields["gc"], {"count": 3, "total_ms": 20.1, "max_ms": 12.4})
        text = "\n".join(lines)
        self.assertIn("フレーム 379  遅い 4（1.1%）  App Deadline Missed 4", text)
        self.assertIn("Running 0.5秒（3%）", text)
        self.assertIn("AIDL IActivityManager::getRunningAppProcesses", text)
        self.assertLessEqual(len(lines), 20)

    def test_longest_frame_at_realtime_1795210563_9_is_step_161(self):
        rows, markers = self.rows()
        _, lines, _ = trace.summarize(rows, markers)
        frame = next(l for l in lines if l.startswith("    +8.8s 90ms"))
        self.assertTrue(frame.endswith("（step 161: tap text:ページ一覧を開く）"))
        self.assertTrue(next(l for l in lines if l.startswith("GC ")).endswith("（step 160: trace start --max 60）"))

    def test_stuffing_alone_is_not_jank_and_types_are_split(self):
        rows = [{"k": "jank", "name": n, "n": c, "dur": 0, "tot": 0, "ts": 0} for n, c in (
            ("None", 10), ("Buffer Stuffing", 5), ("SurfaceFlinger Stuffing", 4),
            ("App Deadline Missed, Buffer Stuffing", 2), ("App Deadline Missed", 1))]
        f = trace.frame_fields(rows)
        self.assertEqual((f["total"], f["janky"], f["types"]), (22, 3, {"App Deadline Missed": 3}))

    def test_io_wait_and_kernel_wait_are_separate(self):
        rows, markers = self.rows()
        self.assertEqual(trace.state_seconds(rows)["I/O"], 0)
        self.assertGreater(trace.state_seconds(rows)["カーネル待ち"], 0)
        rows.append({"k": "state", "name": "IO", "n": 1, "dur": 2_000_000_000, "tot": 0, "ts": 0})
        self.assertEqual(trace.state_seconds(rows)["I/O"], 2.0)

    def test_several_processes_are_said_out_loud(self):
        rows, markers = self.rows()
        rows.append({"k": "app", "name": "com.android.systemui:sub", "n": 4000, "dur": 0, "tot": 0, "ts": 0})
        head, lines, fields = trace.summarize(rows, markers)
        self.assertEqual(fields["processes"], 2)
        self.assertIn("2 個のプロセス", lines[0])

    def test_no_frames_text_does_not_claim_the_screen_was_still(self):
        rows, markers = self.rows()
        rows = [r for r in rows if r["k"] not in ("jank", "ftop", "dofr", "dtop")]
        _, lines, _ = trace.summarize(rows, markers)
        self.assertIn("記録した 16.3 秒の間に、アプリのフレームはありませんでした", lines)

    def test_steps_before_the_first_one_get_no_label(self):
        rows, markers = self.rows()
        _, lines, _ = trace.summarize(rows, [m for m in markers if m.t > 1.9])
        self.assertNotIn("（step", next(l for l in lines if l.startswith("  traversal")))

    def test_choreographer_fallback_without_frametimeline(self):
        rows, markers = self.rows()
        rows = [r for r in rows if r["k"] not in ("jank", "ftop")]
        _, lines, fields = trace.summarize(rows, markers)
        self.assertEqual(fields["frames"]["source"], "choreographer")
        self.assertEqual(fields["frames"]["total"], 247)
        self.assertEqual(fields["frames"]["janky"], 3)
        self.assertIn("Choreographer#doFrame", lines[0])

    def test_no_app_process_is_a_failure(self):
        rows, markers = self.rows()
        with self.assertRaises(Fail):
            trace.summarize([r for r in rows if r["k"] != "app"], markers)

    def test_work_names_lose_instance_ids(self):
        rows = [{"k": "work", "name": f"ViewPostImeInputStage id=0x{i}f", "n": 1, "dur": i * 1000000, "tot": i * 1000000,
                 "ts": i} for i in (1, 2)]
        merged = trace.merge_work(rows)
        self.assertEqual([(r["name"], r["n"], r["dur"], r["ts"]) for r in merged], [("ViewPostImeInputStage", 2, 2000000, 2)])

    def test_work_names_lose_long_paths(self):
        base = "/data/app/~~mFaTHKaeQCtMHRfVMtMotA==/io.github.example-Wrl4URhcc11gECGCG3JvKg==/base.apk"
        self.assertEqual(trace.short_paths(f"Verify dex file {base}!classes3.dex"), "Verify dex file base.apk!classes3.dex")
        self.assertEqual(trace.short_paths(f"OpenDexFilesFromOat({base})"), "OpenDexFilesFromOat(base.apk)")
        self.assertEqual(trace.short_paths("Open dex file /system/framework/framework.jar"), "Open dex file framework.jar")
        for name in ("relayoutWindow#first=true/resize=true/vis=false", "measure", "Lock contention on a monitor lock (owner tid: 9377)"):
            self.assertEqual(trace.short_paths(name), name)
        rows = [{"k": "work", "name": f"Verify dex file {base}!classes{i}.dex", "n": 1, "dur": i, "tot": i, "ts": i}
                for i in (2, 3)]
        self.assertEqual([r["name"] for r in trace.merge_work(rows)],
                         ["Verify dex file base.apk!classes3.dex", "Verify dex file base.apk!classes2.dex"])

    def test_aidl_name(self):
        self.assertEqual(trace.aidl_name("AIDL::cpp::IFoo::bar::cppClient"), "IFoo::bar")
        self.assertEqual(trace.aidl_name("AIDL::java::IFoo::bar::server"), "IFoo::bar")

    def _zip(self, inner="linux-amd64/trace_processor_shell", data=b"#!/bin/sh\n"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(inner, data)
        return buf.getvalue()

    def test_digest_check_rejects_a_wrong_file(self):
        with self.assertRaises(Fail) as cm:
            trace.check_digest(self._zip(), "linux-amd64")
        self.assertIn("ハッシュ", cm.exception.msg)
        self.assertEqual(set(trace.DIGESTS), {"linux-amd64", "linux-arm64", "mac-amd64", "mac-arm64"})

    def test_digest_check_accepts_the_matching_file(self):
        data = self._zip()
        import hashlib
        orig = dict(trace.DIGESTS)
        try:
            trace.DIGESTS["linux-amd64"] = hashlib.sha256(data).hexdigest()
            trace.check_digest(data, "linux-amd64")
        finally:
            trace.DIGESTS.update(orig)

    def test_concurrent_extract_leaves_no_part_files(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "trace_processor_shell"
            trace.extract_shell(self._zip(), dest)
            trace.extract_shell(self._zip(), dest)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["trace_processor_shell"])

    def test_broken_zip_is_a_failure_not_a_traceback(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(Fail):
                trace.extract_shell(b"not a zip", Path(d) / "x")
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_bad_download_is_never_written_or_run(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "tp" / "trace_processor_shell"
            fake = mock.MagicMock()
            fake.__enter__.return_value.read.return_value = self._zip()
            with mock.patch("urllib.request.urlopen", return_value=fake):
                with self.assertRaises(Fail):
                    trace.download_shell("linux-amd64", dest)
            self.assertFalse(dest.exists())

    def test_extract_takes_only_the_shell_and_makes_it_executable(self):
        import os
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "x" / "trace_processor_shell"
            trace.extract_shell(self._zip(), dest)
            self.assertTrue(os.access(dest, os.X_OK))
            self.assertEqual([p.name for p in dest.parent.iterdir()], ["trace_processor_shell"])
            with self.assertRaises(Fail):
                trace.extract_shell(self._zip("linux-amd64/perfetto"), Path(d) / "y" / "trace_processor_shell")


class TraceCliTest(unittest.TestCase):
    """The device side of dp trace, against a fake adb."""
    TRACE = None  # set by the tests that need a real file to pull

    AM_OK = "Status: ok\nLaunchState: COLD\nTotalTime: 1180\nWaitTime: 1190\n"

    def make(self, tmp, cmdline="perfetto --background", boot="b1", remote_exists=True, alive_at_stop=True,
             am_out=AM_OK, am_err="", am_rc=0):
        import types
        from unittest import mock
        from dp import cli, config
        from dp.state import State
        fake = types.SimpleNamespace(calls=[], alive=alive_at_stop, killed=False)
        app = config.App(name="notes", package="com.example.notes", repo=Path(tmp), launch=".MainActivity")

        class Adb:
            def run(s, *a, input=None, **k):
                fake.calls.append(a)
                if a[0] == "shell" and a[1].startswith("am start"):
                    if am_rc == "timeout":
                        raise Fail("adb が 60 秒で終わりませんでした: adb shell am start")
                    return subprocess.CompletedProcess(a, am_rc, am_out, am_err)
                if a[0] == "shell":
                    fake.input = input
                    return subprocess.CompletedProcess(a, 0, "4242\n", "")
                Path(a[2]).write_bytes(b"x")
                return subprocess.CompletedProcess(a, 0, "", "")

            def sh(s, cmd, timeout=0, check=False):
                fake.calls.append(cmd)
                if cmd.startswith("log -t"):
                    return "1700000100.5\n"
                if cmd.startswith("am start"):
                    return am_out
                if cmd.startswith("kill"):
                    fake.killed, fake.alive = True, False
                    return ""
                if "boot_id" in cmd and "cmdline" in cmd:
                    return boot + "\n" + (cmdline if fake.alive else "")
                if "boot_id" in cmd:
                    return "b1\n"
                if cmd.startswith("[ -f"):
                    return "yes" if remote_exists else "no"
                return ""

        dev = types.SimpleNamespace(serial="x", api=34, adb=Adb(), epoch=lambda: 1.0)
        ctx = cli.Ctx.__new__(cli.Ctx)
        ctx.args, ctx.app, ctx.state, ctx._dev, ctx.in_flow, ctx.flow_yes = types.SimpleNamespace(), app, State(app), dev, False, False
        return cli, ctx, fake

    def args(self, what, **kw):
        import types
        return types.SimpleNamespace(what=what, max=30, file=None, **{"wait": 5.0, **kw})

    def start(self, tmp, **kw):
        cli, ctx, fake = self.make(tmp, **kw)
        res = cli.c_trace(ctx, self.args("start"))
        self.assertEqual(res.code, 0, res.render())
        return cli, ctx, fake

    def test_start_stores_boot_id_and_a_remote_file_of_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, ctx, fake = self.start(tmp)
            cur = ctx.dstate["trace"]
            self.assertEqual((cur["pid"], cur["boot_id"], cur["n"]), (4242, "b1", 1))
            self.assertRegex(cur["remote"], r"/dp-com\.example\.notes-1700000100\.pftrace$")
            self.assertIn("duration_ms: 30000", fake.input)

    def test_stop_kills_only_our_perfetto(self):
        with tempfile.TemporaryDirectory() as tmp:
            from unittest import mock
            cli, ctx, fake = self.start(tmp, cmdline="/system/bin/surfaceflinger")
            with mock.patch.object(cli.trace, "analyze", return_value=("trace 30.0 秒", [], {"seconds": 30.0})):
                res = cli.c_trace(ctx, self.args("stop"))
            self.assertFalse(fake.killed)  # pid reused by another process: counts as finished
            self.assertEqual(res.lines[0], "--max 30 秒で自動で止まっていました。そのあとの操作は入っていません")

    def test_a_short_trace_that_ended_early_is_not_called_max(self):
        with tempfile.TemporaryDirectory() as tmp:
            from unittest import mock
            cli, ctx, fake = self.start(tmp, cmdline="")
            with mock.patch.object(cli.trace, "analyze", return_value=("trace 4.4 秒", [], {"seconds": 4.4})):
                res = cli.c_trace(ctx, self.args("stop"))
            self.assertNotIn("--max", res.lines[0])
            self.assertIn("dp trace stop の前に記録が終わっていました", res.lines[0])

    def test_stop_ignores_a_pid_from_another_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.start(tmp)
            ctx.dstate["trace"]["boot_id"] = "old-boot"
            ctx.state.save()  # stop reads the trace state again from disk
            cli.c_trace(ctx, self.args("stop"))
            self.assertFalse(fake.killed)

    def test_a_second_start_or_stop_waits_for_none_and_says_why(self):
        import fcntl
        from dp.out import Fail
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.start(tmp)
            with open(ctx.state.dir / "trace.lock", "w") as held:  # another dp trace stop is running
                fcntl.flock(held, fcntl.LOCK_EX)
                for what in ("stop", "start"):
                    with self.assertRaises(Fail) as e:
                        cli.c_trace(ctx, self.args(what))
                    self.assertIn("別の dp trace start / stop が実行中", e.exception.msg)
            self.assertFalse(fake.killed)
            self.assertIn("trace", ctx.dstate)
            from unittest import mock
            with mock.patch.object(cli.trace, "analyze", return_value=("trace 1.0 秒", [], {"seconds": 1.0})):
                self.assertEqual(cli.c_trace(ctx, self.args("stop")).code, 0)  # free again once released

    def test_stop_after_another_stop_finished_sees_the_cleared_state(self):
        from unittest import mock
        from dp.state import State
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.start(tmp)
            _, other, other_fake = self.make(tmp)  # a second dp process that loaded the state while recording
            self.assertIn("trace", other.dstate)
            with mock.patch.object(cli.trace, "analyze", return_value=("trace 1.0 秒", [], {"seconds": 1.0})):
                self.assertEqual(cli.c_trace(ctx, self.args("stop")).code, 0)
                res = cli.c_trace(other, self.args("stop"))
            self.assertEqual(res.code, 1)
            self.assertIn("記録していません", res.first_line())
            self.assertFalse(other_fake.killed)
            self.assertFalse(any("pull" in str(c) for c in other_fake.calls))
            other.state.save()  # what main() does at the end must not bring the old trace back
            self.assertNotIn("trace", State(ctx.app).dev("x"))

    def test_stop_with_a_lost_file_clears_the_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.start(tmp, remote_exists=False)
            res = cli.c_trace(ctx, self.args("stop"))
            self.assertEqual(res.code, 1)
            self.assertIn("やり直して", "\n".join(res.lines))
            self.assertNotIn("trace", ctx.dstate)

    def test_stop_saves_the_journal_steps_beside_the_trace(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.start(tmp)
            ctx.state.next_step()
            ctx.state.journal({"n": 2, "cmd": "tap text:OK", "dev": "x", "dev_t": 1700000105.0})
            ctx.state.journal({"n": 9, "cmd": "tap other-device", "dev": "y", "dev_t": 1700000106.0})
            with mock.patch.object(cli.trace, "analyze", return_value=("trace 1.0 秒", [], {})) as an:
                res = cli.c_trace(ctx, self.args("stop"))
            self.assertEqual(res.code, 0, res.render())
            steps = an.call_args[0][2]
            self.assertEqual([(s["n"], s["cmd"]) for s in steps], [(1, "trace start --max 30"), (2, "tap text:OK"), (3, "trace stop")])
            side = json.loads(next(Path(tmp).glob(".dp/runs/*-trace/trace.json")).read_text())
            self.assertEqual(side["steps"], steps)
            self.assertNotIn("trace", ctx.dstate)
            self.assertTrue(fake.killed)


    def launch(self, tmp, **kw):
        from unittest import mock
        cli, ctx, fake = self.make(tmp, **kw)
        rows = {"startups": [{"id": 1, "type": "cold", "dur_ms": 1205.0, "ttid_ms": 1576.0, "ts_s": 1.0}]}
        with mock.patch.object(cli.time, "sleep") as sl, \
             mock.patch.object(cli.trace, "analyze", return_value=("trace 6.5 秒（step 1）", ["フレーム 3"], rows)) as an:
            res = cli.c_trace(ctx, self.args("launch"))
        return cli, ctx, fake, res, sl, an

    def test_launch_runs_force_stop_perfetto_am_start_then_kill_and_pull(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake, res, sl, an = self.launch(tmp)
            self.assertEqual(res.code, 0, res.render())
            keys = ("force-stop", "perfetto --background", "am start", "kill -TERM", "rm -f")
            kinds = []
            for c in fake.calls:
                if c[0] == "pull":
                    kinds.append("pull")
                elif isinstance(c, str) or c[0] == "shell":
                    text = c if isinstance(c, str) else c[1]
                    kinds += [k for k in keys if k in text][:1]
            self.assertEqual(kinds, ["force-stop", "perfetto --background", "am start", "kill -TERM", "pull", "rm -f"])
            self.assertIn("duration_ms: 82000", fake.input)  # ceil(1.5 + 60 + 5) + 15: a 60 s start still fits
            self.assertTrue(any(c == cli.PERFETTO_WARMUP for (c,), _ in sl.call_args_list))
            self.assertEqual(res.head, "trace launch cold 1205ms（最初の表示 1576ms・am start 1180ms）")
            self.assertEqual(res.lines[0], "trace 6.5 秒（step 1）")
            self.assertEqual(ctx.dstate["launch_t"], 1700000100.5)
            self.assertNotIn("trace", ctx.dstate)
            side = json.loads(next(Path(tmp).glob(".dp/runs/*-trace/trace.json")).read_text())
            self.assertEqual(side["launch"]["wait"], 5.0)
            self.assertEqual(side["launch"]["am_start"]["total"], 1180)
            self.assertEqual([(s["n"], s["cmd"]) for s in side["steps"]], [(1, "trace launch --wait 5")])

    def test_launch_without_a_startup_in_the_trace_still_succeeds_with_a_hint(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.make(tmp)
            with mock.patch.object(cli.time, "sleep"), \
                 mock.patch.object(cli.trace, "analyze", return_value=("trace 6.5 秒", ["フレーム 3"], {})):
                res = cli.c_trace(ctx, self.args("launch"))
            self.assertEqual(res.code, 0)
            self.assertEqual(res.head, "trace launch: トレースに起動が見つかりません")
            self.assertIn("1180ms", res.lines[1])

    def test_launch_failure_cleans_up_and_is_ng(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.make(tmp, am_out="Error: Activity class does not exist.\n")
            with mock.patch.object(cli.time, "sleep"):
                res = cli.c_trace(ctx, self.args("launch"))
            self.assertEqual(res.code, 1)
            self.assertEqual(res.head, "trace launch: 起動できません")
            self.assertTrue(fake.killed)
            self.assertTrue(any(isinstance(c, str) and c.startswith("rm -f /data/misc/perfetto-traces/") for c in fake.calls))
            self.assertNotIn("trace", ctx.dstate)
            self.assertFalse(any(isinstance(c, tuple) and c[0] == "pull" for c in fake.calls))

    def test_launch_failure_only_on_stderr_or_exit_code_is_ng(self):
        from unittest import mock
        cases = [dict(am_out="", am_err="Error type 3\nError: Activity class {x} does not exist.\n", am_rc=1),
                 dict(am_out="", am_err="Security exception: Permission Denial\n", am_rc=255),
                 dict(am_out="", am_err="", am_rc=1),
                 dict(am_rc="timeout")]
        for kw in cases:
            with self.subTest(**{k: str(v) for k, v in kw.items()}), tempfile.TemporaryDirectory() as tmp:
                cli, ctx, fake = self.make(tmp, **kw)
                with mock.patch.object(cli.time, "sleep"):
                    res = cli.c_trace(ctx, self.args("launch"))
                self.assertEqual(res.code, 1, res.render())
                self.assertEqual(res.head, "trace launch: 起動できません")
                self.assertTrue(res.lines)
                self.assertTrue(fake.killed)
                self.assertNotIn("trace", ctx.dstate)
                self.assertFalse(any(isinstance(c, tuple) and c[0] == "pull" for c in fake.calls))

    def test_launch_is_refused_while_a_trace_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.start(tmp)
            res = cli.c_trace(ctx, self.args("launch"))
            self.assertEqual(res.code, 1)
            self.assertIn("trace launch: 記録中です", res.head)
            self.assertFalse(any(isinstance(c, str) and "force-stop" in c for c in fake.calls))
            self.assertIn("trace", ctx.dstate)

    def test_report_shows_the_launch_head_from_trace_json(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake, res, sl, an = self.launch(tmp)
            pf = next(Path(tmp).glob(".dp/runs/*-trace/trace.pftrace"))
            import types
            with mock.patch.object(cli.trace, "analyze", return_value=("trace 6.5 秒", [], {"startups": [
                    {"id": 1, "type": "warm", "dur_ms": 300.0, "ttid_ms": None, "ts_s": 1.0}]})):
                r = cli._trace_report(ctx, types.SimpleNamespace(file=str(pf)), ctx.app)
            self.assertEqual(r.head, "trace launch warm 300ms（am start 1180ms）")


class RecordTest(unittest.TestCase):
    """The PC side of dp record: the device command line, frame times, labels, and the contact sheet."""

    def test_command_runs_screenrecord_in_the_background_and_prints_its_pid(self):
        cmd = record.command("/data/local/tmp/dp-rec-a-1.mp4", 500, "1280x800", 8)
        self.assertTrue(cmd.startswith("nohup screenrecord --time-limit 180 --size 1280x800 --bit-rate 8000000 "))
        self.assertTrue(cmd.endswith(">/data/local/tmp/dp-rec-a-1.mp4.log 2>&1 & echo $!"))
        with self.assertRaises(Fail):
            record.command("/x", 5, "1280;rm -rf /")
        with self.assertRaises(Fail):
            record.remote_path("a;b", 1)
        self.assertEqual(record.remote_path("com.example.notes", 1700000100.7, 12),
                         "/data/local/tmp/dp-rec-com.example.notes-1700000100-12.mp4")

    def test_frame_times_cover_the_window_and_stay_inside_the_video(self):
        self.assertEqual(record.frame_times(4.0, 5), [0.0, 1.0, 2.0, 3.0, 4.0])
        self.assertEqual(record.frame_times(4.0, 3, 1.0, 2.0), [1.0, 1.5, 2.0])
        self.assertEqual(record.frame_times(4.0, 1), [2.0])
        self.assertEqual(record.frame_times(2.0, 2, 1.0, 99), [1.0, 2.0])
        self.assertEqual(len(record.frame_times(10.0, 500)), record.MAX_FRAMES)

    def test_frames_are_labelled_with_the_step_they_follow(self):
        steps = [{"n": 4, "cmd": "record start", "dev_t": 100.2}, {"n": 5, "cmd": "tap 3", "dev_t": 101.5},
                 {"n": 6, "cmd": "record stop", "dev_t": None}]
        offsets = record.step_offsets(steps, 100.0)
        self.assertEqual(offsets, [(0.2, "step 4: record start"), (1.5, "step 5: tap 3")])
        self.assertEqual(record.label_for(0.1, offsets), "0.10s")
        self.assertEqual(record.label_for(1.75, offsets), "1.75s  after step 5")

    def test_without_ffmpeg_only_the_mp4_is_kept_and_it_says_so(self):
        from unittest import mock
        with mock.patch.object(record.shutil, "which", return_value=None):
            lines, fields = record.frames(Path("/nowhere/video.mp4"))
        self.assertIn("ffmpeg", lines[0])
        self.assertEqual(fields["frames"], [])

    @unittest.skipUnless(record.tools(), "ffmpeg がない")
    def test_frames_and_a_contact_sheet_from_a_real_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x640:rate=10:duration=2",
                            "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
            _, ext = record.frames(video, 1)  # not one of dp's run folders: a folder named after the video
            self.assertIn("video-frames", ext["sheet"])
            video.with_name("record.json").write_text("{}")
            lines, fields = record.frames(video, 6, offsets=[(0.5, "step 2: tap 3")])
            self.assertEqual(len(fields["frames"]), 6)
            self.assertAlmostEqual(fields["duration"], 2.0, delta=0.2)
            with Image.open(fields["sheet"]) as sheet:
                width = sheet.width
            self.assertEqual(width, 4 * (record.THUMB_W + 6) + 6)
            self.assertIn("コマ 6 枚", lines[0])
            # a window goes into its own folder, so the first look is kept
            _, f2 = record.frames(video, 3, 0.5, 1.0, tag="_0.5-1")
            self.assertEqual(len(f2["frames"]), 3)
            self.assertTrue(all("frames_0.5-1" in p for p in f2["frames"]))
            mine = Path(tmp) / "frames" / "notes.png"
            mine.write_bytes(b"x")
            record.frames(video, 6)  # a second run replaces only what it wrote
            self.assertEqual(len(list((Path(tmp) / "frames").glob("*.png"))), 8)  # 6 frames + sheet + notes.png

    @unittest.skipUnless(record.tools(), "ffmpeg がない")
    def test_frame_on_a_boundary_a_late_start_and_a_folder_dp_did_not_make(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"  # 10 fps, frame number drawn as its colour
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=c=black:s=64x64:r=10:d=3,geq=r='mod(N,2)*200+N':g=0:b=0", "-pix_fmt", "yuv420p",
                            "-output_ts_offset", "2", str(video)], check=True, timeout=60)
            t0, dur = record.probe(record.tools()[1], video)
            self.assertAlmostEqual(t0, 2.0, delta=0.05)
            _, f = record.frames(video, 2, 0.0, 2.9)
            with Image.open(f["frames"][0]) as a, Image.open(f["frames"][1]) as b:
                ra, rb = a.convert("RGB").getpixel((32, 32))[0], b.convert("RGB").getpixel((32, 32))[0]
            self.assertLess(ra, 16)  # the first frame at 0 s
            self.assertGreater(rb, 150)  # odd frame 29 (229) at 2.9 s, not even frame 28 (28)
            (Path(tmp) / "b.mp4").write_bytes(video.read_bytes())
            mine = Path(tmp) / "b-frames"
            mine.mkdir()
            (mine / "01_012.00s.png").write_bytes(b"x")
            with self.assertRaises(Fail):
                record.frames(Path(tmp) / "b.mp4", 2)
            self.assertTrue((mine / "01_012.00s.png").exists())

    @unittest.skipUnless(record.tools(), "ffmpeg がない")
    def test_a_frame_shows_the_screen_at_its_time_not_the_next_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            red, blue, video = Path(tmp) / "r.png", Path(tmp) / "b.png", Path(tmp) / "vfr.mp4"
            Image.new("RGB", (64, 64), (255, 0, 0)).save(red)
            Image.new("RGB", (64, 64), (0, 0, 255)).save(blue)
            lst = Path(tmp) / "l.txt"  # red at 0 s, blue from 3 s: like screenrecord, no frames in between
            lst.write_text(f"file '{red}'\nduration 3\nfile '{blue}'\nduration 1\nfile '{blue}'\n")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-fps_mode", "vfr",
                            "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
            _, fields = record.frames(video, 1, 2.0, 2.0)
            with Image.open(fields["frames"][0]) as im:
                r, g, b = im.convert("RGB").getpixel((32, 32))
            self.assertGreater(r, b)  # still red at 2 s


class RecordCliTest(unittest.TestCase):
    """The device side of dp record, against a fake adb."""

    def make(self, tmp, alive_after_start=True, file_on_device=True):
        import types
        from dp import cli, config
        from dp.state import State
        fake = types.SimpleNamespace(calls=[], alive=False, killed=None, pulled=None, remote="?", other=False)
        app = config.App(name="notes", package="com.example.notes", repo=Path(tmp), launch=".MainActivity")

        class Adb:
            def run(s, *a, input=None, **k):
                fake.calls.append(a)
                if a[0] == "pull":
                    fake.pulled = a[1]
                    Path(a[2]).write_bytes(b"mp4")
                return subprocess.CompletedProcess(a, 0, "", "")

            def sh(s, cmd, timeout=0, check=False):
                fake.calls.append(cmd)
                if cmd.startswith("log -t"):
                    return "1700000100.5\n"
                if cmd.startswith("nohup screenrecord"):
                    fake.alive = alive_after_start
                    fake.remote = re.search(r"(/data/local/tmp/\S+\.mp4) ", cmd).group(1)
                    return "4321\n1700000100.9\n"
                if cmd.startswith("kill"):
                    fake.killed, fake.alive = cmd.split()[1], False
                    return ""
                if "boot_id" in cmd and "cmdline" in cmd:
                    if fake.other:  # the pid now belongs to another screenrecord
                        return "b1\nscreenrecord /sdcard/theirs.mp4 "
                    return "b1\n" + (f"screenrecord --time-limit 30 {fake.remote} " if fake.alive else "")
                if "boot_id" in cmd:
                    return "b1\n"
                if cmd.startswith("[ -s"):
                    return "yes" if file_on_device else "no"
                if "DP_CLEAN" in cmd:
                    return "DP_CLEAN\n"
                if "cat " in cmd and ".log" in cmd:
                    return "ERROR: unable to configure video/avc codec\n"
                return ""

        dev = types.SimpleNamespace(serial="x", api=34, adb=Adb(), epoch=lambda: 1.0)
        ctx = cli.Ctx.__new__(cli.Ctx)
        ctx.args, ctx.app, ctx.state, ctx._dev, ctx.in_flow, ctx.flow_yes = types.SimpleNamespace(), app, State(app), dev, False, False
        return cli, ctx, fake

    def args(self, what=None, **kw):
        import types
        base = dict(what=what, file=None, max=30, for_=None, frames=4, from_=None, to=None, size=None, bitrate=None,
                    then=None, serial=None, app=None)
        return types.SimpleNamespace(**{**base, **kw})

    def no_sleep(self):
        from unittest import mock
        from dp import cli
        return mock.patch.object(cli.time, "sleep")

    def no_frames(self):
        from unittest import mock
        from dp import cli
        return mock.patch.object(cli.record, "frames", return_value=(["コマ 4 枚"], {"duration": 2.5, "frames": ["a"]}))

    def test_start_then_stop_pulls_the_mp4_and_cleans_the_device(self):
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep(), self.no_frames():
            cli, ctx, fake = self.make(tmp)
            res = cli.c_record(ctx, self.args("start"))
            self.assertEqual(res.code, 0, res.render())
            cur = ctx.dstate["record"]
            self.assertEqual((cur["pid"], cur["start_t"], cur["boot_id"]), (4321, 1700000100.9, "b1"))
            self.assertIn("--time-limit 30", [c for c in fake.calls if isinstance(c, str) and "screenrecord" in c][0])
            again = cli.c_record(ctx, self.args("start"))
            self.assertEqual(again.code, 1)
            self.assertIn("録画中", again.head)
            res = cli.c_record(ctx, self.args("stop"))
            self.assertEqual(res.code, 0, res.render())
            self.assertEqual(fake.killed, "-INT")  # SIGINT so the mp4 gets finished
            self.assertEqual(fake.pulled, cur["remote"])
            self.assertTrue(any(isinstance(c, str) and c.startswith(f"rm -f {cur['remote']} {cur['remote']}.log")
                                for c in fake.calls))
            self.assertFalse(any("消せませんでした" in l for l in res.lines))
            self.assertNotIn("record", ctx.dstate)
            self.assertTrue(Path(res.data["video"]).is_file())
            self.assertTrue(res.head.startswith("record stop（2.5 秒）"))
            meta = json.loads(Path(res.data["video"]).with_name("record.json").read_text())
            self.assertEqual(meta["start_t"], 1700000100.9)

    def test_a_screenrecord_that_dies_at_once_is_reported_with_its_error(self):
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep():
            cli, ctx, fake = self.make(tmp, alive_after_start=False)
            res = cli.c_record(ctx, self.args("start"))
            self.assertEqual(res.code, 1)
            self.assertIn("unable to configure", res.lines[0])
            self.assertIn("--size", res.lines[-1])
            self.assertNotIn("record", ctx.dstate)

    def test_stop_without_start_and_a_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep():
            cli, ctx, fake = self.make(tmp, file_on_device=False)
            self.assertIn("録画していません", cli.c_record(ctx, self.args("stop")).head)
            self.assertEqual(cli.c_record(ctx, self.args("start")).code, 0)
            res = cli.c_record(ctx, self.args("stop"))
            self.assertIn("ファイルが端末にありません", res.head)
            self.assertNotIn("record", ctx.dstate)

    def test_for_runs_the_command_while_recording(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep(), self.no_frames():
            cli, ctx, fake = self.make(tmp)
            ran = []

            def fake_mark(c, a):
                ran.append((a.text, "record" in c.dstate))
                return cli.ok("mark done")
            with mock.patch.object(cli, "c_mark", fake_mark):
                res = cli.c_record(ctx, self.args(for_=2.0, then=["mark", "hello"]))
            self.assertEqual(res.code, 0, res.render())
            self.assertEqual(ran, [("hello", True)])  # ran while the recording was on
            self.assertIn("操作: OK mark done", res.lines)
            self.assertEqual(fake.killed, "-INT")
            started = [c for c in fake.calls if isinstance(c, str) and "screenrecord" in c][0]
            self.assertIn(f"--time-limit {2 + cli.RECORD_SLACK}", started)
            for bad in (["record", "start"], ["-s", "x", "tap", "3"]):
                self.assertEqual(cli.c_record(ctx, self.args(for_=1.0, then=bad)).code, 1)

    def test_old_toybox_date_and_a_start_cut_off_before_the_pid(self):
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep(), self.no_frames():
            cli, ctx, fake = self.make(tmp)
            orig = type(ctx.dev.adb).sh

            def sh(s_, cmd, timeout=0, check=False):
                out = orig(s_, cmd, timeout, check)
                return out.replace("1700000100.9", "1700000100.N") if cmd.startswith("nohup") else out
            type(ctx.dev.adb).sh = sh
            self.assertEqual(cli.c_record(ctx, self.args("start")).code, 0)
            self.assertEqual(ctx.dstate["record"]["start_t"], 1700000100.0)  # %N unsupported: whole seconds
            ctx.dstate["record"]["pid"] = 0  # as if dp was interrupted before it read the pid

            def sh2(s_, cmd, timeout=0, check=False):
                return "4321\n" if cmd.startswith("pgrep -f 'screenrecor[d]") else orig(s_, cmd, timeout, check)
            type(ctx.dev.adb).sh = sh2
            ctx.state.save()
            res = cli.c_record(ctx, self.args("stop"))
            self.assertEqual(res.code, 0, res.render())
            self.assertEqual(fake.killed, "-INT")  # found and finished properly, not pulled half-written

    def test_ctrl_c_while_starting_stops_the_recorder(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.make(tmp)
            with mock.patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                cli.c_record(ctx, self.args(for_=2.0, then=["tap", "3"]))
            self.assertTrue(any(isinstance(c, str) and c.startswith("pkill -f 'screenrecor[d]") for c in fake.calls))
            self.assertNotIn("record", ctx.dstate)

    def test_a_blocked_action_keeps_its_rule_when_the_pull_fails_and_a_leftover_file_is_reported(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep(), self.no_frames():
            cli, ctx, fake = self.make(tmp)

            def blocked(c, a):
                raise Blocked("foreground", "前面が別のアプリです")
            with mock.patch.object(cli, "c_tap", blocked), \
                    mock.patch.object(type(ctx.dev.adb), "run", side_effect=Fail("adb が 180 秒で終わりませんでした")):
                res = cli.c_record(ctx, self.args(for_=1.0, then=["tap", "3"]))
            self.assertEqual((res.code, res.rule), (3, "foreground"))
            orig = type(ctx.dev.adb).sh

            def sh(s_, cmd, timeout=0, check=False):
                return "/data/local/tmp/x.mp4\n" if cmd.startswith("rm -f") else orig(s_, cmd, timeout, check)
            type(ctx.dev.adb).sh = sh
            ctx.dstate.pop("record", None)
            cli.c_record(ctx, self.args("start"))
            res = cli.c_record(ctx, self.args("stop"))
            self.assertIn("端末からファイルを消せませんでした: /data/local/tmp/x.mp4（dp record stop でもう一度消します）",
                          res.lines)
            self.assertTrue(ctx.dstate["record"]["pulled"])  # kept, so another stop can remove them
            type(ctx.dev.adb).sh = lambda s_, cmd, timeout=0, check=False: "" if cmd.startswith("rm -f") \
                else orig(s_, cmd, timeout, check)  # adb dropped: no answer is not "removed"
            self.assertEqual(cli.c_record(ctx, self.args("stop")).code, 1)
            self.assertIn("record", ctx.dstate)
            type(ctx.dev.adb).sh = orig
            again = cli.c_record(ctx, self.args("stop"))
            self.assertIn("残っていたファイルを消しました", again.head)
            self.assertNotIn("record", ctx.dstate)

    def test_a_failed_cleanup_keeps_the_entry_for_another_stop(self):
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep():
            cli, ctx, fake = self.make(tmp, alive_after_start=False)
            orig = type(ctx.dev.adb).sh

            def sh(s_, cmd, timeout=0, check=False):
                out = orig(s_, cmd, timeout, check)
                return out + "LEFT /data/local/tmp/x.mp4\n" if cmd.startswith("pkill") else out
            type(ctx.dev.adb).sh = sh
            self.assertEqual(cli.c_record(ctx, self.args("start")).code, 1)
            self.assertIn("record", ctx.dstate)

    def test_frames_reads_only_and_never_saves_the_state(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.make(tmp)
            with mock.patch.object(cli.record, "frames", return_value=([], {})):
                with self.assertRaises(Fail):  # no recording yet
                    cli.c_record(ctx, self.args("frames"))
            self.assertTrue(ctx.skip_final_save)

    def test_step_times_on_old_toybox_date(self):
        import types
        from dp import cli
        with tempfile.TemporaryDirectory() as tmp:
            _, ctx, _ = self.make(tmp)
            ctx._dev = types.SimpleNamespace(serial="x", adb=types.SimpleNamespace(sh=lambda *a, **k: "1700000100.N\n"))
            self.assertEqual(cli.Ctx.step(ctx, "tap 3")[1], 1700000100.0)

    def test_older_ffmpeg_gets_vsync(self):
        from unittest import mock
        record._SYNC.clear()
        with mock.patch.object(record.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, "-vsync  video sync method", "")):
            self.assertEqual(record.passthrough_opt("/old/ffmpeg"), ["-vsync", "passthrough"])
        record._SYNC.clear()

    def test_stop_leaves_another_screenrecord_alone(self):
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep(), self.no_frames():
            cli, ctx, fake = self.make(tmp)
            cli.c_record(ctx, self.args("start"))
            fake.other = True
            res = cli.c_record(ctx, self.args("stop"))
            self.assertIsNone(fake.killed)
            self.assertIn("自動で止まっていました", " ".join(res.lines))

    def test_a_failed_start_cleans_up_and_a_busy_lock_does_not_save(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep():
            cli, ctx, fake = self.make(tmp, alive_after_start=False)
            cli.c_record(ctx, self.args("start"))
            # the pattern does not match the shell running pkill (its line holds the literal "screenrecor[d]")
            self.assertTrue(any(isinstance(c, str) and c.startswith("pkill -f 'screenrecor[d] .*/data/local/tmp/dp")
                                for c in fake.calls))
            with open(ctx.state.dir / "record.lock", "w") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                with self.assertRaises(Fail):
                    cli.c_record(ctx, self.args("stop"))
            self.assertTrue(ctx.skip_final_save)

    def test_for_reports_a_failed_action_and_still_stops_on_ctrl_c(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp, self.no_sleep(), self.no_frames():
            cli, ctx, fake = self.make(tmp)
            with mock.patch.object(cli, "c_tap", lambda c, a: cli.ng("tap: 見つかりません")):
                res = cli.c_record(ctx, self.args(for_=2.0, then=["tap", "text:x"]))
            self.assertEqual(res.code, 1)
            self.assertIn("NG", res.head)
            self.assertIn("video", res.data)

            def interrupted(c, a):
                raise KeyboardInterrupt
            fake.killed = None
            with mock.patch.object(cli, "c_tap", interrupted), self.assertRaises(KeyboardInterrupt):
                cli.c_record(ctx, self.args(for_=2.0, then=["tap", "3"]))
            self.assertEqual(fake.killed, "-INT")
            self.assertNotIn("record", ctx.dstate)
            for bad in (["raw", "shell", "ls"], ["register", "x"], []):
                self.assertEqual(cli.c_record(ctx, self.args(for_=1.0, then=bad)).code, 1)
            self.assertEqual(cli.c_record(ctx, self.args(for_=500.0)).code, 1)
            with self.assertRaises(Fail):
                cli.c_record(ctx, self.args(for_=float("inf")))

    def test_argument_combinations(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, ctx, fake = self.make(tmp)
            self.assertIn("--for", cli.c_record(ctx, self.args(then=["tap", "3"])).head)
            self.assertEqual(cli.c_record(ctx, self.args()).code, 1)
            self.assertEqual(cli.c_record(ctx, self.args("start", for_=3.0)).code, 1)
            self.assertEqual(fake.calls, [])

    def test_main_splits_the_command_after_the_double_dash(self):
        from unittest import mock
        from dp import cli
        seen = {}

        def fake_record(ctx, a):
            seen.update(for_=a.for_, then=a.then, serial=a.serial)
            return cli.ok("x")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cli, "c_record", fake_record), \
                mock.patch.object(cli.config, "find_app", return_value=None), \
                mock.patch.object(cli, "State", return_value=mock.MagicMock()), \
                mock.patch("sys.stdout", new=io.StringIO()):
            del tmp
            cli.main(["-s", "emu", "record", "--for", "5", "--", "tap", "3", "--yes"])
        self.assertEqual(seen, {"for_": 5.0, "then": ["tap", "3", "--yes"], "serial": "emu"})


class PopupCoordsTest(unittest.TestCase):
    """A focused popup or dialog makes uiautomator dump that window alone; coordinates must still be the screen's."""
    NODE = ('<node index="0" text="{text}" resource-id="" class="{cls}" package="com.example.notes" content-desc="" '
            'checkable="false" checked="false" clickable="{click}" enabled="true" focusable="true" focused="false" '
            'scrollable="false" long-clickable="false" password="false" selected="false" bounds="{b}"{end}')

    def tree(self, rot):
        outer = self.NODE.format(text="", cls="android.widget.FrameLayout", click="false",
                                 b="[200,1500][1600,2100]", end=">")
        inner = self.NODE.format(text="太字", cls="android.widget.Button", click="true",
                                 b="[220,1520][420,1620]", end=" />")
        return (f"<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"{rot}\">"
                f"{outer}{inner}</node></hierarchy>").encode()

    def dev(self, rot=0, wm="Physical size: 1800x2880\n"):
        import types
        from dp.device import Device
        xml = self.tree(rot)

        def sh(cmd, timeout=0, check=False):
            if cmd == "wm size":
                if wm is None:
                    raise Fail("画面の大きさが取れません")
                return wm
            return ""
        d = Device.__new__(Device)
        d.serial = "x"
        d.adb = types.SimpleNamespace(exec_out=lambda cmd, timeout=0: xml, sh=sh)
        d.foreground = lambda: ("com.example.notes", "PopupWindow:1234")
        return d

    def test_a_popup_alone_in_the_tree_still_gives_the_whole_screen(self):
        sc = ui.capture(self.dev())
        self.assertEqual((sc.width, sc.height), (1800, 2880))  # not the popup's right/bottom edge 1600x2100
        self.assertAlmostEqual(sc.scale, 1024 / 2880)  # the same scale as a screenshot
        self.assertIn("1800x2880", sc.header())

    def test_a_point_below_the_popup_lands_where_the_screenshot_shows_it(self):
        import types
        from dp import cli
        sc = ui.capture(self.dev())
        ctx = types.SimpleNamespace(in_flow=False, dstate={})
        _, x, y, _, _ = cli._resolve(ctx, sc, "@320,950")  # shot space of a 640x1024 screenshot
        self.assertEqual((x, y), (900, 2671))  # below the popup's bottom (2100): still reachable
        _, x, y, _, _ = cli._resolve(ctx, sc, "@50%,50%")
        self.assertEqual((x, y), (900, 1440))
        button = [e for e in sc.elems if e.label == "太字"][0]
        self.assertEqual(button.center, (320, 1570))  # elements keep their screen pixels

    def test_a_split_screen_pane_keeps_its_own_area_for_gestures_and_listing(self):
        import types
        from dp import cli
        from dp.device import Device
        pane = self.NODE.format(text="", cls="android.widget.FrameLayout", click="false",
                                b="[0,0][1200,1600]", end=">")
        canvas = self.NODE.format(text="", cls="android.view.View", click="false", b="[100,100][500,600]", end=" />")
        xml = (f"<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\">"
               f"{pane}{canvas}</node></hierarchy>").encode()
        d = Device.__new__(Device)
        d.serial = "x"
        d.adb = types.SimpleNamespace(exec_out=lambda cmd, timeout=0: xml,
                                      sh=lambda cmd, timeout=0, check=False: "Physical size: 2400x1600\n")
        d.foreground = lambda: ("com.example.notes", "com.example.notes/.MainActivity")
        sc = ui.capture(d)
        self.assertEqual((sc.width, sc.height, sc.app_area), (2400, 1600, (1200, 1600)))
        self.assertEqual([e.kind for e in sc.elems], ["canvas"])  # 400x500 is large enough within the pane
        ctx = types.SimpleNamespace(in_flow=False, dstate={})
        self.assertEqual(cli._region(ctx, sc, None)[1], (0, 0, 1200, 1600))  # swipe / scroll stay in the pane
        _, x, y, _, _ = cli._resolve(ctx, sc, "@512,320")  # shot space is still the whole display
        self.assertEqual((x, y), (1200, 750))

    def test_rotation_an_override_and_a_missing_wm_size(self):
        sc = ui.capture(self.dev(rot=1))
        self.assertEqual((sc.width, sc.height), (2880, 1800))
        sc = ui.capture(self.dev(wm="Physical size: 1800x2880\nOverride size: 1200x1920\n"))
        self.assertEqual((sc.width, sc.height), (1200, 1920))
        sc = ui.capture(self.dev(wm=None))  # falls back to what the tree covers
        self.assertEqual((sc.width, sc.height), (1600, 2100))


class HookTest(unittest.TestCase):
    def run_hook(self, command):
        p = subprocess.run([sys.executable, str(ROOT / "claude" / "hooks" / "guard.py")],
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
                           capture_output=True, text=True)
        if not p.stdout.strip():
            return None
        return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_decisions(self):
        self.assertEqual(self.run_hook("adb shell pm clear x"), "deny")
        self.assertEqual(self.run_hook("timeout 9 ~/Android/Sdk/platform-tools/adb devices"), "deny")
        self.assertEqual(self.run_hook("cd app && ./gradlew :app:installDebug"), "deny")
        self.assertEqual(self.run_hook("bash -c 'adb install x.apk'"), "deny")
        self.assertEqual(self.run_hook("echo $(adb devices)"), "deny")
        self.assertIsNone(self.run_hook("grep -n adb notes.txt"))
        self.assertIsNone(self.run_hook("./gradlew :app:assembleDebug"))
        self.assertIsNone(self.run_hook("dp tap 4"))
        self.assertEqual(self.run_hook("dp tap 9 --yes"), "ask")
        self.assertEqual(self.run_hook("dp -s emu raw shell ls"), "ask")
        self.assertEqual(self.run_hook("dp raw shell ls"), "ask")
        self.assertIsNone(self.run_hook("dp perf start --runs 3"))
        self.assertIsNone(self.run_hook("dp -a calc perf mem"))
        self.assertIsNone(self.run_hook("dp env dark on"))
        self.assertEqual(self.run_hook("dp register R5C --policy test"), "ask")
        self.assertIsNone(self.run_hook("dp record --for 5 -- tap 3"))
        self.assertEqual(self.run_hook("dp record --for 5 -- tap 9 --yes"), "ask")


if __name__ == "__main__":
    unittest.main()


# --- dp audit -----------------------------------------------------------------------------------

from dp import audit  # noqa: E402


def audit_screen():
    return screen_from("audit.xml", activity="EditorActivity")


def audit_image():
    """White screen; the title drawn in dark strokes, the first list row's text in pale grey."""
    img = Image.new("RGB", (1080, 2400), (255, 255, 255))
    d = ImageDraw.Draw(img)
    for x in range(190, 580, 40):
        d.rectangle([x, 90, x + 18, 150], fill=(20, 20, 20))
    for x in range(50, 390, 40):
        d.rectangle([x, 970, x + 16, 1030], fill=(200, 200, 200))
    return img


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.sc = audit_screen()
        self.found = audit.run(self.sc, audit_image(), 420, package="com.example.notes")
        self.by_rule = {}
        for f in self.found:
            self.by_rule.setdefault(f.rule, []).append(f)

    def test_unlabeled_icon_button(self):
        f = self.by_rule["no-label"]
        self.assertEqual([x.node.rid_short for x in f], ["more"])
        self.assertEqual(f[0].severity, "high")

    def test_small_targets_use_dp_and_skip_rows_cut_by_the_list(self):
        small = {f.label or f.node.rid_short: f for f in self.by_rule["small-target"]}
        self.assertEqual(set(small), {"more", "通知"})
        self.assertEqual(small["通知"].severity, "high")      # 60px at 420dpi = 23dp
        self.assertEqual(small["more"].severity, "mid")       # 90px = 34dp
        self.assertEqual(small["more"].detail["w_dp"], 34)
        # The labelled back button is 126px = 48dp: fine.
        self.assertNotIn("戻る", small)

    def test_input_overlap_and_duplicates(self):
        self.assertEqual([f.node.rid_short for f in self.by_rule["input-no-label"]], ["title_input"])
        ov = self.by_rule["overlap"]
        self.assertEqual(len(ov), 1)
        self.assertIn("保存", ov[0].message)
        self.assertIn("キャンセル", ov[0].message)
        dup = self.by_rule["dup-label"]
        self.assertEqual(dup[0].label, "削除")
        self.assertEqual(dup[0].detail["count"], 2)

    def test_contrast_flags_only_pale_text(self):
        c = self.by_rule["contrast"]
        self.assertEqual([f.label for f in c], ["化学"])
        self.assertEqual(c[0].severity, "high")
        self.assertLess(c[0].detail["ratio"], 2.0)

    def test_contrast_ratio_matches_wcag(self):
        self.assertAlmostEqual(audit.contrast_ratio(audit.luminance((0, 0, 0)), audit.luminance((255, 255, 255))), 21.0, 1)
        self.assertAlmostEqual(audit.contrast_ratio(audit.luminance((118, 118, 118)), audit.luminance((255, 255, 255))), 4.54, 1)

    def test_order_numbers_and_element_numbers(self):
        self.assertEqual([f.i for f in self.found], list(range(1, len(self.found) + 1)))
        sev = [audit.SEVERITY_ORDER[f.severity] for f in self.found]
        self.assertEqual(sev, sorted(sev))
        more = self.by_rule["no-label"][0]
        e = ui.elem_for(self.sc, more.node)
        self.assertEqual(more.elem, e.i)
        lines = audit.render(self.found, self.sc.scale)
        self.assertTrue(lines[0].startswith("#1 高 no-label [") )

    def test_no_contrast_without_image(self):
        found = audit.run(self.sc, None, 420, contrast=False)
        self.assertNotIn("contrast", {f.rule for f in found})

    def test_mark_draws_boxes(self):
        img = audit_image()
        small, s = shot.to_shot(img)
        before = small.copy()
        audit.mark(small, self.found, s)
        from PIL import ImageChops
        self.assertIsNotNone(ImageChops.difference(before, small).getbbox())

    def test_locate_finds_ids_strings_and_literals(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "app/src/main/res/values").mkdir(parents=True)
            (root / "app/src/main/res/layout").mkdir(parents=True)
            (root / "app/src/main/java/x").mkdir(parents=True)
            (root / "app/build/intermediates").mkdir(parents=True)
            (root / "app/src/main/res/values/strings.xml").write_text(
                '<resources>\n  <string name="action_save">保存</string>\n</resources>\n')
            (root / "app/src/main/res/layout/editor.xml").write_text(
                '<LinearLayout>\n  <EditText android:id="@+id/title_input" />\n</LinearLayout>\n')
            (root / "app/src/main/java/x/Editor.kt").write_text(
                'fun Bar() {\n  Button(onClick = {}) { Text(stringResource(R.string.action_save)) }\n'
                '  Text("キャンセル")\n}\n')
            (root / "app/build/intermediates/editor.xml").write_text('<EditText android:id="@+id/title_input" />\n')
            ids = audit.locate(root, rid="title_input")
            self.assertEqual(ids, ["app/src/main/res/layout/editor.xml:2:<EditText android:id=\"@+id/title_input\" />"])
            save = audit.locate(root, label="保存")
            self.assertTrue(any(h.startswith("app/src/main/java/x/Editor.kt:2:") for h in save), save)
            cancel = audit.locate(root, label="キャンセル")
            self.assertTrue(cancel and cancel[0].startswith("app/src/main/java/x/Editor.kt:3:"), cancel)
            self.assertEqual(audit.locate(root / "nope", rid="x"), [])

    def test_report_merges_runs(self):
        from dp import cli
        from dp.state import State

        class App:
            def __init__(self, d):
                self.state_dir = Path(d)

        with tempfile.TemporaryDirectory() as d:
            state = State(App(d))
            for note in ("エディタ", "エディタ ダーク"):
                run = state.run_dir("audit")
                audit.save_json(run / "audit.json", self.sc, self.found, 420, "x.png", note=note)
                import time as _t
                _t.sleep(1.1)  # run dirs are named by the second

            class Ctx:
                pass
            ctx = Ctx()
            ctx.state = state

            class A:
                since = "all"
            res = cli._audit_report(ctx, A())
            self.assertTrue(res.ok, res.render())
            self.assertIn(f"2 回分 → {len(self.found)} 件", res.head)
            md = next(Path(d).glob("runs/*-audit-report/findings.md")).read_text()
            self.assertIn("エディタ、エディタ ダーク", md)
            self.assertIn("| 高 | no-label | EditorActivity | more |", md)


class AuditCliTest(unittest.TestCase):
    """dp audit end to end, against a fake adb and a small app repository."""

    def test_audit_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            repo, cfg = d / "notes", d / "config"
            (repo / "app/src/main/res/values").mkdir(parents=True)
            (repo / "app/src/main/res/layout").mkdir(parents=True)
            (repo / "app/src/main/res/values/strings.xml").write_text(
                '<resources>\n  <string name="enable_notifications">通知</string>\n</resources>\n')
            (repo / "app/src/main/res/layout/editor.xml").write_text(
                '<LinearLayout>\n  <ImageButton android:id="@+id/more" />\n'
                '  <CheckBox android:text="@string/enable_notifications" />\n</LinearLayout>\n')
            cfg.mkdir()
            (cfg / "apps.toml").write_text(f'[apps.notes]\npackage = "com.example.notes"\nrepo = "{repo}"\n')
            png = d / "screen.png"
            audit_image().save(png)
            env = {**__import__("os").environ, "DP_ADB": str(ROOT / "tests" / "fake_adb.py"), "DP_CONFIG": str(cfg),
                   "DP_CACHE": str(d / "cache"), "FAKE_ADB_PNG": str(png), "FAKE_ADB_XML": "audit.xml"}
            run = lambda *a: subprocess.run([sys.executable, "-m", "dp", *a], cwd=repo, env={**env, "PYTHONPATH": str(ROOT)},
                                            capture_output=True, text=True, timeout=60)
            p = run("audit", "--note", "エディタ")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            first = p.stdout.splitlines()[0]
            self.assertTrue(first.startswith("OK audit EditorActivity  1080x2400"), first)
            self.assertIn("高 3・中 3・低 1", first)
            self.assertIn("app/src/main/res/layout/editor.xml:2:", p.stdout)   # the unlabeled button, by its id
            self.assertIn("app/src/main/res/layout/editor.xml:3:", p.stdout)   # the small check box, by its text
            shots = list(repo.glob(".dp/runs/*/audit.png"))
            self.assertEqual(len(shots), 1)
            data = json.loads(shots[0].with_name("audit.json").read_text())
            self.assertEqual(data["density"], 420)
            self.assertEqual(data["note"], "エディタ")

            p = run("audit", "--min", "high", "--no-code", "--json")
            self.assertEqual(json.loads(p.stdout)["head"].split("  ")[-1], "高 3・中 0・低 0")

            p = run("audit", "report")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("audit report 2 回分 → 7 件", p.stdout)


class AuditFalsePositiveTest(unittest.TestCase):
    """Common layouts that must not be reported."""

    XML = ('<?xml version="1.0"?><hierarchy rotation="0">'
           '<node class="android.widget.FrameLayout" package="p" text="" content-desc="" resource-id="" bounds="[0,0][1080,2400]">'
           '<node class="android.view.View" package="p" scrollable="true" text="" content-desc="" resource-id="" bounds="[0,0][1080,2400]">'
           '<node class="android.view.View" package="p" clickable="true" text="" content-desc="" resource-id="" bounds="[0,2000][1080,2300]">'
           '<node class="android.widget.TextView" package="p" text="買い物" content-desc="" resource-id="" bounds="[40,2050][600,2250]"/></node>'
           '</node>'
           '<node class="android.widget.Button" package="p" clickable="true" text="" content-desc="追加" resource-id="" bounds="[860,2100][1040,2280]"/>'
           '<node class="android.widget.EditText" package="p" clickable="true" text="" content-desc="" resource-id="" bounds="[40,100][1040,280]">'
           '<node class="android.widget.TextView" package="p" text="タイトル" content-desc="" resource-id="" bounds="[60,120][400,180]"/></node>'
           '</node></hierarchy>')

    def test_fab_over_list_and_compose_text_field_label(self):
        roots, rot = ui.parse(self.XML)
        elems = ui.compact(roots, 1080, 2400)
        sc = ui.Screen(roots, elems, 1080, 2400, rot, "p", "A", ui.fingerprint(elems), 0.0)
        found = audit.run(sc, None, 420, contrast=False)
        self.assertEqual([(f.rule, f.label) for f in found], [])
