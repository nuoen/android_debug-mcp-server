#!/usr/bin/env python3
"""Background screenshot recorder for android-debug MCP repro sessions."""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from PIL import Image as PILImage


ADB_PATH = shutil.which("adb") or "adb"
SCREENSHOT_SCALE = 0.5
SCREENSHOT_JPEG_QUALITY = 60


def compress_screenshot(png_data: bytes) -> bytes:
    img = PILImage.open(io.BytesIO(png_data))
    new_size = (max(1, int(img.width * SCREENSHOT_SCALE)), max(1, int(img.height * SCREENSHOT_SCALE)))
    img = img.resize(new_size, PILImage.LANCZOS)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=SCREENSHOT_JPEG_QUALITY)
    return buf.getvalue()


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: repro_screenshot_recorder.py <serial> <output_dir> <interval_sec>", file=sys.stderr)
        return 2

    serial = sys.argv[1]
    output_dir = Path(sys.argv[2])
    interval_sec = float(sys.argv[3])
    output_dir.mkdir(parents=True, exist_ok=True)

    seq = 0
    while True:
        cmd = [ADB_PATH]
        if serial:
            cmd += ["-s", serial]
        cmd += ["exec-out", "screencap", "-p"]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode == 0 and proc.stdout[:4] == b"\x89PNG":
            try:
                jpeg_data = compress_screenshot(proc.stdout)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                (output_dir / f"{seq:05d}_{ts}.jpg").write_bytes(jpeg_data)
                seq += 1
            except Exception:
                pass
        time.sleep(interval_sec)


if __name__ == "__main__":
    raise SystemExit(main())
