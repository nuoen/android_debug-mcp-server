#!/usr/bin/env bash
# macOS HDMI 视频代理启动/重启脚本。
# 安全规则：只结束命令行包含 video_capture_agent.py 的进程；端口被其它进程占用时绝不终止它，
# 未指定 --port 时自动选择可用端口（默认 8765，其次 8775-8799）。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -x "$SCRIPT_DIR/../.venv/bin/python" ]]; then
  REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
else
  REPO_DIR="${ANDROID_DEBUG_MCP_REPO:-$HOME/mcp/android-debug-mcp-server}"
fi
PYTHON_BIN="$REPO_DIR/.venv/bin/python"
AGENT_SCRIPT="$REPO_DIR/scripts/video_capture_agent.py"
WRITE_CONFIG="$HOME/.claude/skills/android-phone-control-loop-runtime/scripts/write_claude_config.py"

DEFAULT_PORT=8765
FALLBACK_FROM=8775
FALLBACK_TO=8799
ALL_PORTS="$DEFAULT_PORT $(seq -s ' ' "$FALLBACK_FROM" "$FALLBACK_TO")"

HOST="127.0.0.1"
PORT=""
PORT_EXPLICIT=0
INDEX=""
DEVICE_NAME=""
OUTPUT_DIR="${TMPDIR:-/tmp}/android-debug-video"
PID_FILE=""
LOG_FILE=""
RESTART=1
OPEN_URL=0
CHECK_ONLY=0
EXTRA_ARGS=()

usage() {
  cat <<USAGE
Usage: $0 [options] [-- extra video_capture_agent args]

Start (or restart) the Android HDMI/UVC video capture agent as a background process.

Port selection (safety rule: never terminate a process that is not video_capture_agent.py):
  - No --port: restart a running video agent on 8765 or 8775-8799 if one exists;
    otherwise start on the first free port among 8765, 8775-8799.
  - --port P: use P only. Free -> start; occupied by a video agent -> restart;
    occupied by any other process -> exit 3 without touching it.

Options:
  --index N             OpenCV/AVFoundation device index. Recommended when names are ambiguous.
  --device-name NAME    AVFoundation localized name or uniqueID (default: "USB Video").
  --host HOST           Listen host, default: 127.0.0.1.
  --port PORT           Listen port. Omit to auto-select (see above).
  --output-dir DIR      Frame/meta output dir, default: \$TMPDIR/android-debug-video.
  --pid-file FILE       PID file, default: OUTPUT_DIR/video_capture_agent.pid.
  --log-file FILE       Log file, default: OUTPUT_DIR/video_capture_agent.log.
  --no-restart          Reuse a healthy running video agent instead of restarting it.
  --check               Print the port decision only; start or stop nothing.
  --open-url            Open /frame.jpg in the default browser after start.
  --list-devices        List AVFoundation video devices and exit.
  -h, --help            Show this help.

Examples:
  $0 --device-name "USB Video"
  $0 --index 1
  $0 --check
USAGE
}

die() {
  echo "$*" >&2
  exit 3
}

listener_pids() {
  command -v lsof >/dev/null 2>&1 || return 0
  lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | sort -u || true
}

holder_cmd() {
  ps -o command= -p "$1" 2>/dev/null || true
}

is_our_agent_pid() {
  [[ "$(holder_cmd "$1")" == *video_capture_agent.py* ]]
}

port_in_use() {
  "$PYTHON_BIN" -c '
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.bind((sys.argv[1], int(sys.argv[2])))
except OSError:
    sys.exit(0)
finally:
    s.close()
sys.exit(1)
' "$HOST" "$1"
}

# 输出 free | ours | foreign；无法识别占用者时按 foreign 处理（宁可不动）
port_state() {
  local port="$1" pid cmd ours=0 foreign=0
  if ! port_in_use "$port"; then
    echo free
    return 0
  fi
  while IFS= read -r pid; do
    [[ -z "$pid" ]] && continue
    cmd="$(holder_cmd "$pid")"
    if [[ "$cmd" == *video_capture_agent.py* ]]; then ours=1; else foreign=1; fi
  done < <(listener_pids "$port")
  if (( foreign )) || (( ours == 0 )); then
    echo foreign
  else
    echo ours
  fi
}

print_holders() {
  local pid
  while IFS= read -r pid; do
    [[ -z "$pid" ]] && continue
    echo "  pid=$pid cmd=$(holder_cmd "$pid")" >&2
  done < <(listener_pids "$1")
}

health_json() {
  curl -fsS --max-time 2 "http://$HOST:$1/health" 2>/dev/null
}

health_ready() {
  local body
  body="$(health_json "$1")" || return 1
  printf '%s' "$body" | "$PYTHON_BIN" -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("opened") and d.get("has_frame") else 1)' 2>/dev/null
}

