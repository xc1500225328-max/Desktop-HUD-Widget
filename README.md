# 桌面仪表

一块常驻桌面的本机仪表：电脑硬件实时状态 + 多个 Agent 的运行监控与跨 Agent 互通总线。

![横屏中控墙](docs/images/hud-landscape.png)

<p align="center">
  <img src="docs/images/hud-portrait.png" width="46%" alt="竖屏中控墙">
</p>

<p align="center">
  <sub>横屏中控墙（1920×1080）· 竖屏中控墙（1080×1920，24 寸竖屏）</sub>
</p>

### 界面上有什么

| 区域 | 内容 |
|---|---|
| **左上 · 硬件** | CPU / 内存 / 显卡占用与温度、磁盘读写、上下行网速、风扇转速与主板温度，附 2 分钟历史波形 |
| **中上 · 多 Agent 看板** | 每个 Agent 一张角色卡：运行状态、当前任务、可调度性；支持一键派单与待验收确认 |
| **左下 · 资源占用** | GPU 显存与 CPU 内存的 Top 5 进程排行，一眼看出谁在吃资源 |
| **中下 · MCP 互通星轨** | 哪些 Agent 已接入本机互通总线、谁在跟谁通信，实时连线可视化 |
| **右侧 · 效率区** | 桌面便签（待办 + 多色卡片）、常用 Prompt 单击复制、本地剪贴板历史 |

> 同一套前端支持 **横屏 / 竖屏** 两种布局，按窗口宽高比自动切换；截图即两种形态的实拍。


- 数据只在本机流通，服务只监听 `127.0.0.1`，不上传任何服务器。
- 对各 Agent 默认**只读**：只解析它们已经写好的轨迹文件，不改配置、不强制装 Hook，随时可停。
- 内置轻量 **Agent 互通总线 + 零依赖 MCP 桥接（`mcp_bridge.py`）**：支持 Claude Code、Antigravity、Codex、DeepSeek Harness（DSH）及自定义脚本互相发现与通信，并为 Cursor / TRAE / WorkBuddy / ZCode / Qoder / Kimi Code / Pi / OpenCode 等客户端预留统一适配器接口。

两种形态，按需选：

| 形态 | 入口 | 说明 |
|---|---|---|
| **便携版单文件**（零安装） | `DesktopHUD-Portable.exe` | **一个 EXE 双击即用**，内置 Python 运行时与全部资源，目标机无需安装 Python。首次运行自解压到 `%LOCALAPPDATA%\DesktopHUD\app`，之后直接复用 |
| **桌面小组件**（推荐） | `widget-host.exe` | **WebView2 透明桌面层宿主**，单套前端直出 `widget.html`：逐像素抗锯齿圆角与毛玻璃质感、完整卡片/迷你胶囊双形态、5 档固定比例缩放、4 套主题、自由拖动与点击穿透切换 |
| 网页版 | `dashboard.html` / `widget.html` | 全屏仪表盘（含**一键管理 Agent MCP** 与互通消息台），或配合 Lively Wallpaper 的透明小卡片 |

---

## 〇、便携版（推荐给「只想用、不想配环境」的人）

