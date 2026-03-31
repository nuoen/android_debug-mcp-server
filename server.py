"""Android Debug MCP Server — control Android devices via adb."""

import asyncio
import base64
import contextlib
import io
import json
import hashlib
import os
import re
import shutil as shutil_lib
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from PIL import Image as PILImage

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import TextContent

# ---------------------------------------------------------------------------
# Screenshot compression config
# ---------------------------------------------------------------------------
SCREENSHOT_SCALE = 0.5  # 50% of original resolution
SCREENSHOT_JPEG_QUALITY = 60  # JPEG quality (1-100)
REPRO_SCREENSHOT_INTERVAL_SEC = 1.0


def compress_screenshot(png_data: bytes) -> bytes:
    """Compress PNG screenshot to smaller JPEG. ~1.7MB PNG → ~50-80KB JPEG."""
    img = PILImage.open(io.BytesIO(png_data))
    new_size = (int(img.width * SCREENSHOT_SCALE), int(img.height * SCREENSHOT_SCALE))
    img = img.resize(new_size, PILImage.LANCZOS)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=SCREENSHOT_JPEG_QUALITY)
    return buf.getvalue()


def compute_image_ahash(image_bytes: bytes, size: int = 8) -> str:
    img = PILImage.open(io.BytesIO(image_bytes)).convert("L").resize((size, size), PILImage.LANCZOS)
    pixels = list(img.getdata())
    avg = sum(pixels) / len(pixels)
    bits = "".join("1" if px >= avg else "0" for px in pixels)
    return f"{int(bits, 2):0{size * size // 4}x}"


def hamming_distance_hex(a: str, b: str) -> int:
    if not a or not b:
        return 9999
    return (int(a, 16) ^ int(b, 16)).bit_count()

# ---------------------------------------------------------------------------
# ADB Client
# ---------------------------------------------------------------------------

ADB_PATH = shutil.which("adb") or "adb"

KEY_ALIASES: dict[str, str] = {
    "home": "3",
    "back": "4",
    "call": "5",
    "end_call": "6",
    "power": "26",
    "volume_up": "24",
    "volume_down": "25",
    "volume_mute": "164",
    "camera": "27",
    "tab": "61",
    "space": "62",
    "enter": "66",
    "ok": "66",
    "delete": "67",
    "menu": "82",
    "search": "84",
    "media_play_pause": "85",
    "play_pause": "85",
    "next_song": "87",
    "previous_song": "88",
    "app_switch": "187",
    "page_up": "92",
    "page_down": "93",
    "escape": "111",
    # D-pad keys (essential for TV devices)
    "up": "19",
    "down": "20",
    "left": "21",
    "right": "22",
    "center": "23",
    "dpad_up": "19",
    "dpad_down": "20",
    "dpad_left": "21",
    "dpad_right": "22",
    "dpad_center": "23",
}

LINUX_KEY_TO_ANDROID: dict[str, str] = {
    "KEY_HOME": "home",
    "KEY_BACK": "back",
    "KEY_ENTER": "enter",
    "KEY_UP": "up",
    "KEY_DOWN": "down",
    "KEY_LEFT": "left",
    "KEY_RIGHT": "right",
    "KEY_VOLUMEUP": "volume_up",
    "KEY_VOLUMEDOWN": "volume_down",
    "KEY_POWER": "power",
    "KEY_MENU": "menu",
    "KEY_SEARCH": "search",
    "KEY_PLAYPAUSE": "media_play_pause",
    "KEY_NEXTSONG": "next_song",
    "KEY_PREVIOUSSONG": "previous_song",
    "KEY_TAB": "tab",
    "KEY_SPACE": "space",
}

REPRO_SESSION_DIR = Path(tempfile.gettempdir()) / "android_debug_mcp_sessions"
REPRO_SESSION_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_AGENT_DEFAULT_BASE_URL = os.environ.get("ANDROID_VIDEO_AGENT_URL", "http://127.0.0.1:8765")


def _video_agent_fetch(path: str, timeout: float = 5.0) -> tuple[int, bytes, str]:
    url = f"{VIDEO_AGENT_DEFAULT_BASE_URL}{path}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            return resp.status, data, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type", "")
    except urllib.error.URLError as e:
        raise RuntimeError(f"video agent unavailable at {VIDEO_AGENT_DEFAULT_BASE_URL}: {e.reason}") from e


def _video_agent_fetch_json(path: str, timeout: float = 5.0) -> dict:
    status, data, _content_type = _video_agent_fetch(path, timeout=timeout)
    if status >= 400:
        detail = data.decode("utf-8", "replace")
        raise RuntimeError(f"video agent request failed ({status}): {detail}")
    return json.loads(data.decode("utf-8"))


def _video_agent_fetch_jpeg(path: str = "/frame.jpg", timeout: float = 5.0) -> bytes:
    status, data, content_type = _video_agent_fetch(path, timeout=timeout)
    if status >= 400:
        detail = data.decode("utf-8", "replace")
        raise RuntimeError(f"video agent frame request failed ({status}): {detail}")
    if "image/jpeg" not in content_type and not data:
        raise RuntimeError(f"video agent did not return JPEG data (content-type={content_type})")
    return data
REPRO_SCREENSHOT_RECORDER = Path(__file__).parent / "scripts" / "repro_screenshot_recorder.py"
GETEVENT_KEY_RE = re.compile(
    r"\[\s*(?P<ts>[^\]]+)\]\s+(?P<device>/dev/input/\S+):\s+EV_KEY\s+"
    r"(?P<key>KEY_[A-Z0-9_]+)\s+(?P<state>DOWN|UP|REPEAT)"
)


class AdbClient:
    def __init__(self) -> None:
        self.device_serial: str | None = None
        self._screen_size: tuple[int, int] | None = None
        self._device_type: str | None = None  # "tv", "phone", "tablet", etc.
        self._device_info: dict[str, str] | None = None

    # -- ANR/Crash dialog detection & recovery --------------------------------

    async def detect_system_dialog(self) -> dict | None:
        """Detect ANR/Crash system dialogs via dumpsys window.
        Returns dict with dialog info if found, None otherwise."""
        try:
            output = await self.shell("dumpsys window windows")
        except RuntimeError:
            return None

        # Check for ANR or Crash dialog windows
        # Common window names: "Application Not Responding", "Application Error"
        # Chinese variants: "没有响应", "已停止运行"
        dialog_indicators = [
            "Application Not Responding",
            "Application Error",
            "ANR",
            "没有响应",
            "已停止运行",
            "keeps stopping",
            "isn't responding",
        ]

        lines = output.splitlines()
        for i, line in enumerate(lines):
            for indicator in dialog_indicators:
                if indicator.lower() in line.lower():
                    # Extract package name if possible
                    pkg = ""
                    for l in lines[max(0, i - 5):i + 5]:
                        if "mOwnerPackage" in l or "package=" in l:
                            pkg = l.split("=")[-1].strip()
                            break
                    return {
                        "type": "anr" if "respond" in indicator.lower() or "ANR" in indicator or "没有响应" in indicator else "crash",
                        "indicator": indicator,
                        "package": pkg,
                    }

        # Also check via focused window for dialog
        try:
            focus = await self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedWindow' || true")
            if "Application Not Responding" in focus or "Application Error" in focus or "没有响应" in focus:
                return {"type": "anr", "indicator": "focused_dialog", "package": ""}
        except RuntimeError:
            pass

        return None

    async def dismiss_dialog(self) -> str:
        """Try to dismiss ANR/Crash dialog. Returns action taken."""
        dialog = await self.detect_system_dialog()
        if not dialog:
            return "no_dialog"

        dialog_type = dialog["type"]

        # Strategy 1: Press DPAD_DOWN + ENTER to select "等待/Wait" (for ANR)
        # Strategy 2: Press BACK to dismiss
        # Strategy 3: Press ENTER to dismiss "OK/关闭" button (for Crash)
        if dialog_type == "anr":
            # ANR dialog typically has "关闭应用" (top) and "等待" (bottom)
            # Navigate to "等待" (Wait) and press it
            await self.shell("input keyevent 20")  # DPAD_DOWN to "等待"
            await asyncio.sleep(0.3)
            await self.shell("input keyevent 23")  # DPAD_CENTER to confirm
            await asyncio.sleep(1.0)
            return f"dismissed_anr (package={dialog.get('package', 'unknown')})"
        else:
            # Crash dialog: press ENTER/CENTER to dismiss "确定/OK"
            await self.shell("input keyevent 23")  # DPAD_CENTER
            await asyncio.sleep(1.0)
            return f"dismissed_crash (package={dialog.get('package', 'unknown')})"

    async def check_and_recover(self) -> str | None:
        """Check for system dialogs and auto-dismiss. Returns recovery action or None."""
        result = await self.dismiss_dialog()
        if result == "no_dialog":
            return None
        # Double-check: sometimes there are stacked dialogs
        second = await self.dismiss_dialog()
        if second != "no_dialog":
            return f"{result}, then {second}"
        return result

    # -- low-level helpers --------------------------------------------------

    async def run_raw(self, *args: str) -> bytes:
        """Run an adb command and return raw stdout bytes."""
        cmd = [ADB_PATH]
        if self.device_serial:
            cmd += ["-s", self.device_serial]
        cmd += list(args)
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(
                f"adb {' '.join(args)} failed (rc={proc.returncode}): {stderr.decode(errors='replace')}"
            )
        return stdout

    async def run(self, *args: str) -> str:
        """Run an adb command and return stdout as text."""
        return (await self.run_raw(*args)).decode(errors="replace").strip()

    async def shell(self, command: str) -> str:
        """Run `adb shell <command>`."""
        return await self.run("shell", command)

    # -- device management --------------------------------------------------

    async def ensure_device(self) -> str:
        """Detect connected device. Returns serial."""
        if self.device_serial:
            return self.device_serial
        output = await self.run("devices")
        lines = [
            l for l in output.splitlines()[1:] if l.strip() and "device" in l
        ]
        if not lines:
            raise RuntimeError("No Android device connected. Check adb devices.")
        # Pick first available device
        self.device_serial = lines[0].split("\t")[0]
        return self.device_serial

    async def get_screen_size(self) -> tuple[int, int]:
        """Return (width, height). Cached after first call."""
        if self._screen_size:
            return self._screen_size
        await self.ensure_device()
        output = await self.shell("wm size")
        # "Physical size: 1080x2400"
        for line in output.splitlines():
            if "size" in line.lower():
                wh = line.split(":")[-1].strip()
                w, h = wh.split("x")
                self._screen_size = (int(w), int(h))
                return self._screen_size
        raise RuntimeError(f"Cannot parse screen size from: {output}")

    async def detect_device(self) -> dict[str, str]:
        """Detect device type and basic info. Cached after first call."""
        if self._device_info:
            return self._device_info
        await self.ensure_device()
        props = {}
        for prop in [
            "ro.build.characteristics",
            "ro.product.model",
            "ro.product.brand",
            "ro.build.version.release",
            "ro.build.version.sdk",
        ]:
            props[prop] = await self.shell(f"getprop {prop}")

        characteristics = props.get("ro.build.characteristics", "").lower()
        model = props.get("ro.product.model", "").lower()
        # Detect TV: check characteristics, model name, and "mbx" (Amlogic TV box)
        if (
            "tv" in characteristics
            or "television" in characteristics
            or "mbx" in characteristics
            or "tv" in model
        ):
            self._device_type = "tv"
        elif "tablet" in characteristics:
            self._device_type = "tablet"
        elif "automotive" in characteristics:
            self._device_type = "automotive"
        else:
            self._device_type = "phone"

        self._device_info = {
            "device_type": self._device_type,
            "model": props.get("ro.product.model", "unknown"),
            "brand": props.get("ro.product.brand", "unknown"),
            "android_version": props.get("ro.build.version.release", "unknown"),
            "sdk_level": props.get("ro.build.version.sdk", "unknown"),
            "characteristics": characteristics,
        }
        return self._device_info

    @property
    def is_tv(self) -> bool:
        return self._device_type == "tv"


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

