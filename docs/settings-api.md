# 桌面仪表 · 新增接口契约（settings / ui / agents / avatars / sounds）

> 本文是**前后端共同遵循的唯一事实来源**。T1（后端）、T2（壁挂墙）、T3（设置中心）、T5（资产文档）必须与此一致。
> 所有接口都是**新增**，不改动任何既有接口的签名与返回结构。
> 序列化统一 UTF-8 JSON，`Content-Type: application/json; charset=utf-8`。
> 失败一律返回 `{"ok": false, "error": "<中文可读原因>"}` 并带 4xx 状态码；成功返回 `{"ok": true, ...}`。

---

## 1. 通用约定

- 服务基址：`http://127.0.0.1:<port>`（`port` 取自 `server.port` 文件，默认 8765）
- 所有写接口都走「临时文件 + `os.replace`」原子落盘，失败不产生半截文件
- 所有写接口成功后递增对应版本号，并通过 SSE 广播（见第 6 节）

---

## 2. 设置中心

### `GET /api/settings`

返回当前**生效**配置（已合并默认值）与运行时信息。

```json
{
  "ok": true,
  "config": {
    "host": "127.0.0.1",
    "port": 8765,
    "open_browser": true,
    "hw_interval": 1.0,
    "agent_interval": 3.0,
    "proc_interval": 5.0,
    "sensor_interval": 3.0,
    "disk_interval": 15.0,
    "top_processes": 8,
    "thresholds": { "cpu_warn": 80, "cpu_crit": 92, "mem_warn": 80, "mem_crit": 92,
                    "gpu_temp_warn": 75, "gpu_temp_crit": 88, "disk_warn": 85, "disk_crit": 95,
                    "working_seconds": 120, "stuck_minutes": 10, "ended_minutes": 30 },
    "paths": { "doubao_sessions": "", "claude_projects": "", "codebuddy_projects": "",
               "codex_sessions": "", "antigravity_home": "", "dsh_sessions": "" },
    "messaging": { "...": "同 config.json 的 messaging 全量" },
    "cards": [ { "id": "cpu", "enabled": true } ]
  },
  "runtime": {
    "pid": 20668,
    "port": 8765,
    "started_at": 1765000000.0,
    "uptime_sec": 36000,
    "python": "3.12.10",
    "base_dir": "E:\\AI\\桌面仪表",
    "config_path": "E:\\AI\\桌面仪表\\config.json",
    "log_path": "E:\\AI\\桌面仪表\\server.log",
    "data_path": "E:\\AI\\桌面仪表\\portrait_data.json",
    "ui_state_path": "E:\\AI\\桌面仪表\\ui_state.json",
    "host_state_path": "E:\\AI\\桌面仪表\\widget-host.json",
    "idle_seconds": 1.2,
    "idle_mode": false
  },
  "needs_restart": []
}
```

### `POST /api/settings`

```json
{ "patch": { "hw_interval": 2.0, "thresholds": { "cpu_warn": 85 } } }
```

响应：

```json
{ "ok": true, "applied": ["hw_interval", "thresholds.cpu_warn"], "needs_restart": [], "config": { "...": "写入后的完整 config" } }
```

**服务端行为（必须实现）**

1. **白名单**：只接受 `config.json` 中已存在的键（`host`/`port`/`open_browser`/`hw_interval`/`agent_interval`/`proc_interval`/`sensor_interval`/`disk_interval`/`top_processes`/`thresholds.*`/`paths.*`/`messaging.*`/`cards`）。未知键进 `rejected` 数组并整体返回 400。
2. **数值夹取**（越界夹到边界后回执实际值，不报错）：
   | 键 | 区间 |
   |---|---|
   | `hw_interval` | 0.3 ~ 10.0 |
   | `agent_interval` | 1.0 ~ 60.0 |
   | `proc_interval` | 1.0 ~ 120.0 |
   | `sensor_interval` | 1.0 ~ 60.0 |
   | `disk_interval` | 5.0 ~ 300.0 |
   | `top_processes` | 3 ~ 30 |
   | `thresholds.*` | 0 ~ 100（`working_seconds` 5~3600，`stuck_minutes` 1~180，`ended_minutes` 1~720） |