wait_ready() {
  local i
  for i in $(seq 1 30); do
    if health_ready "$1"; then return 0; fi
    sleep 0.5
  done
  return 1
}

# 只结束本脚本体系的视频代理进程；返回 1 表示端口仍被占用（此时已确认占用者非视频代理）
stop_ours_on_port() {
  local port="$1" pid i
  if [[ -f "$PID_FILE" ]]; then
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && is_our_agent_pid "$pid"; then
      echo "停止旧视频代理 pid=${pid}（PID 文件）" >&2
      kill -TERM "$pid" 2>/dev/null || true
    fi
  fi
  while IFS= read -r pid; do
    [[ -z "$pid" ]] && continue
    if is_our_agent_pid "$pid"; then
      echo "停止旧视频代理 pid=${pid}（端口 ${port}）" >&2
      kill -TERM "$pid" 2>/dev/null || true
    fi
  done < <(listener_pids "$port")
  for i in $(seq 1 10); do
    port_in_use "$port" || return 0
    sleep 0.5
  done
  while IFS= read -r pid; do
    [[ -z "$pid" ]] && continue
    if is_our_agent_pid "$pid"; then
      echo "强制结束未响应的视频代理 pid=$pid" >&2
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done < <(listener_pids "$port")
  for i in $(seq 1 6); do
    port_in_use "$port" || return 0
    sleep 0.5
  done
  return 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --index)
      INDEX="${2:?missing value for --index}"; shift 2 ;;
    --device-name)
      DEVICE_NAME="${2:?missing value for --device-name}"; shift 2 ;;
    --host)
      HOST="${2:?missing value for --host}"; shift 2 ;;
    --port)
      PORT="${2:?missing value for --port}"; PORT_EXPLICIT=1; shift 2 ;;
    --output-dir)
      OUTPUT_DIR="${2:?missing value for --output-dir}"; shift 2 ;;
    --pid-file)
      PID_FILE="${2:?missing value for --pid-file}"; shift 2 ;;
    --log-file)
      LOG_FILE="${2:?missing value for --log-file}"; shift 2 ;;
    --no-restart)
      RESTART=0; shift ;;
    --check)
      CHECK_ONLY=1; shift ;;
    --open-url)
      OPEN_URL=1; shift ;;
    --list-devices)
      exec "$PYTHON_BIN" "$AGENT_SCRIPT" --list-devices ;;
    -h|--help)
      usage; exit 0 ;;
    --)
      shift; EXTRA_ARGS+=("$@"); break ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Python venv not found or not executable: $PYTHON_BIN" >&2
  exit 1
fi
if [[ ! -f "$AGENT_SCRIPT" ]]; then
  echo "video_capture_agent.py not found: $AGENT_SCRIPT" >&2
  exit 1
fi
if [[ -n "$INDEX" && -n "$DEVICE_NAME" ]]; then
  echo "Use only one of --index or --device-name." >&2
  exit 2
fi
if [[ -n "$PORT" && ! "$PORT" =~ ^[0-9]+$ ]]; then
  echo "Invalid --port: $PORT" >&2
  exit 2
fi

PID_FILE="${PID_FILE:-$OUTPUT_DIR/video_capture_agent.pid}"
LOG_FILE="${LOG_FILE:-$OUTPUT_DIR/video_capture_agent.log}"

ANY_OURS_PORT=""
FIRST_FREE_PORT=""
for p in $ALL_PORTS; do
  st="$(port_state "$p")"
  case "$st" in
    ours) [[ -z "$ANY_OURS_PORT" ]] && ANY_OURS_PORT="$p" ;;
    free) [[ -z "$FIRST_FREE_PORT" ]] && FIRST_FREE_PORT="$p" ;;
    foreign)
      if (( ! PORT_EXPLICIT )); then
        echo "端口 $p 被非视频进程占用，跳过（不会终止它）" >&2
        print_holders "$p"
      fi ;;
  esac
done

CHOSEN=""
ACTION=""
if (( PORT_EXPLICIT )); then
  case "$(port_state "$PORT")" in
    ours)
      CHOSEN="$PORT"; ACTION=restart ;;
    free)
      if [[ -n "$ANY_OURS_PORT" && "$ANY_OURS_PORT" != "$PORT" ]]; then
        die "视频代理已在端口 $ANY_OURS_PORT 运行。同一摄像头不能被两个进程同时打开，已停止启动第二个实例。请使用 --port $ANY_OURS_PORT 重启它，或先停止它。"
      fi
      CHOSEN="$PORT"; ACTION=start ;;
    *)
      echo "端口 $PORT 被非视频代理进程占用，已拒绝终止它：" >&2
      print_holders "$PORT"
      die "请省略 --port 让脚本自动选择空闲端口，或换一个端口。" ;;
  esac
