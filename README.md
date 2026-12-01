# Android Debug MCP Server

一个独立的 Android 调试 MCP 服务仓库，用于通过 `adb` 向 Agent 暴露结构化 Android 工具。

这个仓库只保留 MCP 服务本身：

- `server.py`
- `scripts/`
- `nav_maps/`
- `pyproject.toml`

不再包含 skill 包、runtime 安装包或项目内的 skill 规范副本。

## 能力概览

本服务提供四类核心能力：

### 1. 设备观察

- `get_device_info`
- `get_current_activity`
- `get_screen_size`
- `screenshot`
- `dump_ui`

### 2. 视频观察增强

- `video_agent_status`
- `video_agent_frame`
- `video_agent_wait_change`

这些工具依赖本地单独启动的视频代理：

- `scripts/video_capture_agent.py`

推荐策略是：

- 视频链可用时，优先走视频工具
- 视频链不可用、无帧或证据不足时，退回 `screenshot`

### 3. 交互与应用控制

- `tap`
- `swipe`
- `input_text`
- `key_event`
- `navigate`
- `start_app`
- `force_stop`
- `wait_screen_change`
- `get_package_info`

### 4. 诊断、录制与回放

- `check_health`
- `logcat`
- `adb_shell`
- `start_repro_recording`
- `stop_repro_recording`
- `check_replay_start_state`
- `check_replay_checkpoint`
- `replace_replay_path`
- `replay_recorded_keyevents`
- `nav_find_path`
- `nav_execute`
- `nav_locate`
- `nav_update_map`
- `nav_scan_linear`
- `nav_list`

## 环境要求

- Python 3.12+
- `adb`
- 建议安装 `uv`

## 安装

### 方式一：使用 `uv`

```bash
uv sync
```

### 方式二：标准 venv

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

## 启动 MCP 服务

### 直接启动

```bash
python server.py
```

如果使用 venv：

```bash
.venv/bin/python server.py
```

## Agent 配置示例

### Codex

在 `~/.codex/config.toml` 中添加：

```toml
[mcp_servers.android-debug]
enabled = true
command = "/absolute/path/to/android_debug-mcp-server/.venv/bin/python"
args = ["/absolute/path/to/android_debug-mcp-server/server.py"]
```

### Claude

在 `~/.claude/.mcp.json` 中添加：

```json
{
  "mcpServers": {
    "android-debug": {
      "command": "/absolute/path/to/android_debug-mcp-server/.venv/bin/python",
      "args": [
        "/absolute/path/to/android_debug-mcp-server/server.py"
      ]
    }
  }
}
```

## HDMI 视频观察

如果你要让 Agent 优先用视频而不是截图，需要在**有 Camera 权限的终端**里单独启动视频代理。

### 推荐：用启动脚本（自动选端口、不误杀其它服务）

```bash
scripts/start_video_agent.sh --device-name "USB Video"
```

脚本行为：

- 默认用 8765；被其它进程占用时自动改用 8775-8799 中的空闲端口
- **只结束命令行含 `video_capture_agent.py` 的进程**，端口上的其它服务一律不碰（显式 `--port` 指向被占端口时退出码 3 并列出占用者）
- `--check` 只打印端口决策，不启动也不终止任何进程
- 就绪判定是 `/health` 返回 `opened=true` 且 `has_frame=true`

端口不是 8765 时，需要通过环境变量把 MCP 指向实际端口：

```bash
export ANDROID_VIDEO_AGENT_URL=http://127.0.0.1:8775
```

或在 MCP 配置里为该服务设置同名环境变量（Claude：`mcpServers.android-debug.env`；Codex：`[mcp_servers.android-debug.env]`）。
改完需要重启 / 重连 MCP 才生效。

### 前台运行（调试用）

```bash
.venv/bin/python scripts/video_capture_agent.py --device-name "USB Video" --force-open
```

然后 MCP 就可以使用：

- `video_agent_status`
- `video_agent_frame`
- `video_agent_wait_change`

如果视频代理没启动，服务仍然可以正常工作，只是会退回到 `screenshot`。

## 仓库结构

```text
server.py
pyproject.toml
uv.lock
scripts/
nav_maps/
nav_graph.py
```

## 说明

- 这个仓库是纯 MCP 服务仓库
- skill 包和自动部署 runtime 应放在单独仓库中维护
- 不建议把 skill 文档、安装器和 MCP 服务源码混在同一个发布仓库里
