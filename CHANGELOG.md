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
| #003 | 2026-12-16 13:35 | 星轨节点位置固定槽位 + 弧线绕开星核 | `portrait.html` |
| #002 | 2026-12-16 12:50 | 豆包 CLI 会话扫描补充 CLI 根 + MCP 端口自动解析 | `server.py`、`mcp_bridge.py`、`agent_bus.py` |
| #001 | 2026-12-16 13:35 | 建立本变更记录机制 | `CHANGELOG.md` |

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