3. **需要重启的键**：`host`、`port` 写入后进 `needs_restart`（监听地址只能在启动时决定）。其余全部热生效。
4. **热生效**：`loop_hw()` / `loop_agents()`（`server.py` ~4107/4118）现在把 interval 提到循环外，必须改成每轮重读 `cfg`。`hw_interval` 变更后立刻 `self.hw.cond.notify_all()` 唤醒 SSE 等待，避免最长等满旧间隔。
5. 落盘前把旧文件复制为 `config.json.bak`，然后 tmp + replace。

---

## 3. 布局与模块

### `ui_state.json` 结构

```json
{
  "version": 1,
  "layouts": {
    "portrait": {
      "order": ["hero", "kpi", "waves", "sensors", "io", "vram", "cputop", "agents", "notes", "mcp", "prompts", "clipboard"],
      "mods": {
        "hero":      { "enabled": true, "w": 12, "h": 14 },
        "kpi":       { "enabled": true, "w": 12, "h": 11 },
        "waves":     { "enabled": true, "w": 12, "h": 9  },
        "sensors":   { "enabled": true, "w": 6,  "h": 12 },
        "io":        { "enabled": true, "w": 6,  "h": 12 },
        "vram":      { "enabled": true, "w": 6,  "h": 10 },
        "cputop":    { "enabled": true, "w": 6,  "h": 10 },
        "agents":    { "enabled": true, "w": 7,  "h": 40 },
        "notes":     { "enabled": true, "w": 5,  "h": 40 },
        "mcp":       { "enabled": true, "w": 12, "h": 22 },
        "prompts":   { "enabled": true, "w": 6,  "h": 18 },
        "clipboard": { "enabled": true, "w": 6,  "h": 18 }
      }
    },
    "landscape": { "order": ["..."], "mods": { "...": {} } }
  },
  "agents": { "custom": [] },
  "perf": { "profile": "balanced" }
}
```

- `w` 是 12 列网格的跨列数（1~12），`h` 是「行高单位」数（每单位 = 4px，1 单位即 4px；建议范围 6~80）
- 面板最小/最大：由前端模块注册表约束（见 §3.1），服务端只做 `w:1~12`、`h:4~200` 的粗校验
- 竖屏与横屏**各存一套**，互不影响
- 文件缺失 → 返回内置默认（即上面的值），且**不写盘**；文件损坏 → 记 WARN，返回默认，**不覆盖用户文件**

### 模块 id ↔ 现有 DOM 对照（前端必须按此切分）

| id | 现有位置（`portrait.html`） | 内容 | 建议最小 w×h |
|---|---|---|---|
| `hero` | `.hero` @1423 | 时钟/日期/天气/快捷栏 | 12 × 12 |
| `kpi` | `.kpi-row` @1529 | CPU/内存/显卡三个圆环 | 12 × 9 |
| `waves` | `.wave-row` @1568 | 三联波形 | 8 × 7 |
| `sensors` | `.panel.sensor-box` @1599 | 风扇/温度 | 4 × 8 |
| `io` | `.panel` @1606（含 `.io-grid` + `#diskRows`） | 网络/磁盘 I/O | 4 × 8 |
| `vram` | `.proc-grid` 第一个 panel @1620 | 显存 Top5 | 4 × 8 |
| `cputop` | `.proc-grid` 第二个 panel @1628 | CPU Top5 | 4 × 8 |
| `agents` | `.panel.ag-panel` @1640 | 多 Agent 看板 | 6 × 30 |
| `notes` | `.panel.notes-panel` @1661 | 桌面便签 | 4 × 30 |
| `mcp` | `.panel.mcp-panel` @1685 | 星座图 + 消息流 | 8 × 16 |
| `prompts` | `.tool-grid` 第一个 panel @1714 | 常用 Prompt | 4 × 12 |
| `clipboard` | `.tool-grid` 第二个 panel @1735 | 剪贴板历史 | 4 × 12 |

