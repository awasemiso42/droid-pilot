---
name: droid-qa
description: Review an Android app on a device like a careful tester and UX reviewer, using dp - list the app's screens from its code, walk each one, check it with `dp audit`, screenshots and logs, try it in dark theme, large text and landscape, measure startup and scrolling, then write a prioritized improvement report in Japanese tied to file:line, and (only when asked) fix the top items and check them again. Use when asked to QA, review, polish, or find improvements in an Android app.
---

# droid-qa: find what to improve in an Android app

This skill sits on top of droid-pilot. Every device action goes through `dp` (read the droid-pilot skill first; its rules, BLOCKED and `--yes` included, all hold here). This skill adds what to look at, in what order, and how to report it.

The goal is a short list of improvements the user would agree with, each backed by evidence: a screenshot, a log line or a number, and the code that causes it. UI/UX and missing features come first; crashes and data loss always go to the top.

Unless the user asked for fixes, this is a review: change nothing in the app's code.

## 0. Plan from the code (before touching the device)

Work in the app's repository. Make `.dp/qa/<YYYY-MM-DD>/` (it is inside `.dp/`, so Git ignores it) and write `plan.md` there.

1. List the screens. Useful searches (apps differ: some use one Activity and switch their own "places" or controllers, so also look for how the app changes screens):
   ```bash
   rg -n "<activity" -g AndroidManifest.xml .
   rg -n "composable\(|navigation\(|NavHost\(" --type kotlin .
   rg -n "^fun \w+(Screen|Place|Page|Sheet|Dialog)\(" --type kotlin .
   rg -n "class \w+ ?: ?(Fragment|DialogFragment|BottomSheetDialogFragment)" -g '*.kt' -g '*.java' .
   rg -n "ModalBottomSheet\(|AlertDialog\(|Dialog\(" -g '*.kt' -g '*.java' .
   ```
