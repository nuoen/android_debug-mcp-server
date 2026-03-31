#!/usr/bin/env python3

import argparse
import json
import time
from pathlib import Path

import cv2
from PIL import Image, ImageStat


def luminance_stats(frame_path: Path):
    img = Image.open(frame_path).convert("RGB")
    stat = ImageStat.Stat(img)
    return {
        "mean": [round(v, 2) for v in stat.mean],
        "extrema": stat.extrema,
        "center": img.getpixel((img.size[0] // 2, img.size[1] // 2)),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--output-dir", default="/Users/nuoen/Documents/mcp/android_debug-mcp-server/.cache/opencv_blackframe_check")
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--interval", type=float, default=0.5)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--force-open", action="store_true")
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    cap = cv2.VideoCapture(args.index)
    if args.force_open and not cap.isOpened():
        cap.open(args.index)

    print(f"BACKEND {cap.getBackendName() if cap.isOpened() else 'N/A'}")
    print(f"OPENED {cap.isOpened()}")
    if not cap.isOpened():
        return 1

    results = []
    for i in range(args.count):
        start = time.time()
        frame = None
        while time.time() - start < args.timeout:
            ret, current = cap.read()
            if ret and current is not None and current.size > 0:
                frame = current
                break
            time.sleep(0.05)

        if frame is None:
            results.append({"index": i, "ok": False, "error": "timeout_no_frame"})
            continue

        frame_path = output_dir / f"frame_{i:02d}.jpg"
        cv2.imwrite(str(frame_path), frame)
        stats = luminance_stats(frame_path)
        black = all(pair == (0, 0) for pair in stats["extrema"])
        result = {
            "index": i,
            "ok": True,
            "path": str(frame_path),
            "shape": list(frame.shape),
            "stats": stats,
            "is_full_black": black,
        }
        results.append(result)
        print(json.dumps(result, ensure_ascii=False))
        time.sleep(args.interval)

    cap.release()

    summary = {
        "opened": True,
        "frame_count": len(results),
        "captured_count": sum(1 for r in results if r.get("ok")),
        "black_count": sum(1 for r in results if r.get("is_full_black")),
        "all_black": all(r.get("is_full_black") for r in results if r.get("ok")) if any(r.get("ok") for r in results) else False,
        "results": results,
    }
    summary_path = output_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"SUMMARY {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
