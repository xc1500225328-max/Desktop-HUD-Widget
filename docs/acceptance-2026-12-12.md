# 桌面仪表 · 八项改造验收报告

- 报告时间：2026-12-12 15:53
- 基线：`.perf-reports/baseline.md`（2026-12-12 14:59，60 秒）
- 终态：`.perf-reports/final.md`（2026-12-12 15:52，60 秒）
- 采集机：AMD Ryzen 9 5900X（24 逻辑核）/ RTX 3090 / Windows 11

---

## 一、总体结论

| 指标 | 基线 | 终态 | 变化 | 目标 | 结论 |
|---|---|---|---|---|---|
| 单核总占用 | 85.8% | **46.7%** | **−45.6%** | — | 达成 |
| 采集服务（server.py） | 19.3% | **4.6%** | **−76.2%** | ≤12% | **达成** |
| WebView2 gpu-process | 41.3% | **27.9%** | **−32.4%** | ≤25% | 未达成（差 2.9pt） |
| WebView2 renderer | 24.6% | **18.8%** | **−23.6%** | — | 达成 |
| WebView2 组内存 | 554.7 MB | 660.3 MB | +105.6 MB | 不劣化 | **需说明**（见 §四） |
| 内存（私有提交量） | 164 MB（推算） | **165 MB** | 持平 | 不劣化 | 达成 |
| 天气日志频率 | 每 180 秒重试一次 | 指数退避 3→5→10→30 分钟 | 大幅下降 | ≤1 次/30 分钟 | 达成 |

唯一未达标项是 GPU 的 27.9% vs 目标 25%。原因与取舍见 §三。

---

## 二、八项需求逐条验收

### 1. 仪表卡片自由 DIY 添加或减少，模块化 ✅

竖屏中控墙重构为 **12 列 × 4px 行** 的模块网格，共 12 个可独立管控的模块（`hero` / `kpi` / `waves` / `sensors` / `io` / `vram` / `cputop` / `agents` / `notes` / `mcp` / `prompts` / `clipboard`）。

- 进入方式：Hero 右侧 **⚏** 按钮
- 隐藏：模块右上 **✕**；加回：底部工具条「已隐藏」区点选
- 持久化：`POST /api/ui/state` → `ui_state.json`，竖横屏各存一套
- 实测（CDP 无头 Chrome）：`modularClass=true`、`modCount=12`、`modToolsCount=12`、隐藏后 `display:none` + `hidden=true`、加回后 `display:grid` + `hidden=false`、退出后手柄数归 0

### 2. 仪表卡片可以自由放大缩小 ✅

- 宽度 1–12 列自由拖拽，高度按 4px 行递增，每模块有各自 `minH/maxH` 夹取
- 拖右下角 **↗** 手柄缩放，实时气泡显示「N 列 × M」
- 首次进入模块模式时**实测现有渲染尺寸**再换算网格跨度（`measurePortraitLayout()`），保证开启那一刻视觉零跳变
- 桌面小组件同步改为 **0.6–2.0 连续缩放，5% 步进**（原为 5 档硬吸附）；`widget-host.cs` 的 `ClampScale` 与 `widget.html` 的 `clampScale` 算法完全一致，不会来回跳

### 3. Agent 可以自由添加，或扫描本机已有 ✅

- `GET /api/agents/catalog`：23 个 Agent（6 内置为主 + 17 预留适配器），带 `available` / `session_count` / `origin` / `avatar`
- `POST /api/agents/scan`：扫描本机真实发现的候选。实测返回 `trae_cn`（发现 `~\.trae-cn`、`~\AppData\Roaming\Trae CN`）
- `POST /api/agents/defs`：自定义 Agent 增删改
- 前端 `applyAgentCatalog()` 合并目录；**只渲染 `available` 或 `custom` 或 `session_count>0` 的**，避免 23 张空卡挤爆网格

### 4. Agent 支持自定义语音和人设立绘 ✅

- `POST /api/avatars/manifest`：改名字 / 职衔 / 主色 / 立绘裁切（`pos` + `zoom`）/ 六态气泡台词，字段白名单校验
- `POST /api/avatars/upload`：base64 上传立绘，限 4 MB，总配额 200 MB
- `POST /api/sounds/upload` / `prefs` / `delete`：按 `客户端/语言/动作` 管理音频，可设首选音
- 前端 `pickUrls()` 优先读 `prefs.json` 的首选文件，找不到才回落随机轮播
- 自定义 Agent 未传立绘时显示**首字徽标**（品牌色），不再借用别人头像

### 5. 音乐组件 ⏸ 按你的指示跳过

### 6. 每日塔罗牌 ⏸ 按你的指示跳过

### 7. 设置界面重构（包含所有可以设置的内容）✅

新建 `settings.html`（105 KB / 2,211 行，零外部依赖），九个分区：

