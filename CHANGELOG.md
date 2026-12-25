# 变更记录

本文件记录**桌面仪表**的每一次代码改动，用于后期查阅、回溯与交接。

## 记录约定

- **一条改动一个条目**，按时间倒序排列（最新的在最上面）。
- 每条必须写清四件事：**日期时间**、**改了什么文件**、**为什么改（根因/背景）**、**怎么验证的**。
- 涉及根因的，把关键证据（实测数字、日志片段、坐标对比）一并留下，方便日后复查。
- 条目编号格式 `#NNN`，连续递增，不重复使用。
- 只记录「实际发生了的改动」，猜测和待办写进文末的「已知问题」区。

## 索引

| 编号 | 日期 | 摘要 | 涉及文件 |
| --- | --- | --- | --- |
| #006 | 2026-12-19 17:22 | 采集服务改用 pythonw 启动，并把服务默认端口和全部连接入口同步为 8780 | 宿主、服务、网页、MCP、启动/停止脚本、文档 |
| #005 | 2026-12-17 11:20 | 修复「未协同也播报」：协作态改由真实跨 Agent 消息驱动 | `portrait.html`、`tools/test-voice-coop.js` |
| #004 | 2026-12-16 13:43 | 合并 PR #1 并发布 v1.5.3 | `CHANGELOG.md`、`.gitignore` 等 6 文件 |
| #003 | 2026-12-16 13:35 | 星轨节点位置固定槽位 + 弧线绕开星核 | `portrait.html` |
| #002 | 2026-12-16 12:50 | 豆包 CLI 会话扫描补充 CLI 根 + MCP 端口自动解析 | `server.py`、`mcp_bridge.py`、`agent_bus.py` |
| #001 | 2026-12-16 13:35 | 建立本变更记录机制 | `CHANGELOG.md` |

---

## #006 · 2026-12-19 17:22 · 采集服务改用 pythonw 启动 + 端口改 8780

**涉及文件**：`widget-host.cs`、`widget-host.exe`、`server.py`、`start.bat`、`stop.bat`、`config.json`、`widget-host.json`、`dashboard.html`、`portrait.html`、`widget.html`、`settings.html`、`mcp.html`、`mcp_bridge.py`、`agent_bus.py`、`claude_inbox_hook.py`、`README.md`、`docs/settings-api.md`、`docs/webview2-low-integrity-0x800700AA.md`
**备份目录**：`.backup-pythonw-20261219-154737`（配置与源码）
**编译前二进制备份**：`widget-host.exe.pre-pythonw-20261219-172033.bak`

### 现象

桌面仪表「莫名其妙重启」：界面先切到本地兜底页，4~6 秒后自动恢复。

### 根因

宿主 `widget-host.exe` 并没有崩溃，是后端采集服务 `server.py`（`python.exe`）被**外部强杀**，宿主的看门狗（3 秒一次探活，连续 2 次失败）再把它拉起来。

`server.py` 的 `sys.excepthook` / `threading.excepthook` 都正常，日志里既无 `ERROR`、无 traceback、也无「进程退出 pid=」，说明不是自崩，而是被直接终止。

时间上与 **BoreManager（B1CG 资源库管理器）** 启动强相关 —— 它注册 HttpService（`http://localhost:10086/`，System 日志 HttpService Id 111/113）后约 7~9 秒，仪表必定离线：

| BoreManager 注册 HttpService | 仪表离线 | 服务重新就绪 |
| --- | --- | --- |
| 12/14 11:10:31 | 11:10:40 | 11:10:47 |
| 12/14 15:20:50 | 15:20:57 | 15:21:04 |
| 12/15 15:12:16 | 15:12:23 | 15:12:29 |
| 12/19 12:46:29 | 12:46:36 | 12:46:43 |
| 12/19 14:21:27 | 14:21:34 | 14:21:40 |
| 12/19 15:32:48 | 15:32:55 | 15:33:01 |

反编译 `BoreManager.App.exe`（ilspycmd）后在 `BoreManager.App.Helper.CheckImageSearchHelper` 找到成因：

- `StopService()` 与 `IfAutomaticEnable()` 都会 `Process.GetProcesses()` → 按 `Process.ProcessName == "python"` 过滤 → `ForEach(Process.Kill)`；
- 它的本意只是清理自己的搜图服务（`FDA\python.exe main.py`，端口 8085），但过滤条件是**按进程名全机匹配**，因此把本机所有 `python.exe` 一并杀掉。