adb = AdbClient()
mcp = FastMCP("android-debug")
repro_sessions: dict[str, dict] = {}
active_repro_session_id: str | None = None


def _make_session_id() -> str:
    return datetime.now().strftime("repro_%Y%m%d_%H%M%S")


def _clear_repro_cache() -> None:
    for child in REPRO_SESSION_DIR.iterdir():
        if child.is_dir():
            shutil_lib.rmtree(child, ignore_errors=True)
        else:
            with contextlib.suppress(FileNotFoundError):
                child.unlink()


def _pid_is_alive(pid: int | None) -> bool:
    if not pid:
        return False
    with contextlib.suppress(ProcessLookupError):
        os.kill(int(pid), 0)
        return True
    return False


def _write_session_meta(session: dict) -> None:
    meta = {
        "session_id": session["session_id"],
        "started_at": session["started_at"],
        "device_serial": session["device_serial"],
        "device_type": session["device_type"],
        "capture_logcat": session["capture_logcat"],
        "capture_keyevents": session["capture_keyevents"],
        "logcat_filter": session["logcat_filter"],
        "logcat_path": str(session["logcat_path"]),
        "keyevent_path": str(session["keyevent_path"]),
        "screenshots_dir": str(session["screenshots_dir"]),
        "summary_path": str(session["summary_path"]),
        "screenshot_log_path": str(session.get("screenshot_log_path", "")),
        "start_activity": session.get("start_activity", ""),
        "start_focus": session.get("start_focus", ""),
        "start_reference_path": str(session.get("start_reference_path", "")),
        "start_reference_hash": session.get("start_reference_hash", ""),
        "session_dir": str(session["session_dir"]),
        "pids": {
            "logcat": session.get("logcat_pid"),
            "keyevents": session.get("keyevents_pid"),
            "screenshots": session.get("screenshots_pid"),
        },
        "stopped": session.get("stopped", False),
    }
    (session["session_dir"] / "session.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _load_session_from_disk(session_id: str) -> dict | None:
    session_dir = REPRO_SESSION_DIR / session_id
    meta_path = session_dir / "session.json"
    if not meta_path.exists():
        return None
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    return {
        "session_id": meta["session_id"],
        "session_dir": Path(meta["session_dir"]),
        "started_at": meta["started_at"],
        "device_serial": meta["device_serial"],
        "device_type": meta.get("device_type", ""),
        "capture_logcat": meta.get("capture_logcat", True),
        "capture_keyevents": meta.get("capture_keyevents", True),
        "logcat_filter": meta.get("logcat_filter", ""),
        "logcat_path": Path(meta["logcat_path"]),
        "keyevent_path": Path(meta["keyevent_path"]),
        "screenshots_dir": Path(meta["screenshots_dir"]),
        "summary_path": Path(meta["summary_path"]),
        "screenshot_log_path": Path(meta["screenshot_log_path"]) if meta.get("screenshot_log_path") else None,
        "start_activity": meta.get("start_activity", ""),
        "start_focus": meta.get("start_focus", ""),
        "start_reference_path": Path(meta["start_reference_path"]) if meta.get("start_reference_path") else None,
        "start_reference_hash": meta.get("start_reference_hash", ""),
        "logcat_pid": meta.get("pids", {}).get("logcat"),
        "keyevents_pid": meta.get("pids", {}).get("keyevents"),
        "screenshots_pid": meta.get("pids", {}).get("screenshots"),
        "stopped": meta.get("stopped", False),
    }


def _find_disk_sessions() -> list[dict]:
    sessions: list[dict] = []
    for child in sorted(REPRO_SESSION_DIR.iterdir()):
        if not child.is_dir():
            continue
        session = _load_session_from_disk(child.name) or _rebuild_session_from_dir(child.name)
        if session:
            sessions.append(session)
    return sessions


def _rebuild_session_from_dir(session_id: str) -> dict | None:
    session_dir = REPRO_SESSION_DIR / session_id
    if not session_dir.is_dir():
        return None

    logcat_path = session_dir / "logcat.txt"
    keyevent_path = session_dir / "keyevents.txt"
    screenshots_dir = session_dir / "screenshots"
    summary_path = session_dir / "summary.json"
    screenshot_log_path = session_dir / "screenshots.log"
    start_reference_path = session_dir / "start_reference.jpg"
    if not start_reference_path.exists() and screenshots_dir.is_dir():
        start_reference_path = next(iter(sorted(screenshots_dir.glob("*.jpg"))), None)
    start_reference_hash = ""
    if start_reference_path and Path(start_reference_path).exists():
        with contextlib.suppress(Exception):
            start_reference_hash = compute_image_ahash(Path(start_reference_path).read_bytes())

    if not (
        logcat_path.exists()
        or keyevent_path.exists()
        or screenshots_dir.is_dir()
        or summary_path.exists()
    ):
        return None

    started_at = datetime.fromtimestamp(session_dir.stat().st_mtime).isoformat(timespec="seconds")
    return {
        "session_id": session_id,
        "session_dir": session_dir,
        "started_at": started_at,
        "device_serial": adb.device_serial,
        "device_type": "",
        "capture_logcat": True,
        "capture_keyevents": keyevent_path.exists(),
        "logcat_filter": "",
        "logcat_path": logcat_path,
        "keyevent_path": keyevent_path,
        "screenshots_dir": screenshots_dir,
        "summary_path": summary_path,
        "screenshot_log_path": screenshot_log_path if screenshot_log_path.exists() else None,
        "start_activity": "",
        "start_focus": "",
        "start_reference_path": start_reference_path,
        "start_reference_hash": start_reference_hash,
        "logcat_pid": None,
        "keyevents_pid": None,
        "screenshots_pid": None,
        "stopped": summary_path.exists(),
        "recovered_from_dir": True,
    }


def _find_runtime_recorder_pids(device_serial: str | None) -> dict[str, list[int]]:
    result = {"logcat": [], "keyevents": [], "screenshots": []}
    proc = shutil.which("ps")
    if not proc:
        return result

    output = subprocess.run(
        [proc, "-ax", "-o", "pid=,command="],
        check=False,
        capture_output=True,
        text=True,
    )
    if output.returncode != 0:
        return result

    serial_marker = f"-s {device_serial}" if device_serial else ""
    for line in output.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pid_text, command = line.split(None, 1)
            pid = int(pid_text)
        except ValueError:
            continue
        if "repro_screenshot_recorder.py" in command and (not serial_marker or serial_marker in command):
            result["screenshots"].append(pid)
        elif " shell logcat -v threadtime" in command and (not serial_marker or serial_marker in command):
            result["logcat"].append(pid)
        elif " shell getevent -ltl" in command and (not serial_marker or serial_marker in command):
            result["keyevents"].append(pid)
    return result


async def _get_resumed_activity_line() -> str:
    output = await adb.shell("dumpsys activity activities | grep mResumedActivity || true")
    if not output:
        output = await adb.shell("dumpsys window | grep mCurrentFocus || true")
    return output.strip()


async def _get_focus_window_line() -> str:
    output = await adb.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedWindow' || true")
    return output.strip()


def _load_recording_summary(session_id: str) -> dict:
    summary_path = REPRO_SESSION_DIR / session_id / "summary.json"
    if not summary_path.exists():
        raise RuntimeError(f"Recording summary not found for session: {session_id}")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    start_reference_path = summary.get("start_reference_path", "")
    if not start_reference_path:
        screenshots_dir = Path(summary.get("screenshots_dir", ""))
        if screenshots_dir.is_dir():
            first_shot = next(iter(sorted(screenshots_dir.glob("*.jpg"))), None)
            if first_shot:
                start_reference_path = str(first_shot)
                summary["start_reference_path"] = start_reference_path
    if not summary.get("start_reference_hash") and start_reference_path and Path(start_reference_path).exists():
        with contextlib.suppress(Exception):
            summary["start_reference_hash"] = compute_image_ahash(Path(start_reference_path).read_bytes())
    if "raw_replayable_keys" not in summary:
        summary["raw_replayable_keys"] = list(summary.get("replayable_keys", []))
    if "replay_path_history" not in summary:
        summary["replay_path_history"] = []
    if "action_change_checkpoints" not in summary:
        summary["action_change_checkpoints"] = _compute_action_change_checkpoints(summary)
    return summary


def _compute_action_change_checkpoints(summary: dict) -> list[dict]:
    keys: list[str] = summary.get("replayable_keys", [])
    screenshots_dir = Path(summary.get("screenshots_dir", ""))
    screenshots = sorted(screenshots_dir.glob("*.jpg")) if screenshots_dir.is_dir() else []
    checkpoints: list[dict] = []
    total_keys = len(keys)
    if total_keys < 2:
        return checkpoints

    for idx in range(total_keys - 1):
        current_key = keys[idx]
        next_key = keys[idx + 1]
        if current_key == next_key:
            continue

        shot_index = 0
        expected_path = ""
        expected_hash = ""
        if screenshots:
            # Heuristic: map executed key progress to sampled screenshots.
            shot_index = round(((idx + 1) / total_keys) * (len(screenshots) - 1))
            shot_index = max(0, min(shot_index, len(screenshots) - 1))
            expected_path = str(screenshots[shot_index])
            with contextlib.suppress(Exception):
                expected_hash = compute_image_ahash(screenshots[shot_index].read_bytes())

        checkpoints.append(
            {
                "after_step": idx + 1,
                "segment_key": current_key,
                "next_key": next_key,
                "expected_screenshot_path": expected_path,
                "expected_screenshot_hash": expected_hash,
                "expected_screenshot_index": shot_index if screenshots else None,
            }
        )
    return checkpoints


def _write_recording_summary(session_id: str, summary: dict) -> Path:
    summary_path = REPRO_SESSION_DIR / session_id / "summary.json"
    summary["action_change_checkpoints"] = _compute_action_change_checkpoints(summary)
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary_path


async def _check_replay_start_state(session_id: str, screenshot_hash_threshold: int = 8) -> tuple[dict, bytes | None]:
    await adb.ensure_device()
    summary = _load_recording_summary(session_id)

    current_activity = await _get_resumed_activity_line()
    current_focus = await _get_focus_window_line()
    current_png = None
    current_hash = ""
    with contextlib.suppress(Exception):
        current_png = await adb.run_raw("exec-out", "screencap", "-p")
        if current_png and current_png[:4] == b"\x89PNG":
            current_hash = compute_image_ahash(compress_screenshot(current_png))

    start_activity = summary.get("start_activity", "")
    start_focus = summary.get("start_focus", "")
    start_hash = summary.get("start_reference_hash", "")

    activity_match = (not start_activity) or (current_activity == start_activity)
    focus_match = (not start_focus) or (current_focus == start_focus)
    hash_distance = None
    image_match = True
    if start_hash and current_hash:
        hash_distance = hamming_distance_hex(start_hash, current_hash)
        image_match = hash_distance <= screenshot_hash_threshold

    return (
        {
            "session_id": session_id,
            "start_activity": start_activity,
            "start_focus": start_focus,
            "start_reference_path": summary.get("start_reference_path", ""),
            "start_reference_hash": start_hash,
            "current_activity": current_activity,
            "current_focus": current_focus,
            "current_hash": current_hash,
            "hash_distance": hash_distance,
            "activity_match": activity_match,
            "focus_match": focus_match,
            "image_match": image_match,
            "is_match": activity_match and focus_match and image_match,
            "screenshot_hash_threshold": screenshot_hash_threshold,
        },
        current_png,
    )


def _parse_recorded_keyevents(raw_text: str) -> list[dict]:
    parsed: list[dict] = []
    for line in raw_text.splitlines():
        m = GETEVENT_KEY_RE.search(line)
        if not m:
            continue
        key_name = m.group("key")
        state = m.group("state")
        if state != "DOWN":
            continue
        android_key = LINUX_KEY_TO_ANDROID.get(key_name)
        parsed.append(
            {
                "timestamp": m.group("ts"),
                "device": m.group("device"),
                "linux_key": key_name,
                "state": state,
                "android_key": android_key,
                "replayable": bool(android_key),
            }
        )
    return parsed


async def _stop_repro_session(session_id: str) -> dict:
    session = (
        repro_sessions.get(session_id)
        or _load_session_from_disk(session_id)
        or _rebuild_session_from_dir(session_id)
    )
    if not session:
        raise RuntimeError(f"Recording session not found: {session_id}")
    if session.get("stopped"):
        return session

    for proc_key in ("logcat_proc", "getevent_proc", "screenshot_proc"):
        proc = session.get(proc_key)
        if proc and proc.returncode is None:
            proc.terminate()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            if proc.returncode is None:
                proc.kill()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)

    for pid_key in ("logcat_pid", "keyevents_pid", "screenshots_pid"):
        pid = session.get(pid_key)
        if pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), 15)

    if session.get("recovered_from_dir"):
        runtime_pids = _find_runtime_recorder_pids(session.get("device_serial"))
        for pid_group in runtime_pids.values():
            for pid in pid_group:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 15)

    for file_key in ("logcat_file", "keyevent_file", "screenshot_log_file"):
        f = session.get(file_key)
        if f and not f.closed:
            f.flush()
            f.close()

    raw_keyevents = ""
    if session["keyevent_path"].exists():
        raw_keyevents = session["keyevent_path"].read_text(errors="replace")
    parsed_keyevents = _parse_recorded_keyevents(raw_keyevents)
    replayable_keys = [e["android_key"] for e in parsed_keyevents if e["replayable"]]

    start_reference_path = session.get("start_reference_path")
    start_reference_hash = session.get("start_reference_hash", "")
    if not start_reference_hash and start_reference_path and Path(start_reference_path).exists():
        with contextlib.suppress(Exception):
            start_reference_hash = compute_image_ahash(Path(start_reference_path).read_bytes())
            session["start_reference_hash"] = start_reference_hash

    summary = {
        "session_id": session_id,
        "started_at": session["started_at"],
        "stopped_at": datetime.now().isoformat(timespec="seconds"),
        "device_serial": session["device_serial"],
        "device_type": session.get("device_type", ""),
        "logcat_path": str(session["logcat_path"]),
        "keyevent_path": str(session["keyevent_path"]),
        "screenshots_dir": str(session["screenshots_dir"]),
        "screenshot_count": len(list(session["screenshots_dir"].glob("*.jpg"))),
        "screenshot_interval_sec": REPRO_SCREENSHOT_INTERVAL_SEC,
        "parsed_keyevents": parsed_keyevents,
        "raw_replayable_keys": replayable_keys,
        "replayable_keys": replayable_keys,
        "replay_path_history": [],
        "capture_logcat": session["capture_logcat"],
        "capture_keyevents": session["capture_keyevents"],
        "start_activity": session.get("start_activity", ""),
        "start_focus": session.get("start_focus", ""),
        "start_reference_path": str(start_reference_path) if start_reference_path else "",
        "start_reference_hash": start_reference_hash,
    }
    _write_recording_summary(session_id, summary)
    session["summary"] = summary
    session["stopped"] = True
    _write_session_meta(session)
    return session


