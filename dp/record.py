"""Screen recordings: the on-device screenrecord command line, and the PC-side frames and contact sheet.

Everything here is pure or touches only the PC (no adb), so it can be tested without a device.
The device side (start / stop / pull) lives in cli.py.
"""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

from . import shot
from .out import Fail
from .state import rel

REMOTE_DIR = "/data/local/tmp"
MAX_SECS = 180  # screenrecord's own limit
MIN_API = 24  # toybox with nohup, tr and date +%N
DEFAULT_FRAMES = 8
MAX_FRAMES = 24
THUMB_W = 360  # width of one picture in the contact sheet
SHEET_COLS = 4
FFMPEG_TIMEOUT = 60
LOOKBACK = 1.0  # seconds decoded before each frame time
OURS = re.compile(r"\d{2}_\d{3,}\.\d{2}s\.png|sheet\.png")
MARKER = ".dp-frames"  # in every frames folder dp made; dp replaces files only in such folders


def remote_path(package: str, t: float, n: int = 0) -> str:
    """A file name of its own per recording (app, time, step), so two runs never share one.
    It is also how dp tells its own screenrecord from any other: the path is on its command line."""
    if not re.fullmatch(r"[A-Za-z0-9_.]+", package):
        raise Fail(f"パッケージ名がおかしいです: {package}")
    return f"{REMOTE_DIR}/dp-rec-{package}-{int(t)}-{int(n)}.mp4"


def command(remote: str, secs: int, size: str = None, bitrate_mbps: float = None) -> str:
    """The device shell line that starts screenrecord in the background and prints its pid.

    nohup keeps it alive after the adb shell ends; its own output goes to <remote>.log so a failed
    start can be explained. `echo $!` is the pid of screenrecord itself (nohup execs it).
    """
    opts = [f"--time-limit {clamp_secs(secs)}"]
    if size:
        if not re.fullmatch(r"\d{2,5}x\d{2,5}", size):
            raise Fail(f"--size は 幅x高さ で（例 1280x800）: {size}")
        opts.append(f"--size {size}")
    if bitrate_mbps is not None:
        if not 0.1 <= bitrate_mbps <= 200:
            raise Fail(f"--bitrate は 0.1〜200（Mbps）で: {bitrate_mbps}")
        opts.append(f"--bit-rate {int(bitrate_mbps * 1_000_000)}")
    return f"nohup screenrecord {' '.join(opts)} {remote} </dev/null >{remote}.log 2>&1 & echo $!"


def find_pattern(remote: str) -> str:
    """A pkill/pgrep -f pattern for our screenrecord that does not match the shell running pkill itself
    (its command line holds the literal `screenrecor[d]`, which the pattern does not match)."""
    return f"'screenrecor[d] .*{re.escape(remote)}'"


def clamp_secs(secs) -> int:
    return int(min(MAX_SECS, max(1, round(secs))))


# --- frames on the PC ---------------------------------------------------------------------------

def tools():
    """(ffmpeg, ffprobe) paths, or None when either is missing."""
    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    return (ff, fp) if ff and fp else None


def duration(ffprobe: str, video: Path) -> float:
    return probe(ffprobe, video)[1]


def probe(ffprobe: str, video: Path) -> tuple:
    """(start_time, duration) of the video in seconds."""
    try:
        p = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=start_time,duration", "-of",
                            "default=nw=1", str(video)],
                           capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Fail(f"ffprobe が {FFMPEG_TIMEOUT} 秒で終わりませんでした")
    vals = dict(l.split("=", 1) for l in p.stdout.splitlines() if "=" in l)
    try:
        start = float(vals.get("start_time", 0) or 0) if vals.get("start_time") not in ("N/A", None) else 0.0
        return start, float(vals["duration"])
    except (KeyError, ValueError):
        raise Fail("動画の長さが読めません（mp4 が壊れているかもしれません）",
                   [l for l in p.stderr.strip().splitlines()[:2]])


def frame_times(dur: float, count: int, start: float = None, end: float = None) -> list:
    """Evenly spaced times in [start, end] (seconds into the video), both ends included."""
    count = max(1, min(MAX_FRAMES, int(count)))
    last = max(0.0, dur)
    a = 0.0 if start is None else min(max(0.0, start), last)
    b = last if end is None else min(max(a, end), last)
    if count == 1:
        return [round((a + b) / 2, 3)]
    step = (b - a) / (count - 1)
    return [round(a + i * step, 3) for i in range(count)]


def step_offsets(steps, start_t):
    """[(seconds into the video, "step n: cmd")] for the journal steps taken while recording."""
    out = []
    for s in steps:
        if s.get("dev_t") is None or start_t is None:
            continue
        out.append((round(s["dev_t"] - start_t, 2), f"step {s['n']}: {s['cmd']}"))
    return out


def label_for(t: float, offsets) -> str:
    """'1.25s' plus the last step taken before that time, so a frame says what it follows.
    ASCII only: the sheet is drawn with PIL's default font, which has no Japanese."""
    before = [name for at, name in offsets if at <= t]
    return f"{t:.2f}s" + (f"  after {before[-1].split(':')[0]}" if before else "")


def _ffmpeg(args, out: Path) -> str:
    """Runs ffmpeg; on a timeout or error the half-done output is removed. Returns stderr (for the report)."""
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        out.unlink(missing_ok=True)
        return f"ffmpeg が {FFMPEG_TIMEOUT} 秒で終わりませんでした"
    if p.returncode != 0:
        out.unlink(missing_ok=True)
    return p.stderr.strip()


_SYNC = {}
errors = []  # the last ffmpeg messages of extract(), shown when no frame came out