关键佐证：6 次事件中 **`python.exe` 全灭、`pythonw.exe` 全活**（`seedance-gateway` 的 2 个、`NJ4 mock` 的 1 个 pythonw 进程从 13:41 起一次都没被杀）。因为 `pythonw.exe` 的 `ProcessName` 是 `pythonw`，不等于 `python`，不在匹配范围内。

### 改动

1. `widget-host.cs` — 源码启动分支优先尝试 `pyw -3.12`、`pyw -3`、`pythonw`，再回退至 `py`/`python`；当前机器实测走 `pyw -3.12`，实际服务进程为 `pythonw.exe`。原有 `server.exe` 优先分支保留。
2. `start.bat` — 先用控制台 Python 验证 `psutil`，再优先调用 `pyw.exe`；不可用时寻找匹配解释器目录内的 `pythonw.exe`，最后回退控制台 Python。
3. 服务默认端口从 8765 改为 **8780**：`server.py`、`config.json`、宿主设置和宿主探测回退值均同步。
4. 页面/API 默认地址、MCP bridge、Agent bus、Claude hook、停止脚本及 README/API/故障排查文档也同步到 8780；保留历史变更和验收记录中的旧端口。

### 验证

- 用项目所需的 .NET Framework `csc.exe` 参数重新编译宿主成功；旧版另存为 `widget-host.exe.pre-pythonw-20261219-172033.bak`。
- 独立运行 `start.bat` 实测由 `pyw.exe -3.12` 启动，服务进程是 `pythonw.exe`；8780 监听归属该进程，`/api/summary` 返回 HTTP 200。
- 重新启动宿主后，`widget-host.log` 记录 WebView2 导航至 8780。用 `stop.bat` 停止服务后，宿主看门狗再次以 `pythonw.exe` 拉起服务；恢复后 HTTP 200。
- `config.json` / `widget-host.json` 可解析，Python 修改文件通过语法编译检查；`mcp_bridge.resolve_api()` 解析为 8780，`agent_bus` 可导入。
- 操作时 BoreManager 未运行，因此未声称通过 BoreManager 并行运行验证；仍需其实际启动时观察服务是否保持在线。

### 已知问题

- BoreManager 的触发入口未完全定位（程序做了控制流混淆，且走 MVVM 命令绑定），无法确认它究竟在哪个初始化步骤调用 `StopService()`。
- 12/15 21:07~21:27、12/16 12:48/12:53/17:04 等几次离线**没有**对应的 BoreManager 启动记录，尚未闭环解释。
- 宿主保留 `python.exe` 兜底；若机器缺少 `pyw`/`pythonw`，仍可能回退到可被按进程名清理的解释器。
- 本次没有在 BoreManager 正在运行时做并行回归测试；仍需观察其后续启动时服务是否稳定。

---

## #005 · 2026-12-17 11:20 · 修复「没协同也播报」

**涉及文件**：`portrait.html`、`tools/test-voice-coop.js`（新增）

### 现象

开关是 `coop · 仅协作事件播报`，用户并没有做多 Agent 协同（只是分别在不同窗口跟不同 Agent 对话），仍然会触发语音播报，而且一旦响过就长时间停不下来。

### 根因

「协作态」被实现成了「并发态」：

| 位置 | 原逻辑 | 问题 |
| --- | --- | --- |
| `observe()` | `if (workingClients.size >= 2) enterCoop(...)` | 只要两个不同客户端**同时**处于 working/thinking 就点亮协作态，与是否互相发消息无关 |
| `observe()` 首屏 | `if (!primed && workingClients.size >= 2) enterCoop(...)` | 刷新页面瞬间撞上两个客户端在跑就开局点灯 |
| `maybeExitCoop()` | `if (participants >= 2 \|\| coopClients.size > 0) return;` | 退出条件几乎不成立 |
| `observe()` 末尾 | 每轮用 `liveClients` 全量回填 `coopClients` | `isLive()` 含 `waiting`/`stuck`，按 `ended_minutes: 30` 可让协作态吊住半小时 |

用户只要有过一次并发、或一条跨客户端消息，之后 30 分钟内任意会话跳变都会发声。

### 改法

