#!/usr/bin/env python3

import argparse
import time
from pathlib import Path

import cv2

try:
    from AVFoundation import (
        AVCaptureDeviceDiscoverySession,
        AVCaptureDeviceTypeBuiltInWideAngleCamera,
        AVCaptureDeviceTypeContinuityCamera,
        AVCaptureDeviceTypeExternalUnknown,
        AVMediaTypeVideo,
    )
except Exception:
    AVCaptureDeviceDiscoverySession = None


def list_avfoundation_devices():
    if AVCaptureDeviceDiscoverySession is None:
        return []
    discovery = AVCaptureDeviceDiscoverySession.discoverySessionWithDeviceTypes_mediaType_position_(
        [
            AVCaptureDeviceTypeExternalUnknown,
            AVCaptureDeviceTypeBuiltInWideAngleCamera,
            AVCaptureDeviceTypeContinuityCamera,
        ],
        AVMediaTypeVideo,
        0,
    )
    devices = []
    for index, device in enumerate(discovery.devices()):
        devices.append(
            {
                "index": index,
                "name": str(device.localizedName()),
                "unique_id": str(device.uniqueID()),
            }
        )
    return devices


def resolve_index(device_name: str | None, index: int) -> int:
    if not device_name:
        return index
    devices = list_avfoundation_devices()
    for device in devices:
        if device["name"] == device_name or device["unique_id"] == device_name:
            return device["index"]
    for device in devices:
        if device_name.lower() in device["name"].lower():
            return device["index"]
    raise SystemExit(f"未找到视频设备: {device_name}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--device-name")
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--output", default="opencv_frame.jpg")
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--force-open", action="store_true", help="Retry opening the capture device if initial open fails.")
    args = parser.parse_args()

    if args.list_devices:
        for device in list_avfoundation_devices():
            print(f"[{device['index']}] {device['name']} | uniqueID={device['unique_id']}")
        return 0

    device_index = resolve_index(args.device_name, args.index)
    cap = cv2.VideoCapture(device_index)
    if args.force_open and not cap.isOpened():
        cap.open(device_index)
    print(f"BACKEND {cap.getBackendName() if cap.isOpened() else 'N/A'}")
    print(f"OPENED {cap.isOpened()}")
    print(f"INDEX {device_index}")
    if not cap.isOpened():
        return 1

    if args.width:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    if args.height:
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)

    start = time.time()
    frame = None
    while time.time() - start < args.timeout:
        ret, current = cap.read()
        if ret and current is not None and current.size > 0:
            frame = current
            break
        time.sleep(0.05)

    width = cap.get(cv2.CAP_PROP_FRAME_WIDTH)
    height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
    fps = cap.get(cv2.CAP_PROP_FPS)
    print(f"PROP width={width} height={height} fps={fps}")

    if frame is None:
        print("FRAME False")
        cap.release()
        return 2

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), frame)
    print(f"FRAME True shape={frame.shape} output={out}")
    cap.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