从 [Releases](https://github.com/xc1500225328-max/Desktop-HUD-Widget/releases) 下载 `DesktopHUD-Portable.exe`，双击即可。

- **无需安装 Python**：采集服务已冻结为 `server.exe`，Python 运行时随包分发。
- **单文件分发**：约 14 MB，Python 运行时、前端页面、图标、语音包全部内置。
- **首次运行**自动解压到 `%LOCALAPPDATA%\DesktopHUD\app`，之后启动直接复用，不再解压。
- **升级**：直接用新版 EXE 覆盖旧文件再运行，载荷版本变化时会自动替换安装目录，个人配置与日志保留。

目标机要求：**Windows 10 1809+ / Windows 11**，需 [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)（Windows 11 已内置，Win10 若缺失装一次即可）。

启动器支持以下参数，便于排查：

| 参数 | 作用 |
|---|---|
| `--where` | 弹窗显示当前安装目录 |
| `--extract-only` | 仅解压不启动（用于预置安装或 CI 验证） |

若解压失败，日志在 `%LOCALAPPDATA%\DesktopHUD\launcher.log`。

### 自行构建便携版

```powershell
# 首次需 Python 3.12；脚本会自动创建 .build\venv 并安装 PyInstaller
powershell -ExecutionPolicy Bypass -File tools\build-portable.ps1
```

产物输出到 `dist\DesktopHUD-Portable.exe`。可选参数：

| 参数 | 作用 |
|---|---|
| `-Python <路径>` | 指定解释器（CI 等无 `py` 启动器的环境） |
| `-SkipServerBuild` | 复用已有 `.build\dist\server` |
| `-SkipWidgetBuild` | 复用已有 `widget-host.exe` |
| `-KeepStage` | 保留中间暂存目录便于排查 |

### 自动发布（GitHub Actions）

[`.github/workflows/build-portable.yml`](.github/workflows/build-portable.yml) 会在**推送 `v*` 标签**时自动构建并发布 Release：

```bash
git tag -a v1.1.0 -m "桌面仪表 便携版 v1.1.0"
git push origin v1.1.0     # 触发构建，约 1 分钟出包
```

也可在 Actions 页面手动触发（**Build Portable** → Run workflow），勾选 `release` 才会创建 Release，否则只产出构建产物供下载。

流水线含三道校验，防止把坏包发出去：体积阈值、尾部载荷标记、解压冒烟测试（校验 `widget-host.exe` / `server.exe` / `WebView2Loader.dll` 等关键文件齐全）。

---

## 一、桌面小组件（推荐）

**启动**：双击 `widget-host.exe`。它会自动：

1. 检查是否已有实例在运行（单实例保护，防止重复叠出多个卡片）；
2. 若采集服务未启动，自动拉起 `server.py`（自动探测可用的 Python + `psutil`）；
3. 把卡片贴到目标屏幕角落（压在桌面之上、其它窗口之下），支持多屏不同 DPI 缩放自适应；
4. 自动同步 `/api/config` 告警阈值，每秒通过 `/api/summary` 单次请求刷新。

**操作**：支持直接在卡片上交互，也支持右下角托盘右键菜单（双击托盘图标可打开全屏仪表盘）：

- **拖动位置**：未锁定时直接**左键按住卡片拖动**到任意屏幕的任意位置，松开自动保存到 `widget-host.json`（不抢占前台焦点、依然保持贴在桌面层）。
- **固定比例缩放**：共提供 **5 档固定比例尺寸**（`极小 75%` / `小号 85%` / `标准 100%` / `大号 120%` / `超大 145%`），可通过 **卡片右键菜单 / 托盘菜单 → 显示尺寸** 或 **按住 `Ctrl` + 鼠标滚轮** 切换，并自动记忆。
- **点击穿透切换**：不想误点卡片时，在右键或托盘菜单勾选「**锁定位置（点击穿透）**」，鼠标即可穿透卡片操作桌面图标；随时可通过托盘菜单取消锁定。

| 菜单项 | 作用 |
|---|---|
| 一键管理 Agent MCP… | 直接打开全屏仪表盘的 MCP 一键接入面板（`http://127.0.0.1:8765/#mcp`） |
| 打开全屏仪表盘 | 在浏览器中打开 `http://127.0.0.1:8765/` |
| 打开程序目录 | 打开本目录方便编辑配置或看日志 |
| 显示形态 | **完整卡片** / **迷你胶囊** 一键切换（迷你胶囊双击即可展开） |
| 显示尺寸（固定比例） | 75% / 85% / 100% / 120% / 145% 五档等比缩放（支持 `Ctrl` + 滚轮，自动保存） |
| 外观主题 | 深空暗色 / 磨砂浅灰（浅壁纸） / 赛博靛蓝 / 极简悬浮 |
| 锁定位置（点击穿透） | 切换是否允许拖动与右键，锁定后鼠标点击穿透到桌面 |
| 换到下一块屏 | 在多屏之间切换并自动重算 DPI，**自动保存到 `widget-host.json`** |
| 吸附到下一角落 | 取消自由坐标并按 右上 → 左上 → 左下 → 右下 轮流贴角，**自动保存** |
| 重新加载界面 | 重新加载 `widget.html` |
| 退出 | 安全关闭小组件（采集服务保留） |

**停止**：托盘 → 退出；或者双击 `stop-widget.bat`。

### 重新编译

改了 `widget-host.cs` 之后，直接双击 `build-widget.bat`（封装了 Windows 自带 .NET Framework 4.x `csc.exe`，无需安装 SDK）。

---

## 二、Agent 互通（Claude Code ↔ Antigravity ↔ Codex ↔ DSH 等）

借鉴 Agent HUD 的跨客户端消息设计，结合 Windows + 本机 HTTP/SSE 场景做了零依赖实现：

- **统一会话视图**：自动发现本机 `Claude Code`、`Antigravity`、`Codex`、`DeepSeek Harness (DSH)`、`豆包` 与自定义脚本会话，并在 `/api/clients` 中预留了 Cursor / TRAE / WorkBuddy / ZCode / Qoder / Kimi Code / Pi / OpenCode / Copilot / Cline / Droid / Goose / Hermes / Devin / Qwen / OpenClaw 全部适配器接口。
- **消息信封与防死循环保护**：
  - 自动在投递文本首行附加发送方、会话 ID 与消息 ID，按 `require_reply_mode`（`when_needed` / `always` / `never`）附加回信提示；
  - 同一对话链默认限制最多连续自动传递 `max_passes: 10` 次，防止两个 Agent 互相客套死循环烧 Token；
  - 发送前落盘 `messages-journal.json`（保留 7 天元数据）并支持 `call_id` 幂等去重，MCP 超时不会重复发两次；
  - 默认排队（`queue`）不打断对方当前轮次；用户从网页仪表盘手动发的消息会开启新链（不计入 Agent 自动跳数）。

### 1. 一键给各客户端添加/移除 MCP（推荐，类 Agent HUD 体验）

打开全屏仪表盘右上角 **「⚡ Agent MCP 一键接入」**（或在桌面小组件上点 `⚡` / 右键菜单选 **「一键管理 Agent MCP…」**）：

- 自动检测本机已安装的 13 个客户端（**Claude Code、Antigravity、Codex、DeepSeek Harness (DSH)**、Cursor、WorkBuddy、TRAE、TRAE CN、Kimi Code、ZCode、Qoder、Pi、OpenCode）；
- 显示每个客户端是否已接入，点 **「一键添加 MCP」/「移除 MCP」** 自动安全写入配置（写前自动生成 `.desktop-dashboard.bak` 备份，采用原子替换，保留你原有的其他 MCP 服务器）；
- 同时提供 **Claude Code 自动领信 Stop Hook** 的一键开启/关闭开关。

如需手动配置，将下面配置加入对应客户端的 MCP 设置文件即可：

```json
{
  "mcpServers": {
    "desktop-dashboard": {
      "command": "py",
      "args": ["-3.12", "E:\\AI\\桌面仪表\\mcp_bridge.py"]
    }
  }
}
```

- **Claude Code**：执行 `claude mcp add --scope user desktop-dashboard -- py -3.12 "E:\AI\桌面仪表\mcp_bridge.py"`（自动读取 `CLAUDE_CODE_SESSION_ID`）
- **Antigravity**：在 `~/.gemini/config/mcp_config.json` 的 `mcpServers` 中加入上述条目（自动读取 `_meta["antigravity.google/conversation_id"]`）
- **Codex**：执行 `codex mcp add desktop-dashboard -- py -3.12 "E:\AI\桌面仪表\mcp_bridge.py"`（自动读取 `_meta["threadId"]`）
- **DeepSeek Harness (DSH)**：在 MCP 配置中加入上述条目，并可附加 `["--client", "deepseek"]`（或由 Agent 首次调用 `register_session` 注册会话名）
- **其他预留客户端（Cursor / TRAE / WorkBuddy / OpenCode 等）**：配置同一条 MCP 命令后立即可用收件箱互通。

### 2. MCP 暴露的工具

| 工具 | 说明 |
|---|---|
| `list_sessions` | 列出本机全部活跃/历史会话、`reachable` 状态与未读消息数 |
| `send_message` | 给指定会话发消息（支持 `to`、`text`、`reply_to`、`require_reply`、`call_id`） |
| `check_inbox` | 领取发给自己的消息（支持 `wait_sec: 0~30` 长轮询等回信） |
| `list_sent_messages` | 查看已发送消息与回执状态（`queued` / `delivered` / `replied` / `expired`） |
| `register_session` | 当客户端未自动透传会话 ID 时，主动注册自身会话身份 |
| `list_clients` | 查看全部已支持与预留的客户端适配器能力清单 |

### 3. 可选：Claude Code 自动领信续跑（Stop Hook）

默认完全不修改任何客户端配置。如果你希望 Claude Code 一轮结束后自动把收件箱里的跨 Agent 消息作为下一轮输入继续跑，可在 `~/.claude/settings.json` 的 `hooks.Stop` 中手动添加：

```json
{
  "type": "command",
  "command": "py -3.12 \"E:\\AI\\桌面仪表\\claude_inbox_hook.py\""
}
```

---

## 三、网页版与文件说明

- 全屏仪表盘：直接双击 `dashboard.html`（已支持 `file://` 自动连本机服务），或访问 `http://127.0.0.1:8765/`；断线会自动重连，无需手动刷新。
- 透明小卡片：`widget.html`（可配合 Lively Wallpaper），支持 `?pos=tl|tr|bl|br`、`?api=http://主机:端口`、`?nostream=1`、`?demo=1`。

| 文件 | 作用 |
|---|---|
| `DesktopHUD-Portable.exe` | **便携版单文件**（Releases 提供；本地构建产物在 `dist\`） |
| `tools\build-portable.ps1` | 便携版一键打包脚本（PyInstaller 冻结 + 载荷拼接） |
| `tools\portable-launcher.cs` | 便携版自解压启动器源码 |
| `widget-host.exe` / `widget-host.cs` | 桌面小组件原生宿主与源码 |
| `widget-host.manifest` / `widget-host.json` | DPI 感知声明与小组件配置 |
| `build-widget.bat` / `stop-widget.bat` | 一键编译 / 停止桌面小组件 |
| `server.py` | 硬件采集 + 多 Agent 扫描 + HTTP/SSE 服务 |
| `agent_bus.py` | Agent 互通消息总线与客户端适配器注册表 |
| `mcp_bridge.py` | 零依赖标准 MCP stdio 桥接服务 |
| `claude_inbox_hook.py` | 可选 Claude Code Stop Hook 自动领信脚本 |
| `dashboard.html` / `widget.html` | 网页全屏仪表盘（含互通控制台）与透明小卡片 |
| `config.json` | 服务端配置：端口、刷新频率、阈值、扫描路径（留空自动推导）、互通策略 |
| `start.bat` / `stop.bat` | 启动 / 精准停止当前目录的采集服务 |
| `LICENSE` / `THIRD-PARTY-NOTICES.md` | 本项目 MIT 许可 / 第三方组件许可声明 |

---

## 四、主要接口

| 接口 | 说明 |
|---|---|
| `GET /` / `GET /widget.html` | 全屏仪表盘 / 透明小卡片 |
| `GET /api/hw` / `GET /api/agents` | 硬件 / Agent 快照 |
| `GET /api/summary` | 合并快照（硬件 + Agent + 互通消息） |
| `GET /api/config` / `GET /api/clients` | 配置与客户端适配器能力清单 |
| `GET /api/stream` | SSE 实时推送（`hw` / `agents` / `messages`） |
| `POST /api/report` | 自定义脚本状态上报（支持 `status: "done"` 或 `remove: true` 结束） |
| `GET /api/msg/sessions` / `POST /api/msg/send` | 会话列表 / 发送消息 |
| `GET /api/msg/inbox` / `POST /api/msg/ack` | 领信（支持 `?wait=秒`）/ 确认回执 |
| `GET /api/msg/sent` / `GET /api/msg/history` | 发送记录 / 近期互通流 |
| `POST /api/msg/register` / `POST /api/msg/start` | 在线签到 / 预留拉起新会话接口 |

---

## 五、内置硬件传感器（不依赖外部软件）

- **显卡（NVIDIA）**：直接调用显卡驱动自带的 `nvml.dll`（零 `nvidia-smi` 子进程开销），无需管理员权限即可实时显示温度、占用、显存、功耗、风扇与频率。
- **CPU 温度、功耗、主板风扇与 SSD 温度**：项目已内置 `sensors\sensor-probe.exe`（基于开源 `LibreHardwareMonitorLib.dll` + 微软签名驱动 `PawnIO`），**无需安装或打开 LibreHardwareMonitor 等任何外部监控软件**。
  - 首次启用：双击 **`开启内置传感器.bat`**（或在全屏仪表盘「温度与风扇」卡片里点 **「一键开启内置温度/风扇传感器」**），确认一次管理员授权后即注册为开机静默计划任务（监听 `127.0.0.1:8766`），以后开机自动静默运行、无弹窗、无外部窗口。
  - 如需停用并卸载计划任务：双击 **`关闭内置传感器.bat`**。