# -- Core tools -------------------------------------------------------------


@mcp.tool()
async def navigate(keys: list[str], screenshot_after: bool = True, delay_ms: int = 300) -> list:
    """Execute a sequence of key events in one call, optionally take a screenshot after.
    This is much faster than calling key_event multiple times.
    Example: navigate(keys=["right", "right", "center"]) — moves right twice then confirms.
    Supports all key aliases: up/down/left/right/center/ok/back/home/enter/etc."""
    await adb.ensure_device()
    for i, key in enumerate(keys):
        code = KEY_ALIASES.get(key.lower(), key)
        await adb.shell(f"input keyevent {code}")
        if i < len(keys) - 1 and delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000)

    # Auto-detect and dismiss ANR/Crash dialogs
    recovery = await adb.check_and_recover()

    result_parts: list = [
        TextContent(type="text", text=f"Executed {len(keys)} keys: {' → '.join(keys)}")
    ]
    if recovery:
        result_parts.append(TextContent(type="text", text=f"⚠️ System dialog detected and dismissed: {recovery}"))
    if screenshot_after:
        await asyncio.sleep(delay_ms / 1000)  # wait for UI to settle
        png_data = await adb.run_raw("exec-out", "screencap", "-p")
        if png_data and png_data[:4] == b"\x89PNG":
            jpeg_data = compress_screenshot(png_data)
            result_parts.append(Image(data=jpeg_data, format="jpeg"))
    return result_parts