### `GET /api/ui/state`

```json
{ "ok": true, "version": 3, "layouts": { "portrait": {...}, "landscape": {...} },
  "agents": { "custom": [], "visible": {} }, "perf": { "profile": "balanced" }, "revision": 7 }
```

`agents.visible` 是「在看板中显示」开关表 `{agent_id: bool}`。**没出现在表里的 Agent 由前端按默认规则判定**：内置项在 `available || session_count > 0` 时显示，自定义项默认显示。这样新装的客户端不用手动登记就能自动上墙。

`revision` 是服务端内存里的单调递增计数，每次 POST 成功后 +1，用于前端判断是否需要重绘。

### `POST /api/ui/state`

局部更新，只传要改的部分：

```json
{ "layout": { "mode": "portrait", "order": ["..."], "mods": { "kpi": { "w": 12, "h": 12 } } } }
```

或整体存放：

```json
{ "perf": { "profile": "eco" } }
```

切换某个 Agent 是否显示在中控墙角色墙上（即时生效，不影响目录本身）：

```json
{ "agents": { "visible": { "cursor": true, "kimi": false } } }
```

`visible` 是**合并**语义（只覆盖传入的键），不是整体替换；键名需匹配 `^[a-z][a-z0-9_-]{1,23}$`，最多 200 项。

响应 `{ "ok": true, "revision": 8, "version": 3 }`，并推 SSE `event: ui`（`kind: "agents"` 或 `"layout"`）。

**服务端校验**：`mode` 只接受 `portrait` / `landscape`；`order` 里的 id 必须在模块注册表内且不重复，缺失的 id 自动补到末尾；`mods` 的键同理；`w` 夹到 1~12，`h` 夹到 4~200。

### `POST /api/ui/reset`

`{ "mode": "portrait" }` 或 `{}`（全部）→ 恢复默认布局，返回 `{ "ok": true, "revision": n }`。

---

## 4. Agent 目录

### `GET /api/agents/catalog`

```json
{
  "ok": true,
  "scanned_at": 1765000000.0,
  "agents": [
    {
      "id": "claude",
      "label": "Claude Code",
      "short": "Claude",
      "color": "#e88c5a",
      "icon": "claude.png",
      "tier": "primary",
      "origin": "builtin",
      "available": true,
      "session_count": 3,
      "avatar": "claude.webp",
      "voice_ready": true,
      "cli_dispatch": true,
      "discover": null
    },
    {
      "id": "mytool",
      "label": "MyTool",
      "short": "MT",
      "color": "#7cc4fa",
      "icon": "icons/mytool.png",
      "tier": "custom",
      "origin": "custom",
      "available": true,
      "session_count": 1,
      "avatar": "mytool.webp",
      "voice_ready": false,
      "cli_dispatch": false,
      "discover": { "kind": "jsonl", "paths": ["~/.mytool/sessions/*.jsonl"],
                    "fields": { "title": "title", "text": "message.content", "ts": "timestamp" } }
    }
  ]
}
```

- 内置项来自 `agent_bus.CLIENT_SPECS`（14 个），`origin:"builtin"`，不可删除
- 自定义项来自 `ui_state.json.agents.custom`，`tier:"custom"`
- `available`：`CLIENT_SPECS` 的 `detect_dirs` 存在，或 `mcp_manager._is_available()` 为真，或自定义 `discover.paths` 至少匹配到一个文件
- `session_count`：当前 `agents` 快照里 `source == id` 的条数
- `voice_ready`：`sounds/<id>/` 下至少有 1 个音频文件
- 上限 **50** 个（含内置），超出时 POST 拒绝
- **失败隔离**：单个 Agent 的探测抛异常 → 该项 `available:false`，绝不整体 500

### `POST /api/agents/scan`

扫描本机已有客户端，返回**尚未在目录里**的候选。