else
  if [[ -n "$ANY_OURS_PORT" ]]; then
    CHOSEN="$ANY_OURS_PORT"; ACTION=restart
  elif [[ -n "$FIRST_FREE_PORT" ]]; then
    CHOSEN="$FIRST_FREE_PORT"; ACTION=start
  else
    echo "端口 $DEFAULT_PORT 与 $FALLBACK_FROM-$FALLBACK_TO 均被占用，没有空闲端口。占用情况：" >&2
    for p in $ALL_PORTS; do
      if port_in_use "$p"; then
        echo "端口 $p:" >&2
        print_holders "$p"
      fi
    done
    exit 3
  fi
fi

if (( CHECK_ONLY )); then
  echo "CHECK: 将在端口 ${CHOSEN} 执行 ${ACTION}（--check 模式，未启动也未终止任何进程）"
  exit 0
fi

if [[ "$ACTION" == restart && "$RESTART" == "0" ]]; then
  if health_ready "$CHOSEN"; then
    echo "复用已运行的视频代理：http://$HOST:${CHOSEN}（--no-restart）"
    echo "video_agent_url: http://$HOST:$CHOSEN"
    exit 0
  fi
  die "端口 $CHOSEN 上的视频代理未就绪。去掉 --no-restart 以重启它。"
fi

if [[ "$ACTION" == restart ]]; then
  echo "重启端口 $CHOSEN 上的视频代理（仅结束 video_capture_agent 进程）"
  if ! stop_ours_on_port "$CHOSEN"; then
    die "端口 $CHOSEN 在停止视频代理后仍被占用，已中止。未终止任何非视频代理进程。"
  fi
fi

mkdir -p "$OUTPUT_DIR"
cmd=("$PYTHON_BIN" -u "$AGENT_SCRIPT" --host "$HOST" --port "$CHOSEN" --force-open --output-dir "$OUTPUT_DIR" --pid-file "$PID_FILE")
if [[ -n "$INDEX" ]]; then
  cmd+=(--index "$INDEX")
elif [[ -n "$DEVICE_NAME" ]]; then
  cmd+=(--device-name "$DEVICE_NAME")
else
  cmd+=(--device-name "USB Video")
fi
if ((${#EXTRA_ARGS[@]} > 0)); then
  cmd+=("${EXTRA_ARGS[@]}")
fi

: > "$LOG_FILE"
if command -v setsid >/dev/null 2>&1; then
  OPENCV_AVFOUNDATION_SKIP_AUTH=1 setsid "${cmd[@]}" >>"$LOG_FILE" 2>&1 < /dev/null &
else
  OPENCV_AVFOUNDATION_SKIP_AUTH=1 nohup "${cmd[@]}" >>"$LOG_FILE" 2>&1 < /dev/null &
fi
launcher_pid=$!

if ! wait_ready "$CHOSEN"; then
  echo "视频代理启动后未就绪：http://$HOST:$CHOSEN" >&2
  echo "health: $(health_json "$CHOSEN" || echo '(无响应)')" >&2
  echo "log: $LOG_FILE" >&2
  sed -n '1,80p' "$LOG_FILE" >&2 || true
  exit 1
fi

actual_pid="$(cat "$PID_FILE" 2>/dev/null || echo "$launcher_pid")"
echo "video_capture_agent ready"
echo "pid: $actual_pid"
echo "video_agent_url: http://$HOST:$CHOSEN"
echo "health: http://$HOST:$CHOSEN/health"
echo "frame: http://$HOST:$CHOSEN/frame.jpg"
echo "output_dir: $OUTPUT_DIR"
echo "log: $LOG_FILE"
health_json "$CHOSEN"
echo ""
if [[ "$CHOSEN" != "$DEFAULT_PORT" ]]; then
  WANT_URL="http://$HOST:$CHOSEN"
  CURRENT_URL="$(python3 -c 'import json,os; d=json.load(open(os.path.expanduser("~/.claude.json"))); print(((d.get("mcpServers") or {}).get("android-debug") or {}).get("env", {}).get("ANDROID_VIDEO_AGENT_URL", ""))' 2>/dev/null || true)"
  if [[ "$CURRENT_URL" == "$WANT_URL" ]]; then
    echo "MCP 已配置为 $WANT_URL。若 video_agent_status 仍返回 404，在 Claude Code 中执行 /mcp 重连 android-debug。"
  else
    echo "视频代理不在默认端口 ${DEFAULT_PORT}。MCP 需指向本端口，修改后须在 Claude Code 中执行 /mcp 重连 android-debug 生效："
    echo "  python3 \"$WRITE_CONFIG\" --video-agent-url $WANT_URL"
  fi
fi

if [[ "$OPEN_URL" == "1" ]]; then
  open "http://$HOST:$CHOSEN/frame.jpg" >/dev/null 2>&1 || true
fi
