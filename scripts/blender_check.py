#!/usr/bin/env python3
"""Acceptance check for Blender work: open a saved .blend headless and assert what is in it.

Used as a claude_run.py --check, so it must fail when the scene is missing or empty:

    blender_check.py scene.blend --min-meshes 8 --camera --light --render render.png

Exit 0 = every assertion holds; 1 = an assertion failed (printed); 2 = could not run Blender.
Blender is found via $BLENDER, then PATH, then the macOS app bundle.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

APP_BUNDLE = "/Applications/Blender.app/Contents/MacOS/Blender"

# Runs inside Blender: dump scene facts as one JSON line.
PROBE = r"""
import bpy, json
s = bpy.context.scene
objs = list(s.objects)
print("BLENDER_CHECK " + json.dumps({
    "meshes": sum(o.type == "MESH" for o in objs),
    "lights": sum(o.type == "LIGHT" for o in objs),
    "camera": s.camera is not None,
    "materials": sum(1 for m in bpy.data.materials if m.users),
    "names": sorted(o.name for o in objs)[:200],
}))
"""


def blender_bin() -> str:
    for cand in (os.environ.get("BLENDER"), shutil.which("blender"), APP_BUNDLE):
        if cand and Path(cand).exists():
            return cand
    return ""


def png_size(path: Path) -> tuple[int, int] | None:
    head = path.read_bytes()[:24]
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", head[16:24])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("blend", type=Path)
    ap.add_argument("--min-meshes", type=int, default=1)
    ap.add_argument("--min-materials", type=int, default=0)
    ap.add_argument("--camera", action="store_true", help="scene must have an active camera")
    ap.add_argument("--light", action="store_true", help="scene must have at least one light")
    ap.add_argument("--has", action="append", default=[], metavar="TEXT",
                    help="some object name must contain TEXT (case-insensitive; 'pool|basin' = either), repeatable")
    ap.add_argument("--render", type=Path, help="PNG that must exist, be valid and at least --min-px wide")
    ap.add_argument("--min-px", type=int, default=640)
    args = ap.parse_args()

    problems = []
    if args.render:
        if not args.render.is_file():
            problems.append(f"render {args.render} not found")
        else:
            size = png_size(args.render)
            if not size:
                problems.append(f"render {args.render} is not a PNG")
            elif size[0] < args.min_px:
                problems.append(f"render is {size[0]}x{size[1]}, narrower than {args.min_px}px")
            elif args.blend.is_file() and args.render.stat().st_mtime < args.blend.stat().st_mtime - 3600:
                problems.append("render is more than an hour older than the .blend (stale render?)")

    if not args.blend.is_file():
        problems.append(f"{args.blend} not found")
    else:
        exe = blender_bin()
        if not exe:
            print("blender_check: Blender not found (set $BLENDER)")
            return 2
        with tempfile.TemporaryDirectory() as tmp:   # keep Blender's own writes out of the project
            env = dict(os.environ, BLENDER_USER_CONFIG=tmp, BLENDER_USER_SCRIPTS=tmp, TMPDIR=tmp)
            proc = subprocess.run([exe, "-b", "--factory-startup", str(args.blend), "--python-expr", PROBE],
                                  capture_output=True, text=True, timeout=120, env=env)
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("BLENDER_CHECK ")), "")
        if not line:
            print("blender_check: could not read the scene:\n" + (proc.stdout + proc.stderr)[-1500:])
            return 2
        facts = json.loads(line.split(" ", 1)[1])
        print(f"scene: {facts['meshes']} meshes, {facts['lights']} lights, camera={facts['camera']}, "
              f"{facts['materials']} materials")
        if facts["meshes"] < args.min_meshes:
            problems.append(f"{facts['meshes']} mesh objects, need at least {args.min_meshes}")
        if facts["materials"] < args.min_materials:
            problems.append(f"{facts['materials']} materials in use, need at least {args.min_materials}")
        if args.camera and not facts["camera"]:
            problems.append("no active camera")
        if args.light and not facts["lights"]:
            problems.append("no light")
        names = [n.lower() for n in facts["names"]]
        problems += [f"no object named like {t!r}" for t in args.has
                     if not any(alt.strip().lower() in n for alt in t.split("|") if alt.strip() for n in names)]

    for p in problems:
        print("FAIL: " + p)
    if not problems:
        print("OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