```json
{ "ok": true, "candidates": [
    { "id": "cursor", "label": "Cursor", "reason": "发现目录 ~/.cursor", "paths": ["~/.cursor"] }
] }
```

**必须只做目录 `stat`**，不读大文件，单次耗时 < 300ms。

### `POST /api/agents/defs`

```json
{ "action": "add", "def": { "id": "mytool", "label": "MyTool", "short": "MT", "color": "#7cc4fa",
                            "icon": "", "cli_dispatch": false,
                            "discover": { "kind": "jsonl", "paths": ["~/.mytool/sessions/*.jsonl"],
                                          "fields": { "title": "title", "text": "message.content", "ts": "timestamp" } },
                            "avatar": "", "voice_dir": "" } }
```

- `action`: `add` | `update` | `remove`（`remove` 只需 `{ "action": "remove", "id": "mytool" }`）
- `id` 校验 `^[a-z][a-z0-9_-]{1,23}$`；与内置 id 冲突 → 400，提示换名
- `discover.kind`: `jsonl`（按行解析 JSON）| `mtime`（只看最后修改时间）| `none`（纯占位监控）
- `discover.paths`: 支持 `~` 与 `*` 通配，最多 8 条
- `discover.fields`: 点号路径（`a.b.c`），用于从 JSON 里取 `title` / `text` / `ts`
- 返回 `{ "ok": true, "catalog": { 同 GET /api/agents/catalog } }`，并推 SSE `event: ui`
- `remove` 时内置项返回 400；同时清理 `sounds/<id>/` 与 `avatars` 里该 id 的条目**不做自动删除**（避免误删用户素材），仅在响应里提示

### 自定义 Agent 的后端扫描实现（T1）

新增 `AgentCollector._scan_generic(def, now)`：

1. 展开 `paths`（`~` → `Path.home()`，glob）
2. 按 mtime 取最新 20 个文件
3. `kind == "mtime"`：直接用 mtime 与文件名造一条会话
4. `kind == "jsonl"`：
   - 读文件**尾部 64 KB**（不整文件读）→ 按行 `json.loads`
   - 取最后一条成功的行，按 `fields` 点号取值
   - `title` 缺省 → 文件名；`text` 缺省 → `""`；`ts` 缺省 → 文件 mtime（兼容秒/毫秒/ISO 字符串）
5. 产出与内置扫描器**完全同构**的 dict（`id`/`source`/`session`/`name`/`title`/`latest`/`project_path`/`last_active`/`messages`/`tool_calls`/`has_subagent`/`last_action`），`id` 形如 `mytool:<文件名>`
6. 必须走 `self._cached_parse()` 复用缓存，签名 = `(size, mtime)`
7. 任何异常 → 返回 `[]`，记 WARN 一次（同一 Agent 不刷屏）

---

## 5. 立绘与语音

### `POST /api/avatars/manifest`

```json
{ "id": "claude", "fields": { "name": "Claude", "role": "严谨评审官", "accent": "#e88c5a",
                             "pos": "50% 6%", "zoom": 1.24, "cli_dispatch": true,
                             "bubbles": { "working": "…", "waiting": "…", "review": "…",
                                          "stuck": "…", "error": "…", "idle": "…" } } }
```

- 只允许修改上述字段，其余字段保持原值
- `zoom` 夹 0.5~3.0；`accent` 必须是 `#rrggbb`；`bubbles` 的键只接受 6 个状态
- 目标 id 不在 `manifest.characters` 里 → 若来自自定义 Agent 则**新建**条目，否则 400
- 返回 `{ "ok": true, "character": {...} }`，推 SSE `event: ui`

### `POST /api/avatars/upload`

```json
{ "id": "claude", "filename": "claude.webp", "data_b64": "<base64>" }
```