| 改动 | 说明 |
| --- | --- |
| 删除「≥2 客户端并行」进入判据 | 进入只认真实跨 Agent 消息；并发不再等于协作 |
| `enterCoop(reason, clients)` | 只把消息的 `from`/`to` 双方加入 `coopClients` 白名单 |
| `speak()` 增加白名单校验 | `mode === "coop"` 时，未参与本次协作的客户端一律静音 |
| 退出改为固定窗口 | 记录 `lastCrossAt`，最后一次协作后静置 `IDLE_EXIT_MS`（30s）即 `exitCoopNow()` 清空白名单 |
| 首屏 priming 不点灯 | 历史快照只建基线 |
| `observeMessages` 过滤 `to === "user"` | Agent 回信给用户不算协作（原来只挡了 `from === "user"`） |
| 清理死代码 | 移除 `participants` / `isWorking()` / `isLive()` |

### 验证

新增 `tools/test-voice-coop.js`，用 `vm` 抽出 `VoiceAgents` 模块并在假 Audio 环境下跑回归，`node tools/test-voice-coop.js` 结果 9/9 通过：

| 用例 | 结果 |
| --- | --- |
| 单个 Agent 反复工作/完成 | 静音，`coop=false` |
| 两个客户端并行但无协作消息 | **静音（本次修复核心）** |
| 真实跨 Agent 派单 | 点亮协作态，`from` 播 dispatch、`to` 播 receive |
| 协作参与者完成 | 播 complete |
| 未参与协作的客户端在协作窗口内 | 静音 |
| `Agent → user` 回信 | 不算协作、不播报 |
| `user → Agent` 派单 | 不算协作、不播报 |
| `always` 模式 | 不受白名单限制，照常全量播报 |

同时 `node --check` 校验 `portrait.html` 内联脚本语法通过。

### 协作语义（2026-12-17 确认，用户拍板）

协作态只由**两个 Agent 之间**的消息点亮，与用户本人是否派单无关：

| 场景 | `from_client` | 是否播报 |
| --- | --- | --- |
| Agent 用 MCP 给别的 CLI 派单（如 DSH → Claude） | 发起方 Agent（`deepseek`） | ✅ 双方进白名单，dispatch/receive/complete 都响 |
| 用户在仪表盘点派单（`dispatch_task` 无 caller） | `user`（`agent_bus.py:1580` 写死） | ❌ 静音 |
| Agent 干完回话给用户 | `user` 为接收方 | ❌ 静音 |

关键区分：`dispatch_task` 的 `caller` 是否为空（`mcp_bridge.py:486` 透传）。Agent 经 MCP 调用时 `detect_caller` 会从环境变量或 `_meta` 认出身份，因此走真实身份分支；用户手动点单没有 caller，退化为 `user`。用户明确选择「保持现状，只有 Agent 之间互发才响」，故 `observeMessages` 里的 `from === "user"` / `to === "user"` 两道过滤保持不变。

---

## #004 · 2026-12-16 13:43 · 合并 PR #1 并发布 v1.5.3

**涉及文件**：`.gitignore`、`CHANGELOG.md`、`agent_bus.py`、`mcp_bridge.py`、`portrait.html`、`server.py`

### 做了什么

把 #002、#003 两个改动打成一个变更请求，走完「分支 → PR → 合并 → 打 tag → 自动发布」的完整流程。

### 流程与结果