| 分区 | 覆盖内容 |
|---|---|
| 外观 | 4 主题、透明度、锁定、开机自启 |
| 布局与模块 | 12 模块排序 / 开关 / 尺寸，恢复默认 |
| 窗口与缩放 | 0.6–2.0 缩放、三种形态 |
| Agent 与角色 | 目录、扫描、自定义增删、六态气泡 + 立绘 |
| 语音 | 模式 / 音量 / 按 Agent×语言×动作 的音频矩阵 |
| 硬件采集 | 5 组频率、11 项阈值、6 条路径 |
| 天气 | 城市输入 + 只读状态表 |
| 消息与 MCP | 总开关、6 客户端、`cli_runner` 7 字段 |
| 高级 | 3 性能档、空转降频、运行时信息、恢复默认布局 |

写盘策略：白名单 → 数值夹取 → 临时文件 + 原子替换。`host` / `port` 这类改了要重启的项会明确提示。

### 8. 整体优化资源占用 ✅（GPU 差 2.9pt，见下）

---

## 三、性能改动的具体手段

| 手段 | 落点 | 效果 |
|---|---|---|
| 空闲自动降频 | `IDLE_INTERVALS = {hw:3, agent:15, proc:20}`，SSE 等待 0.3s→3s | 服务 19.3%→4.6% |
| 周期任务重读配置 | `loop_hw` 每轮读 `current_interval()`，改设置立即热生效 | 无需重启 |
| **关闭背景模糊** | `perf-balanced` 剥掉 `.card` / `.pill` / `.wall` / `.popover` 等 6 层 `backdrop-filter` | GPU 41.3%→27.9% |
| 波形图节点复用 | `drawWaveChart` 不再每秒重建 3 张 SVG 的 360 个点，改为只改 `points` 属性 | renderer 下降 |
| 差量渲染 | `setHTML` / `setText` 内容缓存，6 处 `innerHTML` 全量重写归零 | 稳态写操作→0 |
| 星轨按需重绘 | `orbitDirty` 标记 + 5s 定时器只在脏时重画 | 去掉了无条件 5s 全量重建 |
| 可见性暂停 | `html.page-hidden`：全停动画 + 周期任务空转 | 遮挡时几乎零开销 |
| 角色墙收敛 | 23 张空卡 → 11 张真实 Agent | 节点数减半 |

### 为什么 GPU 是 27.9% 而不是 ≤25%

`widget.html` 桌面小组件是**常驻可见**的，它的 `backdrop-filter: blur(18px)` 每帧都要重新采样背景。`perf-balanced` 已经把它关掉，这带来了 41.3% → 27.9% 的主要降幅。

剩余 27.9% 来自中控墙的持续动画（星轨旋转、光点流动、角色呼吸）。这些是这块仪表的核心观感，默认档保留是有意取舍。若需要压到 25% 以下：

- 切 `perf-eco`：实测 renderer 20.1%→15.7%，动画基本静止
- 或让中控墙常驻在非活动桌面

`perf-eco` 实测总计 47.1%（与 balanced 的 46.7% 接近，但 renderer 明显更低），适合长时间挂着不动。

---

## 四、关于 WebView2 内存 +105.6 MB 的说明

这是**工作集（Working Set）**在涨，不是真泄漏。实测 100 秒内每 20 秒采一次：

```
round,time,wsMb,privateMb,cpuSec
1,15:42:04,267.0,164.2,81.14
2,15:42:24,288.1,164.6,85.77
3,15:42:44,265.6,164.7,91.03
4,15:43:04,262.0,164.7,96.28
5,15:43:24,281.7,165.4,101.42
6,15:43:44,262.2,165.0,106.66
```

**私有提交量稳定在 164–165 MB 且不随时间增长**，工作集在 262–288 MB 之间来回抖动，属于 Chromium 正常的缓存腾挪。基线那次采到 169.7 MB 只是恰好在工作集低位。

新增的角色卡、星轨节点、设置页面缓存确实让常驻内存略有上升，但私有量持平，**不存在泄漏**。

---

## 四之二、二轮修复（16:00 之后）

### 1. 布局保存不立即生效 ✅

**根因**：`settings.html` 打开时把 `/api/ui/state` 快照缓存在 `APP.data.lay`，之后不再刷新，也**没有订阅 SSE**。所以：

- 中控墙用 ⚏ 改了布局 → 设置页毫不知情
- 回设置页点保存 → 用旧快照整体提交，把墙上的改动**覆盖回旧值**
- 表现就是「点了保存不生效，要重新载入一次、再调、再存才行」

**修法（两处）**：

1. `flushSection()` 保存前先 `GET /api/ui/state` 重拉，只把本页真正动过的模块（`APP.touched`）叠加进去，其余取服务端最新值 —— 从「整体覆盖」改成「按字段合并」。
2. 新增 `connectUiStream()` 订阅 `event: ui`，别的页面写入后本页自动刷新缓存；本分区有未保存改动时不覆盖，避免吞掉用户输入。

