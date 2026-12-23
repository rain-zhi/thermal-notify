#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在临时模拟 scan_debug 目录造一个带 scan.json + pano_annotated.jpg 的假包（不碰 rbd_c13）。"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIM_DIR = ROOT / "tests" / "manual_scan_debug"
FIXTURE = ROOT / "tests" / "fixtures" / "annotated.jpg"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--position", default="center")
    ap.add_argument("--az", type=float, default=10.0)
    ap.add_argument("--pitch", type=float, default=0.0)
    ap.add_argument("--score", type=float, default=0.91)
    ap.add_argument("--name", default="")
    ap.add_argument("--dir", default="", help="目标模拟 scan_debug 目录（默认 tests/manual_scan_debug）")
    args = ap.parse_args()
    sim_dir = Path(args.dir) if args.dir else SIM_DIR
    sim_dir.mkdir(parents=True, exist_ok=True)
    ts = time.time()
    name = args.name or (time.strftime("%Y%m%d_%H%M%S", time.localtime(ts)) + "_panorama")
    bdir = sim_dir / name
    n = 1
    while bdir.exists():
        bdir = sim_dir / ("%s_%d" % (name, n))
        n += 1
    bdir.mkdir(parents=True)
    scan = {
        "mode": "panorama",
        "ts": ts,
        "observations": [
            {
                "position": args.position,
                "az": args.az,
                "pitch_aim": args.pitch,
                "track_id": 7,
                "score": args.score,
                "edge_clipped": False,
            }
        ],
        "presence": {
            "left": args.position == "left",
            "center": args.position == "center",
            "right": args.position == "right",
        },
        "error": None,
    }
    (bdir / "scan.json").write_text(json.dumps(scan, ensure_ascii=False, indent=2), encoding="utf-8")
    (bdir / "pano_annotated.jpg").write_bytes(FIXTURE.read_bytes())
    print(str(bdir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())