| 步骤 | 结果 |
| --- | --- |
| 分支 | `fix/orbit-stable-slots-and-hub-clearance` |
| 提交 | `846fe06`，6 文件 +491/−41 |
| PR | [#1](https://github.com/xc1500225328-max/Desktop-HUD-Widget/pull/1) → 已合并，merge commit `63bd6d6` |
| Tag | `v1.5.3`（annotated，指向 `63bd6d6`） |
| 构建 | GitHub Actions run `49728532395`，51 秒成功 |
| Release | [桌面仪表 便携版 v1.5.3](https://github.com/xc1500225328-max/Desktop-HUD-Widget/releases/tag/v1.5.3) |

产物：`DesktopHUD-Portable.exe`，18,259,279 字节（约 18.26 MB），sha256 `079740bff090b3852049be5a0d4da3a3523fb49a85aa61fb27b98ca1908d6e89`。

### 版本号选择

定为 `v1.5.3` 而非 minor/major：本次是两处 bug 修复，无破坏性变更，符合项目既有的 patch 递增惯例（`v1.2.0→v1.2.1→v1.2.2`、`v1.3.0→v1.3.1`）。

### 发布链路（备忘）

`.github/workflows/build-portable.yml` 第 4-7 行：**推送 `v*` tag 会自动触发构建并创建 Release**，不是只构建不出包。

```yaml
on:
  push:
    tags:
      - 'v*'
```

想只构建、不出正式 Release，要用 `workflow_dispatch` 手动触发（`release` 输入默认 `false`）。

因此发版前必须确认：**tag 要打在 main 的 HEAD 上，且 PR 已合并**，否则发布出去的便携版会基于未合并代码。

### 处理过的一个细节

`channels/` 目录被加入 `.gitignore` 并排除在提交外——它是 MCP 投递队列，内含真实消息正文与会话 ID：

```json
{"text": "[桌面仪表 · from doubao · 豆包 CLI · ...]OK", "session_id": "..."}
```

属运行时数据，不应进版本库。

### 遗留

`avatars/portrait_gpt.webp`（237 KB）未提交：全仓搜索 `.py`/`.html`/`.cs` 无任何代码引用它，且与本批改动无关，待确认用途后再决定是否单独提交。

---

## #003 · 2026-12-16 13:35 · 星轨节点位置固定槽位 + 弧线绕开星核

**涉及文件**：`portrait.html`

### 背景

用户反馈星轨上两个问题：

1. 几个 agent 在星轨中的位置会不断变化。
2. 经过中间 MCP 星星联通时，会出现双线重叠。

### 根因

**问题1 — 位置跳变**

`portrait.html` 里 `buildOrbitModel()` 末尾（原 L3644）先按 `rank` 排序：

```js
nodes.sort((a, b) => (b.rank - a.rank) || a.id.localeCompare(b.id));
```

`rank` 的计算（原 L3627）包含瞬时状态：

```js
n.rank = (isEx ? 400 : isOn ? 300 : isLk ? 200 : 100)
  + (n.working * 25) + (n.activeSessions * 10) + (n.unread * 15) + (n.available ? 5 : 0);
```

随后 `renderOrbit()`（原 L3740-3743）拿**排序后的索引**去分配角度槽位：

```js
const innerAngles = INNER_ANGLES[innerNodes.length] || INNER_ANGLES[6];
innerNodes.forEach((n, idx) => {
  const p = orbitPoint(cx, cy, rx1, ry1, innerAngles[idx]);
```

也就是说：**谁收到消息、谁在忙、谁有未读，谁的 rank 就变，然后整个星图重排一次。**

实测对照（同一台机器，仅差一轮 bus 消息）：

| 节点 | 消息前 | 消息后 |
| --- | --- | --- |
| 豆包 | (342, 179) | (342, 82) |
| DSH | (342, 82) | (661, 82) |
| Codex | (661, 82) | (342, 179) |

**问题2 — 双线重叠**

双向互通时会画两条弧。旧代码（原 L3929-3958）只靠 `bend`（弯曲量）分开两条弧，但二次贝塞尔曲线的顶点在 `t=0.5` 处、偏移量恰好是 `bend/2`，算下来顶点距星核中心只有约 35px。而**星核光晕半径是 54px**，所以其中一条弧直接盖在星核与光晕上。

实测路径（修复前）：

```
Q 501.5 165.9   ← 顶点 y=165.9，星核中心 y=130，压在星核下方
Q 501.5 14.0    ← 顶点 y=14.0
```

### 改动

**1. 新增固定槽位常量**（`STABLE_SLOT_ORDER`，紧邻 `OUTER_ANGLES_POOL`）

```js
// 星轨槽位固定顺序：只由客户端 id 决定，不受消息/在线状态影响。
// 未列出的客户端会按 id 字典序追加到末尾，因此新增客户端不会挤动已有节点。
const STABLE_SLOT_ORDER = [
  "deepseek", "doubao", "codex", "claude",
  "codebuddy", "antigravity", "cursor", "trae", "wb",
];
```

**2. 槽位分配改为按此顺序排序**（替换原 `linkedAll` / `observedAll` 两行）

```js
const stableKey = (n) => {
  const preset = STABLE_SLOT_ORDER.indexOf(n.id);
  return preset >= 0 ? preset : STABLE_SLOT_ORDER.length;
};
const bySlot = (a, b) => (stableKey(a) - stableKey(b)) || a.id.localeCompare(b.id);
const linkedAll = model.nodes.filter((n) => n.tier !== "observed").sort(bySlot);
const observedAll = model.nodes.filter((n) => n.tier === "observed").sort(bySlot);
```

**3. 重写弧线弯曲量计算**（替换原 `nearHub` / `bend` / `dir` 整段）

新逻辑分三步：

- `roomOf(sgn)` — 先算沿法线方向到 stage 四边还剩多少空间；
- `apexDist(sgn, b)` — 抛物线顶点距星核的距离，保证 ≥ `HUB_CLEAR = 62px`；
- 一律选**背离星核**的一侧弯；双向时外侧那条再外扩（`+22px` 或 `×1.6`，受可用空间约束），用 `r.key` 字典序决定谁在外侧，**结果与渲染顺序无关**。

```js
const HUB_CLEAR = 62;
const apexOf = (sgn, b) => ({
  x: mx + nx * b * sgn * 0.5,
  y: my + ny * b * sgn * 0.5,
});
const apexDist = (sgn, b) => {
  const a = apexOf(sgn, b);
  return Math.hypot(a.x - cx, a.y - cy);
};

const roomOf = (sgn) => { /* 计算沿法线可用空间，钳到 stage 内 */ };

const baseBend = Math.min(46, Math.max(22, len * 0.16));
const sgnUp = apexDist(1, baseBend) >= apexDist(-1, baseBend) ? 1 : -1;
const room = roomOf(sgnUp);
let bend = Math.min(baseBend, room);
if (bend < 14) bend = Math.max(10, room);

for (let guard = 0; guard < 16 && apexDist(sgnUp, bend) < HUB_CLEAR && bend + 6 <= room; guard += 1) {
  bend += 6;
}
const sgn = sgnUp;

if (hasRev && r.key > `${r.to}->${r.from}`) {
  bend = Math.min(room, Math.max(bend + 22, bend * 1.6));
}
```

### 验证

**语法**：提取 `<script>` 块跑 `node --check`，通过。

**位置稳定性**（同一页面，发消息前后各探测一次坐标）：

| 节点 | 修复前（消息前后） | 修复后（消息前后） |
| --- | --- | --- |
| 豆包 | (342,179) → (342,82) 跳变 | (661,82) → (661,82) 稳定 |
| DSH | (342,82) → (661,82) 跳变 | (342,82) → (342,82) 稳定 |
| Codex | (661,82) → (342,179) 跳变 | (787,130) → (787,130) 稳定 |

**弧线分离**：

```
修复前  Q 501.5 165.9  /  Q 501.5 14.0    （一条压过星核，间距被星核割裂）
修复后  Q 501.5 44.7   /  Q 501.5 58.5    （都在星核上方，间距 13.8px）
```

星核中心 y=130，光晕顶 y=76，两条弧顶点（44.7 / 58.5）均在光晕之外。

**探测方法**：`.build/probe-orbit.mjs`，用 CDP 在 1112×2008 下读 `.onode` 的 `left/top` 与 `path[d]`，并裁切 2× 高清图。

### 生效方式

服务端会即时返回新 `portrait.html`（已验证 `STABLE_SLOT_ORDER` 与 `HUB_CLEAR` 在响应中、旧 `nearHub` 已消失），但**运行中的挂件进程内存里仍是旧页面**，需在挂件上右键 →「↻ 重新加载界面」或托盘菜单同项才会生效。

---

## #002 · 2026-12-16 12:50 · 豆包 CLI 会话扫描补充 CLI 根 + MCP 端口自动解析

**涉及文件**：`server.py`、`mcp_bridge.py`、`agent_bus.py`

### 背景

用户反馈：用 DSH 调用豆包 CLI 做了任务，但桌面仪表没显示这个状态；MCP `list_sessions` 超时。

### 根因与改动

**1. `server.py` — 会话扫描只覆盖桌面版根目录**

新增 `doubao_session_roots()`，同时发现两个根：

- 桌面版：`%LOCALAPPDATA%\Doubao\User Data\Default\.doubao\agent_mode\workspace\.sessions`
- CLI：`%LOCALAPPDATA%\doubao_cli\agent_mode\workspace\.sessions`（含账号子目录 glob）

`_scan_doubao()` 改为遍历全部根并去重。

关键坑：新增 `_doubao_roots()` 区分「自动填充」与「用户手工覆盖」。因为 `load_config` 会把首个候选根写进配置，若后续判定为手工覆盖，CLI 根就永远进不来。

**2. `mcp_bridge.py` — 端口写死**

新增 `resolve_api()`，优先级：显式参数 > 环境变量 > `server.port` > `config.json` > 8765。新增 `_read_server_port()`、`_read_config_port()`；`BridgeState` 增加 `pinned` 与 `_relocate()` 支持运行期重定位。

（当时 8765 被百度输入法 `baidupinyin.exe` 占用，服务实跑在 8767。）

**3. `agent_bus.py` — 可达性判定误伤 CLI 会话**

原判定 `sid.count(":") >= 2` 会把 CLI 会话误判成桌面对话，改为按 `doubao:chat:` 前缀判定。

### 验证

- doubao 条目 11 → 15，当天 12:39 的「河南博物院」会话可见；
- MCP `list_sessions` 从超时变为正常返回。

---

## #001 · 2026-12-16 13:35 · 建立本变更记录机制

**涉及文件**：`CHANGELOG.md`（新增）

按用户要求建立：此后每次代码改动都在本文件留档，便于后期查阅。

---

## 已知问题（尚未处理）

| 发现时间 | 问题 | 现状 |
| --- | --- | --- |
| 2026-12-16 13:00 | 挂件 `scale=1.45` 时真实 CSS 视口约 767×1385，页面内容总高 2009 > 1347，`.mcp-panel` 的 `top=1267`，整块星轨掉到首屏之外，需滚动才能看见（星轨本身渲染正常，`orbit-stage` 高 258px）。 | 未修。修法方向：给竖屏窄视口补 `data-vp="compact"` 的 `.mcp-panel` 最小高度规则，或调整 `.wall` 网格行高分配。 |
| 2026-12-16 13:20 | CodeBuddy CLI 默认模型 `hy4-preview` 在本机账号不存在（报 `400 model ... service info not found`），派单需显式加 `--model`（如 `hy4std`、`deepseek-v4.1-flash`）。星轨照常点亮，只是回程内容是报错文本。 | 属 CodeBuddy 侧配置，非本项目 bug。 |

## 排查备忘

- **星轨不亮 ≠ 渲染故障**：星轨靠总线消息画连线，消息必须经 `agent_bus.start_session()`（即 `dispatch_task`）才写入。直接拉起 `doubao.exe` 等 CLI 进程会绕过总线，星轨必然空白，此时 `/api/msg/history` 里也不会有对应记录。
- 快速自查：`Invoke-RestMethod 'http://127.0.0.1:<port>/api/msg/history'`，看 `from_client`/`to_client` 是否有目标客户端。
- 服务实跑端口写在 `server.port`，不一定等于 8765（可能被其他程序占用而回退）。
- 改了 `portrait.html` 后，**必须让挂件重载界面**（右键 →「↻ 重新加载界面」或托盘菜单同项）才生效；服务端会立刻返回新内容，但挂件进程内存里仍是旧页面。
- 星轨槽位顺序改动的入口是 `STABLE_SLOT_ORDER`（`portrait.html`，紧邻 `OUTER_ANGLES_POOL`）。想让某个 agent 换位置，改这个数组即可，**不要**去动 `rank` 排序——那个排序服务于其他用途，拿它定坐标正是 #003 修掉的 bug。

## 发布记录

| 版本 | 日期 | 内容 | Release |
| --- | --- | --- | --- |
| v1.5.3 | 2026-12-16 | 星轨位置稳定 + 弧线绕开星核；豆包 CLI 会话扫描；MCP 端口自动解析 | [链接](https://github.com/xc1500225328-max/Desktop-HUD-Widget/releases/tag/v1.5.3) |
| v1.5.2 | 2026-12-15 | 重置打包产物完整性级别，避免 WebView2 0x800700AA | — |
| v1.5.1 | 2026-12-15 | 宿主改用优雅退出，避免强杀损坏 WebView2 数据目录 | — |

**当前线上版本**：`v1.5.3`（tag 指向 `63bd6d6`）。

