#!/usr/bin/env python3

import argparse
import json
import signal
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cv2
from opencv_capture_probe import list_avfoundation_devices, resolve_index


class SharedState:
    def __init__(self, output_dir: Path, device_name: str | None, device_index: int):
        self.lock = threading.Lock()
        self.output_dir = output_dir
        self.device_name = device_name
        self.device_index = device_index
        self.latest_jpeg = None
        self.latest_timestamp = None
        self.latest_shape = None
        self.frame_count = 0
        self.opened = False
        self.backend = None
        self.last_error = None
        self.last_open_attempt = None

    def snapshot(self):
        with self.lock:
            return {
                "opened": self.opened,
                "backend": self.backend,
                "device_name": self.device_name,
                "device_index": self.device_index,
                "frame_count": self.frame_count,
                "latest_timestamp": self.latest_timestamp,
                "latest_shape": self.latest_shape,
                "last_error": self.last_error,
                "last_open_attempt": self.last_open_attempt,
                "has_frame": self.latest_jpeg is not None,
                "latest_frame_path": str(self.output_dir / "latest.jpg"),
                "meta_path": str(self.output_dir / "meta.json"),
            }


def write_meta(state: SharedState):
    meta_path = state.output_dir / "meta.json"
    meta_path.write_text(json.dumps(state.snapshot(), ensure_ascii=False, indent=2))


class CaptureWorker(threading.Thread):
    def __init__(
        self,
        state: SharedState,
        device_index: int,
        width: int | None,
        height: int | None,
        fps_limit: float,
        jpeg_quality: int,
        force_open: bool,
        retry_seconds: float,
    ):
        super().__init__(daemon=True)
        self.state = state
        self.device_index = device_index
        self.width = width
        self.height = height
        self.fps_limit = fps_limit
        self.jpeg_quality = jpeg_quality
        self.force_open = force_open
        self.retry_seconds = retry_seconds
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    def _open_capture(self):
        cap = cv2.VideoCapture(self.device_index, cv2.CAP_AVFOUNDATION)
        if self.force_open and not cap.isOpened():
            cap.open(self.device_index, cv2.CAP_AVFOUNDATION)

        with self.state.lock:
            self.state.last_open_attempt = time.strftime("%Y-%m-%d %H:%M:%S")
            self.state.opened = bool(cap.isOpened())
            self.state.backend = cap.getBackendName() if cap.isOpened() else None
            self.state.last_error = None if cap.isOpened() else "capture_open_failed"
        write_meta(self.state)

        if not cap.isOpened():
            cap.release()
            return None

        if self.width:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        if self.height:
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        return cap

    def run(self):
        frame_interval = 1.0 / self.fps_limit if self.fps_limit > 0 else 0.0
        while not self.stop_event.is_set():
            cap = self._open_capture()
            if cap is None:
                time.sleep(self.retry_seconds)
                continue

            try:
                while not self.stop_event.is_set():
                    started = time.time()
                    ok, frame = cap.read()
                    if not ok or frame is None or frame.size == 0:
                        with self.state.lock:
                            self.state.opened = False
                            self.state.last_error = "frame_read_failed"
                        write_meta(self.state)
                        break

                    ok, encoded = cv2.imencode(
                        ".jpg",
                        frame,
                        [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality],
                    )
                    if not ok:
                        with self.state.lock:
                            self.state.last_error = "jpeg_encode_failed"
                        write_meta(self.state)
                        break

                    latest_path = self.state.output_dir / "latest.jpg"
                    latest_path.write_bytes(encoded.tobytes())

                    with self.state.lock:
                        self.state.latest_jpeg = encoded.tobytes()
                        self.state.latest_timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
                        self.state.latest_shape = list(frame.shape)
                        self.state.frame_count += 1
                        self.state.opened = True
                        self.state.last_error = None
                    write_meta(self.state)

                    if frame_interval > 0:
                        elapsed = time.time() - started
                        if elapsed < frame_interval:
                            time.sleep(frame_interval - elapsed)
            finally:
                cap.release()

            time.sleep(self.retry_seconds)