@mcp.tool()
async def screenshot() -> list:
    """Take a screenshot of the Android device screen. Returns compressed JPEG image."""
    await adb.ensure_device()
    info = await adb.detect_device()
    png_data = await adb.run_raw("exec-out", "screencap", "-p")
    if not png_data or png_data[:4] != b"\x89PNG":
        raise RuntimeError("screencap did not return valid PNG data")
    jpeg_data = compress_screenshot(png_data)
    size = await adb.get_screen_size()
    device_hint = f" Device: {info['brand']} {info['model']} ({info['device_type']})"
    nav_hint = ""
    if adb.is_tv:
        nav_hint = " [TV device — use key_event with up/down/left/right/center/back for navigation, NOT tap]"
    return [
        Image(data=jpeg_data, format="jpeg"),
        TextContent(
            type="text",
            text=f"Screenshot captured. Screen: {size[0]}x{size[1]}. Compressed: {len(png_data)//1024}KB→{len(jpeg_data)//1024}KB.{device_hint}{nav_hint}",
        ),
    ]


@mcp.tool()
async def video_agent_status() -> str:
    """Read local HDMI/UVC video capture agent status from /health."""
    status = _video_agent_fetch_json("/health", timeout=3.0)
    lines = [
        f"Video agent: {VIDEO_AGENT_DEFAULT_BASE_URL}",
        f"opened: {status.get('opened')}",
        f"backend: {status.get('backend')}",
        f"device_name: {status.get('device_name')}",
        f"device_index: {status.get('device_index')}",
        f"frame_count: {status.get('frame_count')}",
        f"latest_timestamp: {status.get('latest_timestamp')}",
        f"latest_shape: {status.get('latest_shape')}",
        f"has_frame: {status.get('has_frame')}",
        f"last_error: {status.get('last_error')}",
    ]
    return "\n".join(lines)


@mcp.tool()
async def video_agent_frame() -> list:
    """Fetch latest JPEG frame from local HDMI/UVC video capture agent."""
    jpeg_data = _video_agent_fetch_jpeg("/frame.jpg", timeout=5.0)
    status = _video_agent_fetch_json("/health", timeout=3.0)
    text = (
        f"Video frame captured from agent {VIDEO_AGENT_DEFAULT_BASE_URL}. "
        f"device={status.get('device_name')} index={status.get('device_index')} "
        f"shape={status.get('latest_shape')} ts={status.get('latest_timestamp')} "
        f"frames={status.get('frame_count')}"
    )
    return [Image(data=jpeg_data, format="jpeg"), TextContent(type="text", text=text)]


@mcp.tool()
async def video_agent_wait_change(timeout_sec: int = 5, interval_ms: int = 300, hamming_threshold: int = 6) -> list:
    """Poll local video agent until the HDMI/UVC frame changes enough, then return the new frame."""
    start_frame = _video_agent_fetch_jpeg("/frame.jpg", timeout=5.0)
    start_hash = compute_image_ahash(start_frame)
    deadline = asyncio.get_running_loop().time() + timeout_sec

    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(max(0.05, interval_ms / 1000))
        current_frame = _video_agent_fetch_jpeg("/frame.jpg", timeout=5.0)
        current_hash = compute_image_ahash(current_frame)
        distance = hamming_distance_hex(start_hash, current_hash)
        if distance >= hamming_threshold:
            status = _video_agent_fetch_json("/health", timeout=3.0)
            text = (
                f"Video change detected. hamming={distance} "
                f"threshold={hamming_threshold} ts={status.get('latest_timestamp')} "
                f"shape={status.get('latest_shape')}"
            )
            return [Image(data=current_frame, format="jpeg"), TextContent(type="text", text=text)]

    status = _video_agent_fetch_json("/health", timeout=3.0)
    text = (
        f"No significant video change within {timeout_sec}s. "
        f"Returning latest frame. ts={status.get('latest_timestamp')} "
        f"shape={status.get('latest_shape')}"
    )
    latest_frame = _video_agent_fetch_jpeg("/frame.jpg", timeout=5.0)
    return [Image(data=latest_frame, format="jpeg"), TextContent(type="text", text=text)]


@mcp.tool()
async def tap(x: int, y: int) -> str:
    """Tap on screen at coordinates (x, y). Note: for TV devices, prefer key_event with dpad keys (up/down/left/right/center)."""
    await adb.ensure_device()
    await adb.detect_device()
    await adb.shell(f"input tap {x} {y}")
    warning = ""
    if adb.is_tv:
        warning = " WARNING: This is a TV device, tap may not work. Use key_event(up/down/left/right/center/back) instead."
    return f"Tapped ({x}, {y}){warning}"


@mcp.tool()
async def swipe(
    x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300
) -> str:
    """Swipe from (x1,y1) to (x2,y2) over duration_ms milliseconds."""
    await adb.ensure_device()
    await adb.shell(f"input swipe {x1} {y1} {x2} {y2} {duration_ms}")
    return f"Swiped ({x1},{y1}) -> ({x2},{y2}) in {duration_ms}ms"


@mcp.tool()
async def input_text(text: str) -> str:
    """Type text on the Android device. Handles special characters."""
    await adb.ensure_device()
    # adb input text cannot handle spaces and many special chars.
    # Strategy: split on spaces, send words with `input text`, spaces with keyevent.
    if not text:
        return "Empty text, nothing to input"

    # Characters that adb input text can't handle — send via keyevent
    SPECIAL = set(" &|<>(){}$`\"'\\;#*?~")

    parts: list[str] = []
    buf = []
    for ch in text:
        if ch in SPECIAL:
            if buf:
                parts.append(("text", "".join(buf)))
                buf = []
            if ch == " ":
                parts.append(("key", "62"))  # KEYCODE_SPACE
            else:
                # Use input text with escaped char
                parts.append(("escaped", ch))
        else:
            buf.append(ch)
    if buf:
        parts.append(("text", "".join(buf)))

    for kind, value in parts:
        if kind == "text":
            await adb.shell(f"input text '{value}'")
        elif kind == "key":
            await adb.shell(f"input keyevent {value}")
        elif kind == "escaped":
            # Try broadcast-based input for special chars
            # Fallback: use input text with shell escaping
            escaped = value.replace("'", "'\\''")
            await adb.shell(f"input text '{escaped}'")

    return f"Typed: {text}"


@mcp.tool()
async def key_event(key: str) -> str:
    """Send a key event. Supports aliases: home, back, enter, delete, power, volume_up, volume_down, tab, space, menu, app_switch, escape, etc. Or use numeric keycode directly."""
    await adb.ensure_device()
    code = KEY_ALIASES.get(key.lower(), key)
    await adb.shell(f"input keyevent {code}")
    return f"Key event sent: {key} (code={code})"