- 扩展名白名单 `.png/.jpg/.jpeg/.webp`，单文件 ≤ 4 MB（解码后字节数判断）
- `filename` 必须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`，且**最终路径必须落在 `avatars/` 内**（服务端 `resolve()` 后做 `is_relative_to` 校验）
- 写入后自动把 `manifest.characters[id].avatar` 设为该文件名
- 累计检查：`avatars/` 目录总量 > 200 MB 时拒绝并提示清理
- 响应 `{ "ok": true, "avatar": "claude.webp", "url": "/avatars/claude.webp" }`

### `POST /api/sounds/upload`

```json
{ "client": "claude", "lang": "zh", "action": "complete", "filename": "complete_1.mp3", "data_b64": "…" }
```

- `client` 必须匹配 `^[a-z][a-z0-9_-]{1,23}$`（允许新 Agent，目录按需创建）
- `lang` 匹配 `^[a-z][a-z0-9_-]{0,7}$`
- `action` ∈ `dispatch|receive|complete|alert`
- 扩展名 ∈ `.mp3/.ogg/.wav/.m4a`，单文件 ≤ 4 MB
- 落盘路径 `sounds/<client>/<lang>/<filename>`，同样做目录越界校验
- 响应 `{ "ok": true, "url": "/sounds/claude/zh/complete_1.mp3", "total": 42 }`

### `GET /api/sounds/prefs`

```json
{ "ok": true, "prefs": { "claude": { "zh": { "complete": "complete_2.mp3" } } } }
```

### `POST /api/sounds/prefs`

```json
{ "client": "claude", "lang": "zh", "action": "complete", "filename": "complete_2.mp3" }
```

- `filename` 为空字符串 → 清除该槽位偏好（回到随机轮播）
- 校验该文件确实存在于 `sounds/<client>/<lang>/`
- 落盘 `sounds/prefs.json`（原子写）

### `POST /api/sounds/delete`

```json
{ "path": "/sounds/claude/zh/complete_2.mp3" }
```

- 只接受以 `/sounds/` 开头的路径；`resolve()` 后必须仍在 `sounds/` 内
- 拒绝删除 `sounds/prefs.json`、`sounds/README.txt`
- 删除成功后，若 `prefs.json` 引用了该文件则一并清除该引用
- 响应 `{ "ok": true, "deleted": "complete_2.mp3" }`

### 前端 `VoiceAgents` 的偏好读取顺序（T2）

1. `sounds/prefs.json` 里 `[client][lang][action]` 指定的文件
2. 该类目下的全部文件随机轮播（现有行为）

---

## 6. SSE 新增事件

在 `/api/stream` 增加：
```
event: ui
data: {"revision": 8, "kind": "layout"}
```
`kind` ∈ `layout` | `agents` | `avatars` | `sounds` | `perf`。前端收到后按需重拉对应接口（不做增量 diff，简单可靠）。

---

## 7. 静态路由新增

```
GET /settings.html   → BASE_DIR / "settings.html"（仿 mcp.html 的现有写法）
```

---

## 8. 性能档（`perf.profile`）

| 值 | 含义 | 前端行为 |
|---|---|---|
| `high` | 全特效 | 现有表现全开 |
| `balanced` | **默认** | 关闭 `backdrop-filter`、保留主要动画、可见性暂停开启 |
| `eco` | 省电 | 只保留 2 个必要动画、关全部 `backdrop-filter` 与重阴影、可见性暂停开启、星轨 15s 才重绘 |

切换入口：设置中心「高级」分区，写 `ui_state.json.perf.profile`，走 `POST /api/ui/state`。

---

## 9. 空转降频（与接口无关，但设置中心要展示状态）

`GET /api/settings` 的 `runtime.idle_mode` / `runtime.idle_seconds` 暴露当前状态：

- 任意 HTTP/SSE 请求刷新 `last_client_ts`
- `idle_seconds > 30` 时进入降频：`hw` 1.0→3.0s、`agent` 3.0→15.0s、`proc` 5.0→20.0s
- 有请求进来 → 立刻退出降频并强制刷新一帧
- 设置项 `perf.idle_throttle`（默认 `true`）可关闭该行为
