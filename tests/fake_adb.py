#!/usr/bin/env python3
"""A stand-in for adb in end-to-end tests: one emulator showing tests/fixtures/$FAKE_ADB_XML.

Screenshots are $FAKE_ADB_PNG (a PNG file). Only the commands dp audit needs are answered.
"""
import os
import sys
from pathlib import Path

FIX = Path(__file__).resolve().parent / "fixtures"
args = sys.argv[1:]
if args[:1] == ["-s"]:
    args = args[2:]
out = sys.stdout


def say(text):
    out.write(text)
    out.flush()


if args[:1] == ["devices"]:
    say("List of devices attached\nemulator-5554          device product:sdk model:sdk_gphone64 device:emu64\n")
elif args[:1] == ["exec-out"]:
    cmd = args[1]
    if cmd.startswith("uiautomator dump"):
        say((FIX / os.environ.get("FAKE_ADB_XML", "audit.xml")).read_text() + "\nUI hierchary dumped to: /dev/tty\n")
    elif cmd.startswith("screencap"):
        sys.stdout.buffer.write(Path(os.environ["FAKE_ADB_PNG"]).read_bytes())
elif args[:1] == ["shell"]:
    cmd = " ".join(args[1:])
    if cmd.startswith("wm size"):
        say("Physical size: 1080x2400\n")
    elif cmd.startswith("wm density"):
        say("Physical density: 420\n")
    elif "mCurrentFocus" in cmd:
        say("  mCurrentFocus=Window{1a2b u0 com.example.notes/com.example.notes.EditorActivity}\n")
    elif cmd.startswith("getprop ro.kernel.qemu"):
        say("1\n")
    elif cmd.startswith("getprop ro.build.version.sdk"):
        say("35\n")
    elif cmd.startswith("getprop"):
        say("\n")
else:
    sys.exit(1)