@mcp.tool()
async def start_repro_recording(
    session_name: str = "",
    logcat_filter: str = "",
    capture_keyevents: bool = True,
    clear_logcat: bool = False,
) -> str:
    """Start a background reproduction recording session.
    Captures logcat continuously, and optionally records hardware key events via getevent.
    Intended for user-driven repro where the user operates the device and later says '已完成'."""
    global active_repro_session_id

    await adb.ensure_device()
    info = await adb.detect_device()

    if active_repro_session_id:
        active = repro_sessions.get(active_repro_session_id)
        if active and not active.get("stopped"):
            raise RuntimeError(f"Another recording session is already active: {active_repro_session_id}")

    disk_sessions = _find_disk_sessions()
    active_disk_sessions = [
        s for s in disk_sessions
        if not s.get("stopped")
        and (
            _pid_is_alive(s.get("logcat_pid"))
            or _pid_is_alive(s.get("keyevents_pid"))
            or _pid_is_alive(s.get("screenshots_pid"))
            or s.get("recovered_from_dir")
        )
    ]
    if active_disk_sessions:
        raise RuntimeError(
            "Another recording session is still running on disk: "
            + ", ".join(s["session_id"] for s in active_disk_sessions)
            + ". Stop it before starting a new one."
        )

    _clear_repro_cache()
    repro_sessions.clear()
    active_repro_session_id = None

    session_id = _make_session_id()
    if session_name:
        safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", session_name).strip("_")
        if safe_name:
            session_id = f"{session_id}_{safe_name}"
    session_dir = REPRO_SESSION_DIR / session_id
    session_dir.mkdir(parents=True, exist_ok=False)
    screenshots_dir = session_dir / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    logcat_path = session_dir / "logcat.txt"
    keyevent_path = session_dir / "keyevents.txt"
    summary_path = session_dir / "summary.json"
    screenshot_log_path = session_dir / "screenshots.log"
    start_reference_path = session_dir / "start_reference.jpg"

    start_activity = await _get_resumed_activity_line()
    start_focus = await _get_focus_window_line()
    start_reference_hash = ""
    with contextlib.suppress(Exception):
        png_data = await adb.run_raw("exec-out", "screencap", "-p")
        if png_data and png_data[:4] == b"\x89PNG":
            jpeg_data = compress_screenshot(png_data)
            start_reference_path.write_bytes(jpeg_data)
            start_reference_hash = compute_image_ahash(jpeg_data)

    if clear_logcat:
        await adb.run("logcat", "-c")

    repro_sessions[session_id] = {
        "session_id": session_id,
        "session_dir": session_dir,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "device_serial": adb.device_serial,
        "device_type": info["device_type"],
        "capture_logcat": True,
        "capture_keyevents": capture_keyevents,
        "logcat_filter": logcat_filter,
        "logcat_proc": None,
        "getevent_proc": None,
        "screenshot_proc": None,
        "logcat_pid": None,
        "keyevents_pid": None,
        "screenshots_pid": None,
        "logcat_file": None,
        "keyevent_file": None,
        "logcat_path": logcat_path,
        "keyevent_path": keyevent_path,
        "screenshots_dir": screenshots_dir,
        "summary_path": summary_path,
        "screenshot_log_path": screenshot_log_path,
        "start_activity": start_activity,
        "start_focus": start_focus,
        "start_reference_path": start_reference_path if start_reference_path.exists() else None,
        "start_reference_hash": start_reference_hash,
        "stopped": False,
    }
    _write_session_meta(repro_sessions[session_id])

    logcat_file = logcat_path.open("wb")
    logcat_cmd = [ADB_PATH]
    if adb.device_serial:
        logcat_cmd += ["-s", adb.device_serial]
    logcat_shell = "logcat -v threadtime"
    if logcat_filter:
        logcat_shell += f" {logcat_filter}"
    logcat_cmd += ["shell", logcat_shell]
    logcat_proc = await asyncio.create_subprocess_exec(
        *logcat_cmd,
        stdout=logcat_file,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )

    keyevent_proc = None
    keyevent_file = None
    if capture_keyevents:
        keyevent_file = keyevent_path.open("wb")
        getevent_cmd = [ADB_PATH]
        if adb.device_serial:
            getevent_cmd += ["-s", adb.device_serial]
        getevent_cmd += ["shell", "getevent -ltl"]
        keyevent_proc = await asyncio.create_subprocess_exec(
            *getevent_cmd,
            stdout=keyevent_file,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    screenshot_cmd = [
        sys.executable,
        str(REPRO_SCREENSHOT_RECORDER),
        adb.device_serial or "",
        str(screenshots_dir),
        str(REPRO_SCREENSHOT_INTERVAL_SEC),
    ]
    screenshot_log_file = screenshot_log_path.open("ab")
    screenshot_proc = await asyncio.create_subprocess_exec(
        *screenshot_cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=screenshot_log_file,
        start_new_session=True,
    )

    repro_sessions[session_id].update({
        "logcat_proc": logcat_proc,
        "getevent_proc": keyevent_proc,
        "screenshot_proc": screenshot_proc,
        "logcat_pid": logcat_proc.pid,
        "keyevents_pid": keyevent_proc.pid if keyevent_proc else None,
        "screenshots_pid": screenshot_proc.pid,
        "logcat_file": logcat_file,
        "keyevent_file": keyevent_file,
        "screenshot_log_file": screenshot_log_file,
    })
    _write_session_meta(repro_sessions[session_id])
    active_repro_session_id = session_id

    capture_desc = "logcat + keyevents" if capture_keyevents else "logcat only"
    return (
        f"Started repro recording: {session_id}\n"
        f"Capture: {capture_desc} + screenshots\n"
        f"Device: {info['brand']} {info['model']} ({info['device_type']})\n"
        f"Directory: {session_dir}\n"
        f"Screenshots: every {REPRO_SCREENSHOT_INTERVAL_SEC:.1f}s -> {screenshots_dir}\n"
        f"Tell the user to reproduce now. When they say '已完成', call stop_repro_recording."
    )


@mcp.tool()
async def stop_repro_recording(session_id: str = "") -> str:
    """Stop the active reproduction recording session and parse replayable key events."""
    global active_repro_session_id

    target = session_id or active_repro_session_id
    disk_sessions = _find_disk_sessions()
    active_disk_sessions = [s for s in disk_sessions if not s.get("stopped")]
    if not target:
        if len(active_disk_sessions) == 1:
            target = active_disk_sessions[0]["session_id"]
        else:
            candidates = sorted(p.name for p in REPRO_SESSION_DIR.iterdir() if p.is_dir())
            if len(candidates) == 1:
                target = candidates[0]
            else:
                raise RuntimeError("No active recording session")
    elif (
        target not in repro_sessions
        and not (REPRO_SESSION_DIR / target / "session.json").exists()
        and not (REPRO_SESSION_DIR / target).is_dir()
        and len(active_disk_sessions) == 1
    ):
        target = active_disk_sessions[0]["session_id"]

    session = await _stop_repro_session(target)
    summary = session["summary"]
    replayable = summary["replayable_keys"]
    parsed_count = len(summary["parsed_keyevents"])
    preview = " → ".join(replayable[:20]) if replayable else "none"

    if active_repro_session_id == target:
        active_repro_session_id = None

    return (
        f"Stopped repro recording: {target}\n"
        f"Parsed key-down events: {parsed_count}\n"
        f"Replayable key sequence length: {len(replayable)}\n"
        f"Replay preview: {preview}\n"
        f"Screenshots captured: {summary['screenshot_count']}\n"
        f"screenshots: {summary['screenshots_dir']}\n"
        f"logcat: {summary['logcat_path']}\n"
        f"keyevents: {summary['keyevent_path']}\n"
        f"summary: {session['summary_path']}"
    )


@mcp.tool()
async def check_replay_start_state(
    session_id: str,
    screenshot_hash_threshold: int = 8,
) -> list:
    """Compare the current device state against a recorded session's start state.
    Use this before replay so the AI can decide how to recover back to the recorded start."""
    check, current_png = await _check_replay_start_state(session_id, screenshot_hash_threshold)
    lines = [
        f"Replay start check for {session_id}",
        f"is_match: {check['is_match']}",
        f"activity_match: {check['activity_match']}",
        f"focus_match: {check['focus_match']}",
        f"image_match: {check['image_match']}",
        f"current_activity: {check['current_activity'] or 'unknown'}",
        f"expected_activity: {check['start_activity'] or 'unknown'}",
        f"current_focus: {check['current_focus'] or 'unknown'}",
        f"expected_focus: {check['start_focus'] or 'unknown'}",
        f"hash_distance: {check['hash_distance']}",
        f"threshold: {check['screenshot_hash_threshold']}",
        f"reference: {check['start_reference_path'] or 'missing'}",
    ]
    if not check["is_match"]:
        lines.append("Current state does not match the recorded start state. AI should realign before replay.")

    parts: list = [TextContent(type="text", text="\n".join(lines))]
    if current_png and current_png[:4] == b"\x89PNG":
        parts.append(Image(data=compress_screenshot(current_png), format="jpeg"))
    return parts


@mcp.tool()
async def check_replay_checkpoint(
    session_id: str,
    after_step: int,
    screenshot_hash_threshold: int = 10,
) -> list:
    """Check whether the current state matches the expected checkpoint state after a replay step boundary."""
    await adb.ensure_device()
    summary = _load_recording_summary(session_id)
    checkpoints = {cp["after_step"]: cp for cp in summary.get("action_change_checkpoints", [])}
    checkpoint = checkpoints.get(after_step)
    if not checkpoint:
        return [TextContent(type="text", text=f"No checkpoint found for session {session_id} after step {after_step}")]

    current_png = None
    current_hash = ""
    with contextlib.suppress(Exception):
        current_png = await adb.run_raw("exec-out", "screencap", "-p")
        if current_png and current_png[:4] == b"\x89PNG":
            current_hash = compute_image_ahash(compress_screenshot(current_png))

    expected_hash = checkpoint.get("expected_screenshot_hash", "")
    hash_distance = None
    image_match = True
    if expected_hash and current_hash:
        hash_distance = hamming_distance_hex(expected_hash, current_hash)
        image_match = hash_distance <= screenshot_hash_threshold

    lines = [
        f"Replay checkpoint check for {session_id}",
        f"after_step: {after_step}",
        f"segment_key: {checkpoint.get('segment_key')}",
        f"next_key: {checkpoint.get('next_key')}",
        f"image_match: {image_match}",
        f"hash_distance: {hash_distance}",
        f"threshold: {screenshot_hash_threshold}",
        f"expected_reference: {checkpoint.get('expected_screenshot_path') or 'missing'}",
    ]
    if not image_match:
        lines.append("Checkpoint mismatch. AI should correct the path before continuing with the next action.")

    parts: list = [TextContent(type="text", text="\n".join(lines))]
    if current_png and current_png[:4] == b"\x89PNG":
        parts.append(Image(data=compress_screenshot(current_png), format="jpeg"))
    return parts


@mcp.tool()
async def replace_replay_path(
    session_id: str,
    new_keys: list[str],
    replace_from_step: int = 0,
    note: str = "",
) -> str:
    """Replace the canonical replay path from a given step onward.
    Use this when AI corrects a path after checkpoint mismatch; the old replay path is superseded."""
    if replace_from_step < 0:
        raise RuntimeError("replace_from_step must be >= 0")

    summary = _load_recording_summary(session_id)
    old_keys: list[str] = summary.get("replayable_keys", [])
    if replace_from_step > len(old_keys):
        raise RuntimeError(
            f"replace_from_step {replace_from_step} exceeds replayable key count {len(old_keys)}"
        )

    if "raw_replayable_keys" not in summary:
        summary["raw_replayable_keys"] = list(old_keys)
    if "replay_path_history" not in summary:
        summary["replay_path_history"] = []

    new_canonical_keys = old_keys[:replace_from_step] + list(new_keys)
    history_entry = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "replace_from_step": replace_from_step,
        "old_tail": old_keys[replace_from_step:],
        "new_tail": list(new_keys),
        "note": note,
    }
    summary["replay_path_history"].append(history_entry)
    summary["replayable_keys"] = new_canonical_keys
    summary["canonical_path_updated_at"] = history_entry["timestamp"]
    summary["canonical_path_note"] = note
    summary_path = _write_recording_summary(session_id, summary)

    return (
        f"Replaced canonical replay path for {session_id}\n"
        f"replace_from_step: {replace_from_step}\n"
        f"old_tail_length: {len(history_entry['old_tail'])}\n"
        f"new_tail_length: {len(new_keys)}\n"
        f"new_replayable_key_count: {len(new_canonical_keys)}\n"
        f"summary: {summary_path}"
    )