def passthrough_opt(ffmpeg: str) -> list:
    """-fps_mode passthrough (ffmpeg 5.1+) or the older -vsync passthrough: every selected frame kept as is."""
    if ffmpeg not in _SYNC:
        try:
            h = subprocess.run([ffmpeg, "-hide_banner", "-h", "long"], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.TimeoutExpired):
            h = ""
        _SYNC[ffmpeg] = ["-fps_mode", "passthrough"] if "-fps_mode" in h else ["-vsync", "passthrough"]
    return _SYNC[ffmpeg]


def extract(ffmpeg: str, video: Path, times, out_dir: Path, t0: float = 0.0) -> list:
    """The frame on screen at each time (the last one shown at or before it), shrunk to the size dp's
    screenshots use. Returns [(time, path)], failed ones left out.

    A plain `-ss t` gives the first frame at or after t. screenrecord writes a frame only when the screen
    changes, so that can be a later state. Instead decode a short window before t, keep only frames whose
    own timestamp is <= t, and write the last one; when the screen did not change in that window, decode
    from the start. `t0` is the video's start_time: -ss counts from it, select's t does not.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    errors.clear()
    for i, t in enumerate(times, 1):
        path = out_dir / f"{i:02d}_{t:06.2f}s.png"
        for start in [max(0.0, t - LOOKBACK)] + ([0.0] if t > LOOKBACK else []):
            if path.exists():
                break
            # -copyts keeps the video's own times, so select picks by real timestamps; -t only bounds the reading
            err = _ffmpeg([ffmpeg, "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{t - start + 0.2:.3f}", "-copyts",
                           "-i", str(video), "-vf", f"select='lte(t\\,{t0 + t + 1e-6:.6f})'", *passthrough_opt(ffmpeg),
                           "-update", "1", str(path)], path)
            if err:
                errors.append(err.splitlines()[-1])
        if not path.exists():
            continue
        try:
            with Image.open(path) as im:
                img = im.convert("RGB")
        except OSError:
            path.unlink(missing_ok=True)
            continue
        small, _ = shot.to_shot(img)
        if small.size != img.size:
            small.save(path)
        paths.append((t, path))
    return paths


def sheet(paths, labels, out: Path, cols=SHEET_COLS, thumb_w=THUMB_W) -> Path:
    """All frames on one image, in order, each with its time label, for a single look."""
    imgs = []
    for p in paths:
        with Image.open(p) as im:
            imgs.append(im.convert("RGB"))
    if not imgs:
        raise Fail("コマがありません")
    k = thumb_w / imgs[0].width
    th = round(imgs[0].height * k)
    cols = max(1, min(cols, len(imgs)))
    rows = (len(imgs) + cols - 1) // cols
    bar, gap = 20, 6
    canvas = Image.new("RGB", (cols * (thumb_w + gap) + gap, rows * (th + bar + gap) + gap), (40, 40, 40))
    d = ImageDraw.Draw(canvas)
    f = shot._font(13)
    for i, (img, label) in enumerate(zip(imgs, labels)):
        x = gap + (i % cols) * (thumb_w + gap)
        y = gap + (i // cols) * (th + bar + gap)
        d.text((x + 2, y + 3), f"{i + 1}. {label}", fill=(255, 255, 255), font=f)
        canvas.paste(img.resize((thumb_w, th), Image.LANCZOS), (x, y + bar))
    canvas.save(out)
    return out


def frames(video: Path, count=DEFAULT_FRAMES, start=None, end=None, offsets=(), tag="") -> tuple:
    """(lines, fields) for the frames of a recording; a note instead when ffmpeg is not installed."""
    found = tools()
    if not found:
        return (["ffmpeg（と ffprobe）がないのでコマの画像は作れません。mp4 だけ取り出しました",
                 "入れると dp record frames で切り出せます"], {"frames": []})
    ffmpeg, ffprobe = found
    t0, dur = probe(ffprobe, video)
    times = frame_times(dur, count, start, end)
    # dp's own recordings are video.mp4 with record.json in a run folder; any other mp4 gets folders named after it
    ours = video.name == "video.mp4" and video.with_name("record.json").exists()
    out_dir = video.parent / f"{'frames' if ours else video.stem + '-frames'}{tag}"
    if out_dir.exists() and not (out_dir / MARKER).exists() and any(out_dir.iterdir()):
        raise Fail(f"{rel(out_dir)} は dp が作ったフォルダではありません（中を消さないように止めました）",
                   ["mp4 を別の場所に置いてから dp record frames してください"])
    out_dir.mkdir(exist_ok=True)
    (out_dir / MARKER).touch()  # claimed before the slow part, so the check above stays true
    stage = Path(tempfile.mkdtemp(prefix=".frames-", dir=video.parent))
    try:
        got = extract(ffmpeg, video, times, stage, t0)
        if not got:
            raise Fail("コマを切り出せません（ffmpeg が失敗しました）", [str(video), *errors[-2:]])
        sheet([p for _, p in got], [label_for(t, offsets) for t, _ in got], stage / "sheet.png")
        # only now replace the earlier frames of the same folder (only files with dp's own names)
        for old in out_dir.iterdir():
            if OURS.fullmatch(old.name):
                old.unlink()
        for f in stage.iterdir():
            f.replace(out_dir / f.name)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    got = [(t, out_dir / p.name) for t, p in got]
    sheet_path = out_dir / "sheet.png"
    paths = [p for _, p in got]
    span = f"{times[0]:.2f}〜{times[-1]:.2f} 秒" if len(times) > 1 else f"{times[0]:.2f} 秒"
    lines = [f"動画 {dur:.1f} 秒。コマ {len(paths)} 枚（{span}）", f"コマ割り: {rel(sheet_path)}",
             f"コマ: {rel(out_dir)}/"]
    return lines, {"duration": round(dur, 2), "frames": [str(p) for p in paths], "sheet": str(sheet_path)}