2. List the main tasks a user does (from the README, the store text, string resources, the user's words): for a note app, "make a note, write, find it again, share/export".
3. Look at what changed lately (`git log --oneline -20`) and weight those screens higher.
4. In `plan.md`, make a checklist: each screen × (normal, dark, font 1.3, landscape), and the main tasks as end-to-end walks. Tick items as you go. If there are too many screens, do the main tasks and the recently changed screens fully, the rest in normal look only, and say so in the report.

## 1. Start

```
dp doctor
dp up                       # build → install → launch; NG here is already finding #1
dp perf start --runs 3      # cold start, before anything warms up
```

Note the device kind (`emu` / `test` / `safe`). On `safe` devices only look: no `dp env`, no typing that changes data, no `dp reset`.

## 2. Walk every screen

For each screen in the plan:

1. Get there with `dp tap` / `dp scroll` / `dp launch <Activity|deeplink>`.
2. `dp audit --note "<画面の名前>"`. It lists, for the current screen:
   - `no-label` controls a screen reader cannot name, `small-target` under 48dp, `input-no-label`, `overlap` (two targets on top of each other), `dup-label`, and `contrast` (estimated from the screenshot);
   - the code that probably makes each element (`path:line`), found from its resource-id / testTag or its text's string resource;
   - a screenshot with each finding boxed and numbered (`#1`…).

   Audit findings are hints, not verdicts: look at the screenshot before reporting one. A contrast value comes from pixels and can be wrong on pictures or gradients; a `small-target` may be fine when a larger parent handles the tap.
3. Read the screenshot (the `shot:` path) and review it by eye with the checklist in section 5. Audit cannot see layout, wording or flow problems; this step finds most UX items.
4. `dp log` after anything that did work (saving, loading, switching screens). Every E line and every crash is a finding.
5. Probe the screen, as far as it applies:
   - empty state (first run, empty list, no search results): is there guidance and an obvious next action?
   - long and mixed text: `dp type` a very long title, Japanese, emoji, and Estonian with long compound words (`sisseastumiseksam`, `õäöü`). Does it wrap, clip or push buttons off screen?
   - press twice quickly on actions that create things (duplicates?);
   - `dp key back` from every screen and from inside dialogs: does it go where a user expects, and does it lose unsaved input?
   - change something, then `dp env rotate land` and back: is the input and scroll position kept?
   - the keyboard: does it cover the field being edited or the save button? Is the IME action (next/done/search) right?
   - after each action, is there feedback (a change, a message) within a moment? `dp record --for 3 -- tap N` shows the motion when it matters.

Only delete or reset data the walk itself created. Never use `--yes` during a review unless the user said so for that action. `dp reset` (clears the app's data) only on an emulator, or on a test device after the user agreed.

## 3. Different looks

On `emu` / `test` devices, repeat the audit on the main screens (at least: the first screen, the main editor or detail screen, settings) under each look:

```
dp env dark on      → dp audit --note "<画面> ダーク"     # hard-coded colours, dark-on-dark text, white flashes
dp env font 1.3     → dp audit --note "<画面> 文字1.3"    # clipped or overlapping text, buttons pushed out
dp env font 2.0     → look at the screenshot only        # the worst case users can set
dp env rotate land  → dp audit --note "<画面> 横"         # layout on wide screens, lost state
dp env reset                                            # always, before moving on and at the end
```

## 4. Speed and memory

```
dp perf reset; dp scroll down; dp scroll down; dp scroll up; dp perf frames   # on each long list
dp perf idle --secs 10                                  # on screens that should be still: >0 frames = something keeps drawing
dp perf mem   (open and close a screen 5 times)   dp perf mem   # Activities / ViewRootImpl should come back
```

When `frames` shows many slow frames, or the cold start is long, find the reason with `dp trace start … dp trace stop` / `dp trace launch` before reporting it, so the item names the cause. Compare like with like (same build type and device); a debug build is slower than a release build, so say which one was measured.

## 5. What to look for by eye

- **Purpose and first action:** can a new user tell what the screen is for and what to press first? Is the main action the most visible thing?
- **Consistency:** the same thing looks and is named the same everywhere (icons, spacing, corner radii, text sizes, button styles, words such as 保存/完了).
- **Layout:** alignment, uneven gaps, crowded or very empty areas, content under the status or navigation bar, text cut off.
- **States:** empty, loading, error, offline, and very full (hundreds of items) each have a designed look.
- **Feedback and safety:** every action shows a result; destructive actions ask or can be undone; long work shows progress.
- **Finding features:** actions only reachable by long-press or a hidden gesture; settings that should be on the screen they affect.
- **Words:** unclear labels, mixed languages, untranslated strings, inconsistent tone, raw error text or exception names shown to users.
- **Input:** right keyboard type, sensible defaults, input kept when going back or rotating.
- **Missing features:** what a user doing the main task would reach for and not find (search, sort, undo, export, shortcuts). Say why you think it is missing, from what you saw.

## 6. Tie each item to the code

For every item you keep: open the `path:line` from `dp audit` (or find it with `rg` from a resource-id, a string or a screen name), read enough to name the cause, and write a concrete change. Examples:

- unlabeled icon button → `Icon(..., contentDescription = stringResource(R.string.more))`
- small target → `Modifier.minimumInteractiveComponentSize()` or a 48dp `IconButton`, not a bigger icon
- input without label → `label = { Text(...) }` / `placeholder` / `android:hint`
- dark-theme colour → use `MaterialTheme.colorScheme.*` instead of a fixed `Color(0xFF…)`

Give each item an effort: S (under an hour), M (a few hours), L (a day or more, or a design decision).

## 7. Report

1. `dp audit report --since 6h` merges every audit of the walk into one table (`findings.md`): the same problem on the same element counts once, with every screen and look it appeared in.
2. Write `.dp/qa/<YYYY-MM-DD>/report.md` **in Japanese**, in this shape:

```markdown
# <アプリ名> 改善レポート（YYYY-MM-DD、<端末とAPI>、<debug/release>）

## まとめ
- いちばん効く改善 3 つを 1 行ずつ

## 改善点（優先度順）
### P1-1 <短いタイトル>
- 種類: UX / 機能 / バグ / アクセシビリティ / 性能
- どこで: <画面>（手順: dp journal の step 番号）
- 見えたこと: <ユーザーにとって何が困るか>
- 証拠: <スクショのパス、ログ行、数値>
- 原因: `path/to/File.kt:123` <何がそうしているか>
- 直し方: <具体的な変更>
- 手間: S / M / L

## 良かったところ
## 見ていないところ（理由つき）
## 回帰フローにするとよい手順
```

Priority:
- **P0** crash, ANR, data loss, a main task that cannot be finished.
- **P1** most users hit it on a main task, or some users cannot use the screen at all (high audit findings on main screens usually land here).
- **P2** noticeable friction or polish on screens people use often.
- **P3** small polish, rare screens, ideas.

Within a level, order by how many users hit it times how much it hurts, divided by effort. Merge duplicates (the same missing label on ten icons is one item with ten places). Keep the list to what the user would act on: roughly 5–15 items, not every audit line.

3. Tell the user in a few lines: the top three items, the counts per priority, and the report path. Do not paste the whole report.

## 8. Fix loop (only when the user asked to improve the app)

1. Take the items the user picked (or the top P0/P1 items when they said "fix the important ones"), one item per commit.
2. Change the code, `dp up`, go back to the same screen, and run `dp audit --note "<画面> 修正後"`: the finding should be gone and nothing new should appear. Look at the screenshot again for visual items.
3. Save the path to that screen as a regression flow with checks, e.g. `dp flow save editor-save 41-47`, then add `expect text:保存しました` / `expect nocrash` lines. Run `dp flow run --all` before finishing.
4. `dp env reset`. In the report, mark fixed items with the commit.

## Limits to remember

- `dp audit` reads the uiautomator tree: Compose nodes without semantics, canvases and WebViews show little. Say when a screen could not be checked that way.
- Text size is not in the tree, so contrast is held to the 4.5:1 normal-text level; large text (18sp and up) needs only 3:1.
- An emulator set up by dp has animations off; judge motion on a real test device.