@mcp.tool()
async def replay_recorded_keyevents(
    session_id: str,
    delay_ms: int = 300,
    screenshot_after: bool = True,
    require_start_match: bool = True,
    screenshot_hash_threshold: int = 8,
    checkpoint_hash_threshold: int = 10,
    start_index: int = 0,
    stop_on_checkpoint_mismatch: bool = True,
) -> list:
    """Replay the parsed hardware key events from a recorded repro session.
    Only replayable EV_KEY DOWN events with known Android key mappings are used."""
    await adb.ensure_device()
    summary = _load_recording_summary(session_id)
    keys: list[str] = summary.get("replayable_keys", [])
    if not keys:
        return [TextContent(type="text", text=f"No replayable key events found in session {session_id}")]
    if start_index < 0 or start_index >= len(keys):
        return [TextContent(type="text", text=f"Invalid start_index {start_index}. Replayable key count: {len(keys)}")]

    checkpoints_by_step = {
        cp["after_step"]: cp for cp in summary.get("action_change_checkpoints", [])
    }

    if require_start_match and start_index == 0:
        check, current_png = await _check_replay_start_state(session_id, screenshot_hash_threshold)
        if not check["is_match"]:
            reasons = []
            if not check["activity_match"]:
                reasons.append(
                    f"activity mismatch: current={check['current_activity']} expected={check['start_activity']}"
                )
            if not check["focus_match"]:
                reasons.append(
                    f"focus mismatch: current={check['current_focus']} expected={check['start_focus']}"
                )
            if not check["image_match"]:
                reasons.append(
                    f"screenshot mismatch: hamming_distance={check['hash_distance']} threshold={screenshot_hash_threshold}"
                )
            if check["start_reference_path"]:
                reasons.append(f"reference={check['start_reference_path']}")
            parts = [
                TextContent(
                    type="text",
                    text=(
                        f"Replay aborted for {session_id}. Current start state does not match the recorded start state.\n"
                        + "\n".join(reasons) +
                        "\nUse check_replay_start_state and let the AI realign the device to the recorded start before replay."
                    ),
                ),
            ]
            if current_png and current_png[:4] == b"\x89PNG":
                parts.append(Image(data=compress_screenshot(current_png), format="jpeg"))
            return parts

    executed_keys: list[str] = []
    last_completed_step = start_index
    for relative_idx, key in enumerate(keys[start_index:], start=start_index):
        code = KEY_ALIASES.get(key.lower(), key)
        await adb.shell(f"input keyevent {code}")
        executed_keys.append(key)
        last_completed_step = relative_idx + 1

        checkpoint = checkpoints_by_step.get(last_completed_step)
        if checkpoint and stop_on_checkpoint_mismatch:
            current_png = None
            current_hash = ""
            with contextlib.suppress(Exception):
                current_png = await adb.run_raw("exec-out", "screencap", "-p")
                if current_png and current_png[:4] == b"\x89PNG":
                    current_hash = compute_image_ahash(compress_screenshot(current_png))
            expected_hash = checkpoint.get("expected_screenshot_hash", "")
            hash_distance = None
            image_match = True
            if expected_hash and current_hash:
                hash_distance = hamming_distance_hex(expected_hash, current_hash)
                image_match = hash_distance <= checkpoint_hash_threshold
            if not image_match:
                parts: list = [
                    TextContent(
                        type="text",
                        text=(
                            f"Replay paused at checkpoint after step {last_completed_step} for {session_id}.\n"
                            f"segment_key={checkpoint.get('segment_key')} next_key={checkpoint.get('next_key')}\n"
                            f"checkpoint mismatch: hamming_distance={hash_distance} threshold={checkpoint_hash_threshold}\n"
                            f"expected_reference={checkpoint.get('expected_screenshot_path')}\n"
                            f"AI should correct the device state, then resume replay with start_index={last_completed_step}."
                        ),
                    )
                ]
                if current_png and current_png[:4] == b"\x89PNG":
                    parts.append(Image(data=compress_screenshot(current_png), format="jpeg"))
                return parts

        if relative_idx < len(keys) - 1 and delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000)

    recovery = await adb.check_and_recover()
    parts: list = [
        TextContent(
            type="text",
            text=(
                f"Replayed {len(executed_keys)} recorded key events from {session_id} "
                f"(start_index={start_index}): {' → '.join(executed_keys[:40])}"
            ),
        )
    ]
    if recovery:
        parts.append(TextContent(type="text", text=f"⚠️ System dialog detected and dismissed: {recovery}"))
    if screenshot_after:
        await asyncio.sleep(delay_ms / 1000 if delay_ms > 0 else 0.5)
        png_data = await adb.run_raw("exec-out", "screencap", "-p")
        if png_data and png_data[:4] == b"\x89PNG":
            parts.append(Image(data=compress_screenshot(png_data), format="jpeg"))
    return parts


# -- Auxiliary tools --------------------------------------------------------


@mcp.tool()
async def get_device_info() -> str:
    """Detect device type (tv/phone/tablet/automotive) and return basic device info (brand, model, Android version). For TV devices, touch input is unavailable — use key_event with dpad keys instead."""
    info = await adb.detect_device()
    lines = [f"{k}: {v}" for k, v in info.items()]
    if adb.is_tv:
        lines.append("navigation: use key_event(up/down/left/right/center/ok/back) — do NOT use tap/swipe")
    else:
        lines.append("navigation: tap/swipe supported")
    return "\n".join(lines)


@mcp.tool()
async def get_screen_size() -> str:
    """Get the device screen resolution."""
    size = await adb.get_screen_size()
    return f"{size[0]}x{size[1]}"


@mcp.tool()
async def get_current_activity() -> str:
    """Get the currently focused Activity (package/activity name)."""
    await adb.ensure_device()
    output = await adb.shell("dumpsys activity activities | grep mResumedActivity || true")
    if not output:
        output = await adb.shell("dumpsys window | grep mCurrentFocus || true")
    return output or "Could not determine current activity"


@mcp.tool()
async def adb_shell(command: str) -> str:
    """Run an arbitrary adb shell command. Returns stdout."""
    await adb.ensure_device()
    return await adb.shell(command)


@mcp.tool()
async def install_apk(path: str) -> str:
    """Install an APK file on the device."""
    await adb.ensure_device()
    return await adb.run("install", "-r", path)


@mcp.tool()
async def logcat(filter: str = "", lines: int = 50) -> str:
    """Read device logcat. Optionally filter by tag (e.g. 'MyApp:V *:S'). Returns last N lines."""
    await adb.ensure_device()
    cmd = f"logcat -d -t {lines}"
    if filter:
        cmd += f" {filter}"
    return await adb.shell(cmd)


# -- Debug & verification tools ---------------------------------------------