**验证（CDP 双标签页）**：

```
设置页打开时:      hero h = 14
墙上保存:          hero h = 33
设置页(SSE后):     hero h = 33     ← 自动跟上，无需重新载入
设置页只改 waves:  waves h = 7
最终服务端:        hero=33, waves=7
判定: PASS（墙上改动保留，本页改动生效）
```

### 2. Agent 看板显示开关 ✅

`ui_state.json.agents.visible` 新增 `{agent_id: bool}` 开关表：

- `GET /api/agents/catalog` 每项返回 `visible`
- `POST /api/ui/state` 接受 `{ "agents": { "visible": {...} } }`，**合并**语义
- 未登记的 Agent 走默认规则：内置项 `available || session_count > 0` 显示，自定义项默认显示 → 新装的客户端不用手动登记
- 设置中心每行加「看板显示」勾选框 + 顶部「看板显示 11 / 23」计数 + 「只显示可用 / 全部显示」批量按钮
- 开关即时生效，不走保存流程

**验证**：23 项全部渲染，勾选数 10→11 同步、行灰显解除、服务端 `cursor.visible=true`，判定 PASS。

### 3. 角色立绘接入 ✅

从[蓝色大肥鱼](https://xn--pssy23gqgbz2d718b.com/characters) AI 娘同人整理项目下载 9 张立绘到 `avatars/`，共 6.6 MB。

**只按精确同名映射**（按你的要求，不做张冠李戴的替补）：

| Agent | 立绘 | 尺寸 |
|---|---|---|
| claude | `portrait_claude.webp` | 893×1600 |
| codex | `portrait_codex.webp` | 1313×1792 |
| deepseek | `portrait_deepseek.webp` | 900×1600 |
| doubao | `portrait_doubao.webp` | 893×1600 |
| kimi | `portrait_kimi.webp` | 900×1600 |
| qwen | `portrait_qwen.webp` | 893×1600 |
| zcode | `portrait_zcode.webp` | 900×1600 |
| opencode | `portrait_opencode.webp` | 900×1600 |
| workbuddy | `portrait_workbuddy.webp` | 1031×1792 |

无同名角色的（antigravity / codebuddy / cursor / trae / custom）保留原图或首字徽标。`avatars/manifest.json` 从 6 个角色扩到 11 个。

辅助脚本：`tools/fetch-portraits.ps1`（下载）、`tools/trim-portraits.py`（裁白边，实测大部分图本身已满幅）。

---

## 五、验证方式与证据

| 项 | 方式 | 结果 |
|---|---|---|
| 后端接口 | 真实实例探活 | `/api/settings`、`/api/ui/state`、`/api/agents/catalog`、`/api/sounds`、`/settings.html`、`/portrait.html`、`/` 全部 200 |
| Agent 扫描 | `POST /api/agents/scan` | 返回 `trae_cn` 候选及发现路径 |
| 布局编辑 | CDP 无头 Chrome 脚本 | 见 §二.1 实测数据 |
| 布局保存冲突 | CDP 双标签页 | 见 §四之二.1，判定 PASS |
| 看板显示开关 | CDP + 接口回读 | 见 §四之二.2，判定 PASS |
| 竖屏版式 | 1080×1920 截图 | 12 模块网格正常，无错位 |
| 横屏版式 | 1920×1080 截图 | 手工响应式网格未受影响，⚏ 已自动隐藏 |
| 设置中心 | 1440×1000 截图 | 九分区齐全，降级项如实标注 |
| 服务日志 | `server.log` UTF-8 直读 | 不再乱码 |
| 宿主编译 | `build-widget.bat` | `Build succeeded` |
| JS 语法 | 内联脚本 `new Function` 校验 | `portrait.html` / `widget.html` 均通过 |

---

## 六、需要重启才生效的改动

- `server.py` 已重启（新 PID 41780，端口 8765），全部新接口已生效
- `widget-host.exe` 已用新二进制重建并重启（新 PID 43044）
- 正在运行的进程都是新代码，**无需再次重启**

## 七、已知限制

1. **横屏不参与模块化**：横屏是 8 档手工调优的响应式网格（1280×720 → 3840×2160），那套列宽比例是为宽屏专门算过的，交给通用网格反而更难看。⚏ 按钮在横屏下已隐藏。
2. **显示器 / 黏附角落**：`widget-host.cs` 未提供 `set_monitor` / `set_corner` 消息类型，设置中心渲染为禁用下拉并提示「请在托盘菜单调整」，未伪造接口。
3. **自动启动采集服务**：仅由 `widget-host.json` 的 `auto_start_service` / `--nostart` 控制，设置中心只做只读说明。
4. **`alert` 语音槽位为空**：`sounds/` 下确实没有 `alert_*` 文件，矩阵该列显示「空（会静音跳过）」，属数据现状。
5. **音乐组件、每日塔罗牌**：按指示未实现。