class RequestHandler(BaseHTTPRequestHandler):
    state = None
    shutdown_callback = None

    def _json(self, payload, status=HTTPStatus.OK):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _jpeg(self, data: bytes):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/health", "/meta.json"):
            self._json(self.state.snapshot())
            return
        if parsed.path == "/devices":
            self._json({"devices": list_avfoundation_devices()})
            return
        if parsed.path == "/shutdown":
            params = parse_qs(parsed.query)
            immediate = params.get("immediate", ["0"])[0] == "1"
            self._json({"ok": True, "shutting_down": True, "immediate": immediate})
            if self.shutdown_callback:
                threading.Thread(target=self.shutdown_callback, args=(immediate,), daemon=True).start()
            return
        if parsed.path == "/frame.jpg":
            with self.state.lock:
                data = self.state.latest_jpeg
            if not data:
                self._json(
                    {
                        "error": "no_frame_available",
                        "detail": "agent 尚未拿到视频帧，检查终端是否已有 Camera 权限。",
                    },
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
            self._jpeg(data)
            return
        self._json({"error": "not_found", "path": self.path}, status=HTTPStatus.NOT_FOUND)

    def log_message(self, format, *args):
        return


def parse_args():
    parser = argparse.ArgumentParser(description="本地 HDMI/UVC 视频采集代理")
    parser.add_argument("--index", type=int, default=0, help="OpenCV 视频设备索引")
    parser.add_argument("--device-name", help="按 AVFoundation 设备名或 uniqueID 选择输入源，例如 'USB Video'")
    parser.add_argument("--list-devices", action="store_true", help="列出可用 AVFoundation 视频设备并退出")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址")
    parser.add_argument("--port", type=int, default=8765, help="HTTP 监听端口")
    parser.add_argument("--width", type=int, help="请求的视频宽度")
    parser.add_argument("--height", type=int, help="请求的视频高度")
    parser.add_argument("--fps-limit", type=float, default=3.0, help="抓帧节流 FPS")
    parser.add_argument("--jpeg-quality", type=int, default=85, help="JPEG 压缩质量 0-100")
    parser.add_argument("--retry-seconds", type=float, default=2.0, help="设备打开失败后的重试间隔")
    parser.add_argument("--force-open", action="store_true", help="打开失败时额外调用 cap.open()")
    parser.add_argument(
        "--output-dir",
        default="/Users/nuoen/Documents/mcp/android_debug-mcp-server/.cache/video_capture_agent",
        help="保存 latest.jpg 和 meta.json 的目录",
    )
    parser.add_argument("--pid-file", help="额外写出 agent pid 文件")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.list_devices:
        for device in list_avfoundation_devices():
            print(f"[{device['index']}] {device['name']} | uniqueID={device['unique_id']}")
        return

    device_index = resolve_index(args.device_name, args.index)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    pid_file = Path(args.pid_file) if args.pid_file else output_dir / "agent.pid"
    pid_file.write_text(str(Path("/proc/self").resolve()) if Path("/proc/self").exists() else str(__import__("os").getpid()))

    state = SharedState(output_dir, args.device_name, device_index)
    RequestHandler.state = state

    worker = CaptureWorker(
        state=state,
        device_index=device_index,
        width=args.width,
        height=args.height,
        fps_limit=args.fps_limit,
        jpeg_quality=max(1, min(100, args.jpeg_quality)),
        force_open=args.force_open,
        retry_seconds=max(0.5, args.retry_seconds),
    )
    worker.start()

    server = ThreadingHTTPServer((args.host, args.port), RequestHandler)

    def shutdown(immediate=False, *_args):
        worker.stop()
        if immediate:
            server.server_close()
            return
        threading.Thread(target=server.shutdown, daemon=True).start()

    RequestHandler.shutdown_callback = shutdown

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print(f"video_capture_agent listening on http://{args.host}:{args.port}")
    print(f"device index: {device_index}")
    print(f"device name: {args.device_name or '(by index)'}")
    print(f"latest frame path: {output_dir / 'latest.jpg'}")
    print(f"meta path: {output_dir / 'meta.json'}")
    print(f"pid file: {pid_file}")
    print("endpoints: /health /meta.json /devices /frame.jpg /shutdown")

    try:
        server.serve_forever()
    finally:
        worker.stop()
        server.server_close()
        if pid_file.exists():
            pid_file.unlink()


if __name__ == "__main__":
    main()