@mcp.tool()
async def dump_ui() -> str:
    """Dump the current UI hierarchy (uiautomator). Returns XML with all visible elements, their text, bounds, focused state, and clickable properties. Essential for understanding screen layout and finding elements to interact with. For TV devices, look for 'focused=true' to find the currently selected element."""
    await adb.ensure_device()
    dump_path = "/sdcard/mcp_uidump.xml"
    await adb.shell(f"uiautomator dump {dump_path}")
    try:
        output = await adb.shell(f"cat {dump_path}")
    finally:
        await adb.shell(f"rm -f {dump_path}")
    if not output or "<hierarchy" not in output:
        raise RuntimeError(f"uiautomator dump failed: {output}")
    return output


@mcp.tool()
async def start_app(package: str, activity: str = "") -> str:
    """Start an app or activity. If only package is given, launches the default activity (monkey launcher). If activity is given, launches that specific activity (e.g. package='com.example', activity='.MainActivity')."""
    await adb.ensure_device()
    if activity:
        component = f"{package}/{activity}"
        result = await adb.shell(f"am start -n {component}")
    else:
        result = await adb.shell(
            f"monkey -p {package} -c android.intent.category.LAUNCHER 1"
        )
    return result


@mcp.tool()
async def force_stop(package: str) -> str:
    """Force stop an app. Useful for restarting an app to reproduce issues."""
    await adb.ensure_device()
    await adb.shell(f"am force-stop {package}")
    return f"Force stopped: {package}"


@mcp.tool()
async def push_file(local_path: str, device_path: str) -> str:
    """Push a local file to the Android device."""
    await adb.ensure_device()
    return await adb.run("push", local_path, device_path)


@mcp.tool()
async def pull_file(device_path: str, local_path: str) -> str:
    """Pull a file from the Android device to local machine."""
    await adb.ensure_device()
    return await adb.run("pull", device_path, local_path)


@mcp.tool()
async def get_package_info(package: str) -> str:
    """Get app info: version, install path, permissions, etc."""
    await adb.ensure_device()
    output = await adb.shell(f"dumpsys package {package} | head -80")
    if not output or "Unable to find" in output:
        return f"Package not found: {package}"
    return output


@mcp.tool()
async def wait_screen_change(timeout_sec: int = 5) -> str:
    """Wait until the screen content changes (by comparing screenshots), then return. Useful after an action to wait for UI to settle before taking a screenshot. Returns whether a change was detected within the timeout."""
    await adb.ensure_device()
    import hashlib

    def _hash(data: bytes) -> str:
        return hashlib.md5(data).hexdigest()

    initial = await adb.run_raw("exec-out", "screencap", "-p")
    initial_hash = _hash(initial)

    elapsed = 0.0
    interval = 0.5
    while elapsed < timeout_sec:
        await asyncio.sleep(interval)
        elapsed += interval
        current = await adb.run_raw("exec-out", "screencap", "-p")
        if _hash(current) != initial_hash:
            return f"Screen changed after {elapsed:.1f}s"

    return f"No screen change detected within {timeout_sec}s"


@mcp.tool()
async def broadcast(action: str, extras: str = "") -> str:
    """Send an Android broadcast. action is the intent action (e.g. 'com.example.MY_ACTION'). extras is optional extra flags (e.g. '--es key value --ei num 42')."""
    await adb.ensure_device()
    cmd = f"am broadcast -a {action}"
    if extras:
        cmd += f" {extras}"
    return await adb.shell(cmd)


# -- Health check & recovery ------------------------------------------------


@mcp.tool()
async def check_health(auto_dismiss: bool = True) -> str:
    """Check for ANR/Crash system dialogs on device. If auto_dismiss=True (default),
    automatically dismiss any detected dialogs. Useful before/after navigation
    to ensure clean state. Returns detected dialog info or 'healthy'."""
    await adb.ensure_device()
    dialog = await adb.detect_system_dialog()
    if not dialog:
        return "✅ Healthy — no system dialogs detected"

    info = f"⚠️ Detected: {dialog['type'].upper()} dialog (indicator: {dialog['indicator']}"
    if dialog.get("package"):
        info += f", package: {dialog['package']}"
    info += ")"

    if auto_dismiss:
        recovery = await adb.dismiss_dialog()
        info += f"\n→ Auto-dismissed: {recovery}"
        # Check if more dialogs stacked
        second = await adb.detect_system_dialog()
        if second:
            info += f"\n⚠️ Additional dialog found: {second['type']}"
            await adb.dismiss_dialog()
            info += " → dismissed"

    return info


# -- Navigation graph tools -------------------------------------------------

import nav_graph


@mcp.tool()
async def nav_find_path(package: str, from_screen: str, to_screen: str) -> str:
    """Find shortest navigation path between two screens using Dijkstra algorithm.
    Searches the pre-built nav map in nav_maps/<package>.json.
    Supports fuzzy screen name matching (e.g. '音乐' matches 'home_music').
    Returns the key sequence and total key presses needed."""
    # Fuzzy match screen names
    resolved_from = nav_graph.fuzzy_find_screen(package, from_screen)
    resolved_to = nav_graph.fuzzy_find_screen(package, to_screen)
    if not resolved_from:
        return f"Screen '{from_screen}' not found in nav map for {package}"
    if not resolved_to:
        return f"Screen '{to_screen}' not found in nav map for {package}"

    result = nav_graph.find_shortest_path(package, resolved_from, resolved_to)
    if not result["found"]:
        return result.get("error", "No path found")

    lines = [
        f"Path: {' → '.join(result['path'])}",
        f"Keys: {' → '.join(result['keys'])}",
        f"Total presses: {result['total_presses']}",
    ]
    return "\n".join(lines)


@mcp.tool()
async def nav_execute(package: str, from_screen: str, to_screen: str, delay_ms: int = 200) -> list:
    """Find shortest path and execute it in one call. Combines pathfinding + navigation + screenshot.
    This is the fastest way to navigate between known screens."""
    resolved_from = nav_graph.fuzzy_find_screen(package, from_screen)
    resolved_to = nav_graph.fuzzy_find_screen(package, to_screen)
    if not resolved_from:
        return [TextContent(type="text", text=f"Screen '{from_screen}' not found in nav map")]
    if not resolved_to:
        return [TextContent(type="text", text=f"Screen '{to_screen}' not found in nav map")]

    result = nav_graph.find_shortest_path(package, resolved_from, resolved_to)
    if not result["found"]:
        return [TextContent(type="text", text=result.get("error", "No path found"))]

    keys = result["keys_expanded"]
    if not keys:
        return [TextContent(type="text", text=f"Already at {to_screen}")]

    # Execute navigation
    await adb.ensure_device()
    for i, key in enumerate(keys):
        code = KEY_ALIASES.get(key.lower(), key)
        await adb.shell(f"input keyevent {code}")
        if i < len(keys) - 1 and delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000)

    # Auto-detect and dismiss ANR/Crash dialogs
    recovery = await adb.check_and_recover()

    # Screenshot to verify
    await asyncio.sleep(0.5)
    png_data = await adb.run_raw("exec-out", "screencap", "-p")
    nav_info = f"Navigated: {' → '.join(result['path'])}\nKeys: {' → '.join(result['keys'])} ({result['total_presses']} presses)"
    if recovery:
        nav_info += f"\n⚠️ System dialog detected and dismissed: {recovery}"
    parts: list = [TextContent(type="text", text=nav_info)]
    if png_data and png_data[:4] == b"\x89PNG":
        jpeg_data = compress_screenshot(png_data)
        parts.append(Image(data=jpeg_data, format="jpeg"))
    return parts


@mcp.tool()
async def nav_locate() -> str:
    """Identify current screen position by matching the focused activity against nav maps.
    Returns matched screen_id(s) with confidence. Use this instead of guessing from screenshots.
    If multiple candidates found (same activity, different screens), use screenshot to disambiguate."""
    await adb.ensure_device()

    # Get current activity
    activity_output = await adb.shell("dumpsys activity activities | grep mResumedActivity || true")
    if not activity_output:
        activity_output = await adb.shell("dumpsys window | grep mCurrentFocus || true")

    if not activity_output:
        return "Cannot determine current activity"

    # Parse activity: typically "com.package/.ActivityName" or "com.package/com.package.ActivityName"
    # Extract from patterns like: mResumedActivity: ActivityRecord{xxx u0 com.pkg/.Act t123}
    activity = ""
    package = ""
    for part in activity_output.split():
        if "/" in part and "." in part:
            clean = part.strip("{}")
            if "/" in clean:
                package, act = clean.split("/", 1)
                activity = clean
                break

    if not activity:
        return f"Could not parse activity from: {activity_output}"

    # Try auto-locate across all nav maps
    candidates = nav_graph.locate_auto(activity)

    if not candidates:
        return (
            f"Current: {activity}\n"
            f"Package: {package}\n"
            f"No matching screen found in any nav map.\n"
            f"Available maps: {', '.join(nav_graph.list_packages()) or 'none'}"
        )

    lines = [f"Current activity: {activity}", f"Package: {package}", ""]
    if len(candidates) == 1:
        c = candidates[0]
        lines.append(f"✅ Matched: {c['screen_id']} ({c['name']}) [{c['match']}]")
    else:
        lines.append(f"Found {len(candidates)} candidates (use screenshot to disambiguate):")
        for c in candidates:
            lines.append(f"  - {c['screen_id']}: {c['name']} [{c['match']}]")

    return "\n".join(lines)


