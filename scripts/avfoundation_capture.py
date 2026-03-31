#!/usr/bin/env python3

import argparse
import ctypes
import sys
import time
from pathlib import Path

import objc
from AVFoundation import (
    AVCaptureDevice,
    AVCaptureDeviceDiscoverySession,
    AVCaptureDeviceInput,
    AVCaptureDeviceTypeBuiltInWideAngleCamera,
    AVCaptureDeviceTypeContinuityCamera,
    AVCaptureDeviceTypeExternalUnknown,
    AVCaptureSession,
    AVCaptureSessionPresetHigh,
    AVCaptureVideoDataOutput,
    AVMediaTypeVideo,
)
from Cocoa import NSObject
from CoreMedia import CMSampleBufferGetImageBuffer, CMVideoFormatDescriptionGetDimensions
from Quartz import (
    CIContext,
    CIImage,
    CGImageDestinationAddImage,
    CGImageDestinationCreateWithURL,
    CGImageDestinationFinalize,
    kCGImageDestinationLossyCompressionQuality,
)

LIBDISPATCH = ctypes.CDLL("/usr/lib/system/libdispatch.dylib")
LIBDISPATCH.dispatch_queue_create.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
LIBDISPATCH.dispatch_queue_create.restype = ctypes.c_void_p


def list_devices() -> list[AVCaptureDevice]:
    discovery = AVCaptureDeviceDiscoverySession.discoverySessionWithDeviceTypes_mediaType_position_(
        [
            AVCaptureDeviceTypeExternalUnknown,
            AVCaptureDeviceTypeBuiltInWideAngleCamera,
            AVCaptureDeviceTypeContinuityCamera,
        ],
        AVMediaTypeVideo,
        0,
    )
    return list(discovery.devices())


def find_device(name: str | None) -> AVCaptureDevice:
    devices = list_devices()
    if not devices:
        raise RuntimeError("未发现视频设备")
    if not name:
        return devices[0]
    for device in devices:
        if device.localizedName() == name or device.uniqueID() == name:
            return device
    for device in devices:
        if name.lower() in str(device.localizedName()).lower():
            return device
    raise RuntimeError(f"未找到视频设备: {name}")


class FrameDelegate(NSObject):
    __pyobjc_protocols__ = [objc.protocolNamed("AVCaptureVideoDataOutputSampleBufferDelegate")]

    def initWithOutput_timeout_(self, output_path: str, timeout_seconds: float):
        self = objc.super(FrameDelegate, self).init()
        if self is None:
            return None
        self.output_path = output_path
        self.timeout_seconds = timeout_seconds
        self.start_time = time.time()
        self.done = False
        self.error = None
        self.ci_context = CIContext.context()
        return self

    def captureOutput_didOutputSampleBuffer_fromConnection_(self, output, sample_buffer, connection):
        if self.done:
            return
        image_buffer = CMSampleBufferGetImageBuffer(sample_buffer)
        if image_buffer is None:
            return
        ci_image = CIImage.imageWithCVImageBuffer_(image_buffer)
        cg_image = self.ci_context.createCGImage_fromRect_(ci_image, ci_image.extent())
        if cg_image is None:
            return

        url = Path(self.output_path).expanduser().resolve().as_uri()
        destination = CGImageDestinationCreateWithURL(url, "public.jpeg", 1, None)
        if destination is None:
            self.error = "无法创建 JPEG 输出"
            self.done = True
            return

        props = {kCGImageDestinationLossyCompressionQuality: 0.9}
        CGImageDestinationAddImage(destination, cg_image, props)
        ok = CGImageDestinationFinalize(destination)
        if not ok:
            self.error = "无法写出 JPEG"
        self.done = True

    def timed_out(self) -> bool:
        return time.time() - self.start_time > self.timeout_seconds


def print_devices() -> None:
    devices = list_devices()
    if not devices:
        print("未发现视频设备")
        return
    for index, device in enumerate(devices):
        print(f"[{index}] {device.localizedName()} | uniqueID={device.uniqueID()}")
        for fmt in list(device.formats())[:12]:
            desc = fmt.formatDescription()
            dims = CMVideoFormatDescriptionGetDimensions(desc)
            ranges = ",".join(
                f"{r.minFrameRate():.3f}-{r.maxFrameRate():.3f}" for r in fmt.videoSupportedFrameRateRanges()
            )
            print(f"    {dims.width}x{dims.height} fps={ranges}")


def capture_frame(device_name: str | None, output_path: str, timeout_seconds: float) -> None:
    device = find_device(device_name)
    session = AVCaptureSession.alloc().init()
    session.beginConfiguration()
    if session.canSetSessionPreset_(AVCaptureSessionPresetHigh):
        session.setSessionPreset_(AVCaptureSessionPresetHigh)

    input_obj, err = AVCaptureDeviceInput.deviceInputWithDevice_error_(device, None)
    if input_obj is None:
        raise RuntimeError(f"无法创建设备输入: {err}")
    if not session.canAddInput_(input_obj):
        raise RuntimeError("无法添加视频输入")
    session.addInput_(input_obj)

    output = AVCaptureVideoDataOutput.alloc().init()
    output.setAlwaysDiscardsLateVideoFrames_(True)
    output.setVideoSettings_({"PixelFormatType": 1111970369})
    if not session.canAddOutput_(output):
        raise RuntimeError("无法添加视频输出")
    session.addOutput_(output)
    session.commitConfiguration()

    delegate = FrameDelegate.alloc().initWithOutput_timeout_(output_path, timeout_seconds)
    queue = LIBDISPATCH.dispatch_queue_create(b"android_debug_mcp.avf_capture", None)
    output.setSampleBufferDelegate_queue_(delegate, queue)
    session.startRunning()

    try:
        while not delegate.done:
            if delegate.timed_out():
                raise TimeoutError(f"在 {timeout_seconds}s 内未收到视频帧")
            time.sleep(0.05)
    finally:
        session.stopRunning()

    if delegate.error:
        raise RuntimeError(delegate.error)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--device-name")
    parser.add_argument("--output", default="frame.jpg")
    parser.add_argument("--timeout", type=float, default=8.0)
    args = parser.parse_args()

    if args.list:
        print_devices()
        return 0

    try:
        capture_frame(args.device_name, args.output, args.timeout)
    except Exception as exc:
        print(f"CAPTURE_FAILED {exc}", file=sys.stderr)
        return 1

    print(f"CAPTURE_OK {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