@mcp.tool()
async def nav_update_map(
    package: str,
    screen_id: str,
    name: str = "",
    activity: str = "",
    visual_hint: str = "",
    transitions_json: str = "",
) -> str:
    """Add or update a screen node in the navigation map.
    Validates structure and merges transitions (won't overwrite unrelated fields).

    transitions_json format (JSON string):
    {
      "target_screen_id": {"keys": ["left", "down*3", "center"], "verified": "2026-03-19T12:00:00", "notes": "optional"},
      ...
    }

    Examples:
    - Add a new screen: nav_update_map("com.pkg", "settings_main", name="Settings", activity="com.pkg/.SettingsActivity")
    - Add a transition: nav_update_map("com.pkg", "home_main", transitions_json='{"settings_main": {"keys": ["up", "center"]}}')
    - Update visual hint: nav_update_map("com.pkg", "home_main", visual_hint="Home page with top banner")
    """
    transitions = None
    if transitions_json:
        try:
            transitions = json.loads(transitions_json)
        except json.JSONDecodeError as e:
            return f"Invalid transitions_json: {e}"

    try:
        screen = nav_graph.upsert_screen(
            package=package,
            screen_id=screen_id,
            name=name or None,
            activity=activity or None,
            visual_hint=visual_hint or None,
            transitions=transitions,
        )
    except ValueError as e:
        return f"Validation error: {e}"

    trans_count = len(screen.get("transitions", {}))
    return f"✅ Screen '{screen_id}' saved ({trans_count} transitions). Map: nav_maps/{package}.json"


@mcp.tool()
async def nav_scan_linear(
    prep_keys: list[str] | None = None,
    direction: str = "down",
    max_steps: int = 30,
    step_delay_ms: int = 500,
    enter_key: str = "",
    back_key: str = "back",
    screenshots: bool = True,
) -> list:
    """Scan a linear list (sidebar, menu, tab bar) in one call. Like a robot vacuum mapping a room.

    Workflow:
    1. Execute prep_keys to reach the list start (e.g., ["left"] to open sidebar)
    2. Press `direction` key repeatedly (up to max_steps)
    3. At each position, capture a screenshot
    4. Detect end-of-list by screenshot similarity (same image = list stopped scrolling)
    5. Optionally press enter_key at each position to peek into the screen, then back_key to return

    Returns: text summary of all positions + a composite screenshot grid showing all positions.

    Args:
        prep_keys: Keys to execute before scanning (e.g., ["left"] to open sidebar). Default: none.
        direction: Key to press for each step ("down", "up", "right", "left"). Default: "down".
        max_steps: Maximum number of steps before stopping. Default: 30.
        step_delay_ms: Delay between steps in ms. Default: 500.
        enter_key: If set, press this key at each position to enter the screen (e.g., "center"),
                   take a screenshot of the entered screen, then press back_key to return.
                   Produces two screenshots per position: list view + entered screen.
        back_key: Key to return from entered screen. Default: "back".
        screenshots: Whether to return screenshots. Default: true.
    """
    await adb.ensure_device()

    # Execute preparation keys
    if prep_keys:
        for key in prep_keys:
            code = KEY_ALIASES.get(key.lower(), key)
            await adb.shell(f"input keyevent {code}")
            await asyncio.sleep(step_delay_ms / 1000)

    # Capture initial position
    positions: list[dict] = []
    prev_phash = None

    def pixel_diff_ratio(png1: bytes, png2: bytes) -> float:
        """Compare two screenshots by pixel difference ratio.
        Resizes to 64x64 to reduce noise from compression artifacts.
        Returns 0.0 (identical) to 1.0 (completely different)."""
        img1 = PILImage.open(io.BytesIO(png1)).resize((64, 64), PILImage.LANCZOS).convert("L")
        img2 = PILImage.open(io.BytesIO(png2)).resize((64, 64), PILImage.LANCZOS).convert("L")
        px1 = img1.get_flattened_data()
        px2 = img2.get_flattened_data()
        # Count pixels that differ by more than a threshold (ignore minor noise)
        PIXEL_THRESHOLD = 20  # ignore differences < 20/255
        diff_count = sum(1 for a, b in zip(px1, px2) if abs(a - b) > PIXEL_THRESHOLD)
        return diff_count / len(px1)

    # If < 0.5% of pixels changed → same screen position (just clock/animation noise)
    # Conservative: avoids false positives on TV sidebars where highlight moves subtly
    DUPLICATE_RATIO = 0.005

    prev_png: bytes | None = None

    async def capture_position(step: int) -> dict:
        """Capture screenshot and metadata for current position."""
        nonlocal prev_png
        png_data = await adb.run_raw("exec-out", "screencap", "-p")
        is_duplicate = False
        diff = 1.0
        if prev_png is not None:
            diff = pixel_diff_ratio(prev_png, png_data)
            is_duplicate = diff < DUPLICATE_RATIO
        prev_png = png_data

        pos: dict = {"step": step, "duplicate": is_duplicate, "diff": diff}

        if screenshots and png_data[:4] == b"\x89PNG":
            pos["screenshot"] = compress_screenshot(png_data)

        # If enter_key is set, peek into the screen
        if enter_key and not is_duplicate:
            enter_code = KEY_ALIASES.get(enter_key.lower(), enter_key)
            await adb.shell(f"input keyevent {enter_code}")
            await asyncio.sleep(step_delay_ms / 1000 * 2)  # longer wait for page load

            # Get activity of entered screen
            activity_out = await adb.shell("dumpsys activity activities | grep mResumedActivity || true")
            pos["entered_activity"] = activity_out.strip()

            # Capture entered screen
            inner_png = await adb.run_raw("exec-out", "screencap", "-p")
            if screenshots and inner_png[:4] == b"\x89PNG":
                pos["entered_screenshot"] = compress_screenshot(inner_png)

            # ANR check
            recovery = await adb.check_and_recover()
            if recovery:
                pos["recovery"] = recovery

            # Go back
            back_code = KEY_ALIASES.get(back_key.lower(), back_key)
            await adb.shell(f"input keyevent {back_code}")
            await asyncio.sleep(step_delay_ms / 1000)

        return pos

    # Capture position 0 (starting position)
    positions.append(await capture_position(0))

    # Scan: press direction key and capture each position
    dir_code = KEY_ALIASES.get(direction.lower(), direction)
    consecutive_dupes = 0

    for step in range(1, max_steps + 1):
        await adb.shell(f"input keyevent {dir_code}")
        await asyncio.sleep(step_delay_ms / 1000)

        pos = await capture_position(step)
        positions.append(pos)

        if pos["duplicate"]:
            consecutive_dupes += 1
            if consecutive_dupes >= 3:
                # 3 consecutive duplicates = end of list (confirmed)
                break
        else:
            consecutive_dupes = 0

    # Build result
    unique_count = sum(1 for p in positions if not p["duplicate"])
    total_entered = sum(1 for p in positions if "entered_activity" in p)

    summary_lines = [
        f"Scan complete: {unique_count} unique positions found ({len(positions)} steps total)",
        f"Direction: {direction}, Enter: {enter_key or 'none'}",
        "",
    ]

    for p in positions:
        marker = f"  (dup, Δ{p.get('diff', 0):.1%})" if p["duplicate"] else f"  (Δ{p.get('diff', 0):.1%})"
        if p["step"] == 0:
            marker = ""
        line = f"  [{p['step']}]{marker}"
        if "entered_activity" in p:
            line += f" → {p['entered_activity'][:80]}"
        if "recovery" in p:
            line += f" ⚠️ {p['recovery']}"
        summary_lines.append(line)

    parts: list = [TextContent(type="text", text="\n".join(summary_lines))]

    # Return screenshots as individual images (AI can see all positions)
    if screenshots:
        for p in positions:
            if p.get("duplicate"):
                continue
            if "screenshot" in p:
                parts.append(TextContent(type="text", text=f"--- Position {p['step']} (list view) ---"))
                parts.append(Image(data=p["screenshot"], format="jpeg"))
            if "entered_screenshot" in p:
                parts.append(TextContent(type="text", text=f"--- Position {p['step']} (entered screen) ---"))
                parts.append(Image(data=p["entered_screenshot"], format="jpeg"))

    return parts


@mcp.tool()
async def nav_list(package: str = "") -> str:
    """List available nav maps and their screens.
    If package is given, list screens for that package.
    If empty, list all packages with nav maps."""
    if not package:
        packages = nav_graph.list_packages()
        if not packages:
            return "No nav maps found. Use /nav-explore to build one."
        return "Available nav maps:\n" + "\n".join(f"  - {p}" for p in packages)

    screens = nav_graph.list_screens(package)
    if not screens:
        return f"No nav map for {package}"
    lines = [f"Screens in {package}:"]
    for s in screens:
        lines.append(f"  - {s['id']}: {s['name']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
