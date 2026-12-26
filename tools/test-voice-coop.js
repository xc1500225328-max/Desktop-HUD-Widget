// 语音协作判定回归测试（覆盖 6a1bfd3 基线 + Orca/长任务/同客户端多会话/语义路由/防双播）
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(ROOT, "portrait.html"), "utf8");
const lines = html.split(/\r?\n/);
const start = lines.findIndex((l) => l.startsWith("const VoiceAgents = (() => {"));
if (start < 0) throw new Error("找不到 VoiceAgents 起点");
let end = -1;
for (let i = start + 1; i < lines.length; i++) {
  if (lines[i] === "})();") { end = i; break; }
}
if (end < 0) throw new Error("找不到 VoiceAgents 终点");
const core = lines.slice(start, end + 1).join("\n");

const COOP_IDS = ["antigravity", "claude", "codex", "deepseek", "codebuddy", "doubao"];
const catalog = {};
for (const id of COOP_IDS) {
  catalog[id] = {
    zh: {
      dispatch: ["/sounds/" + id + "/zh/dispatch_1.mp3"],
      receive: ["/sounds/" + id + "/zh/receive_1.mp3"],
      complete: ["/sounds/" + id + "/zh/complete_1.mp3"],
      alert: ["/sounds/" + id + "/zh/alert_1.mp3"],
    },
  };
}

// 可推进的虚拟时钟：仅拦截较长定时器（>= 5000ms，如退场定时器）便于无等待测试 30s / 20min 行为
let clockOffsetMs = 0;
const realDateNow = Date.now.bind(Date);
const FakeDate = Object.assign(
  function (...a) { return a.length ? new Date(...a) : new Date(realDateNow() + clockOffsetMs); },
  Date,
  { now: () => realDateNow() + clockOffsetMs }
);
const longTimers = new Map();
let nextFakeTimerId = 100000;
function wrappedSetTimeout(fn, delay, ...args) {
  if (Number(delay) >= 5000) {
    const id = nextFakeTimerId++;
    longTimers.set(id, { fn, args, due: FakeDate.now() + Number(delay) });
    return id;
  }
  return setTimeout(fn, delay, ...args);
}
function wrappedClearTimeout(id) {
  if (longTimers.has(id)) { longTimers.delete(id); return; }
  clearTimeout(id);
}
function advanceClock(ms) {
  clockOffsetMs += ms;
  const nowTs = FakeDate.now();
  // 循环触发已到期的长定时器（最多 8 轮防死循环）
  for (let round = 0; round < 8; round++) {
    const dueIds = [];
    for (const [id, item] of longTimers.entries()) {
      if (item.due <= nowTs) dueIds.push(id);
    }
    if (!dueIds.length) break;
    for (const id of dueIds) {
      const item = longTimers.get(id);
      if (!item) continue;
      longTimers.delete(id);
      item.fn(...item.args);
    }
  }
}

const heard = [];
const sandbox = {
  console,
  setTimeout: wrappedSetTimeout,
  clearTimeout: wrappedClearTimeout,
  setInterval, clearInterval,
  Date: FakeDate,
  Math, JSON, Object, Array, Set, Map, Number, String,
  isFinite, isNaN, parseFloat, Promise,
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  document: { querySelectorAll: () => [], getElementById: () => null },
  window: {},
  localStorage: {
    _s: {},
    getItem(k) { return k in this._s ? this._s[k] : null; },
    setItem(k, v) { this._s[k] = String(v); },
  },
  Audio: class {
    constructor(u) { this.u = u; this.volume = 1; heard.push(u); }
    play() { const self = this; setTimeout(() => { if (self.onended) self.onended(); }, 0); return Promise.resolve(); }
    pause() {}
  },
  apiUrl: (u) => "http://x" + u,
  getJSON: () => Promise.resolve({ clients: catalog, total: 108, langs: ["zh"], prefs: {} }),
  $: () => ({ textContent: "", dataset: {}, classList: { toggle() {}, add() {}, remove() {} }, innerHTML: "" }),
  esc: (s) => String(s),
  module: { exports: {} },
};
sandbox.global = sandbox;
vm.createContext(sandbox);
vm.runInContext(core + "\nmodule.exports = VoiceAgents;", sandbox);

const VA = sandbox.module.exports;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const snap = (agents) => ({ agents });
const agent = (id, source, status) => ({ id, source, status });
const msg = (id, from, to, tsSec, extra) => Object.assign(
  { id, from_client: from, to_client: to, created_at: tsSec },
  extra || {}
);
const nowSec = () => FakeDate.now() / 1000;

const results = [];
function check(name, cond, extra) {
  results.push({ name, ok: !!cond });
  console.log((cond ? "PASS  " : "FAIL  ") + name + (extra ? "  [" + extra + "]" : ""));
}

(async () => {
  await VA.loadCatalog(true);
  VA.setMode("coop");

  // 1) 单 Agent 反复工作/完成 → 静音
  heard.length = 0;
  VA.observe(snap([agent("deepseek:s1", "deepseek", "idle")]));
  VA.observeMessages({ messages: [msg("m0", "user", "deepseek", nowSec() - 1)] });
  for (let i = 0; i < 3; i++) {
    VA.observe(snap([agent("deepseek:s1", "deepseek", "working")]));
    await sleep(30);
    VA.observe(snap([agent("deepseek:s1", "deepseek", "idle")]));
    await sleep(30);
  }
  await sleep(80);
  check("单个 Agent 反复工作/完成 → 完全静音", heard.length === 0 && !VA.coop, "heard=" + heard.length + " coop=" + VA.coop);

  // 2) 两个客户端并行、无任何消息 → 仍静音
  heard.length = 0;
  VA.observe(snap([agent("deepseek:s2", "deepseek", "idle"), agent("doubao:d2", "doubao", "idle")]));
  for (let i = 0; i < 3; i++) {
    VA.observe(snap([agent("deepseek:s2", "deepseek", "working"), agent("doubao:d2", "doubao", "thinking")]));
    await sleep(30);
    VA.observe(snap([agent("deepseek:s2", "deepseek", "idle"), agent("doubao:d2", "doubao", "idle")]));
    await sleep(30);
  }
  await sleep(80);
  check("两个客户端并行但无协作消息 → 静音", heard.length === 0 && !VA.coop, "heard=" + heard.length + " coop=" + VA.coop);

  // 3) 真实跨 Agent 消息 → 点亮 + 双方播报
  heard.length = 0;
  VA.observeMessages({ messages: [msg("m1", "deepseek", "doubao", nowSec())] });
  await sleep(700);
  check("跨 Agent 派单点亮协作态", VA.coop === true, "coop=" + VA.coop);
  check("派单时 from 播 dispatch、to 播 receive",
    heard.some((u) => u.includes("deepseek/zh/dispatch")) && heard.some((u) => u.includes("doubao/zh/receive")),
    "heard=" + JSON.stringify(heard));

  // 4) 协作成员完成 → complete
  heard.length = 0;
  VA.observe(snap([agent("deepseek:s2", "deepseek", "working"), agent("doubao:d2", "doubao", "working")]));
  await sleep(50);
  VA.observe(snap([agent("deepseek:s2", "deepseek", "idle"), agent("doubao:d2", "doubao", "working")]));
  await sleep(250);
  check("协作参与者完成 → 播 complete", heard.some((u) => u.includes("deepseek/zh/complete")), "heard=" + JSON.stringify(heard));

  // 5) 未参与协作的客户端在协作窗口内 → 静音
  heard.length = 0;
  VA.observe(snap([agent("claude:c1", "claude", "idle"), agent("deepseek:s2", "deepseek", "idle")]));
  await sleep(50);
  VA.observe(snap([agent("claude:c1", "claude", "working"), agent("deepseek:s2", "deepseek", "idle")]));
  await sleep(50);
  VA.observe(snap([agent("claude:c1", "claude", "idle"), agent("deepseek:s2", "deepseek", "idle")]));
  await sleep(250);
  check("未参与协作的客户端在协作窗口内 → 静音", heard.length === 0, "heard=" + JSON.stringify(heard));

  // 6) Agent→user 回信不算协作
  heard.length = 0;
  VA.observeMessages({ messages: [msg("m2", "codex", "user", nowSec())] });
  await sleep(120);
  check("Agent→user 的回信不算协作、不播报", heard.length === 0, "heard=" + JSON.stringify(heard));

  // 7) user→Agent 派单不算协作
  heard.length = 0;
  VA.observeMessages({ messages: [msg("m3", "user", "codex", nowSec())] });
  await sleep(120);
  check("user→Agent 的派单不算协作、不播报", heard.length === 0, "heard=" + JSON.stringify(heard));

  // 8) always 模式不受白名单限制
  VA.setMode("always");
  heard.length = 0;
  VA.observe(snap([agent("codex:x1", "codex", "idle")]));
  await sleep(30);
  VA.observe(snap([agent("codex:x1", "codex", "working")]));
  await sleep(250);
  check("always 模式下不受协作白名单限制", heard.length > 0, "heard=" + JSON.stringify(heard));
  VA.setMode("coop");

  // --- 以下为新增回归用例 ---
  // 先清空前序协作态（推进 40s 且全部 idle）
  VA.observe(snap([agent("deepseek:s2", "deepseek", "idle"), agent("doubao:d2", "doubao", "idle")]));
  advanceClock(40000);
  check("全部参与方静置超 30s 后退出协作态", VA.coop === false, "coop=" + VA.coop);

  // 9) 长任务超过 30s 仍在 working 时保持协作态，完工仍正常播 complete
  heard.length = 0;
  VA.observe(snap([agent("codex:long1", "codex", "idle"), agent("antigravity:coord1", "antigravity", "idle")]));
  VA.observeMessages({
    messages: [msg("m-long-disp", "antigravity", "codex", nowSec(), {
      from: "antigravity:coord1", to: "codex:long1", channel: "orca_orch", event_kind: "dispatch",
    })],
  });
  await sleep(400);
  VA.observe(snap([agent("codex:long1", "codex", "working"), agent("antigravity:coord1", "antigravity", "idle")]));
  await sleep(350);
  heard.length = 0;
  // 推进 90 秒（远超 30s IDLE_EXIT_MS），但 codex:long1 仍在 working
  advanceClock(90000);
  check("长任务运行超 30s 期间保持协作态不提前退场", VA.coop === true, "coop=" + VA.coop);
  // 此时 codex:long1 完工 → 应正常播报 complete
  VA.observe(snap([agent("codex:long1", "codex", "idle"), agent("antigravity:coord1", "antigravity", "idle")]));
  await sleep(350);
  check("长任务超 30s 后完工仍正常播 complete", heard.some((u) => u.includes("codex/zh/complete")), "heard=" + JSON.stringify(heard));
  // 完工后再静置 35s → 应退回静音态
  advanceClock(35000);
  check("长任务完工静置超 30s 后正常退场", VA.coop === false, "coop=" + VA.coop);

  // 10) 同客户端不同会话（AGY 协调者 → AGY Worker）触发协作与语音
  heard.length = 0;
  VA.observeMessages({
    messages: [msg("m-agy-same", "antigravity", "antigravity", nowSec(), {
      from: "antigravity:coord-1", to: "antigravity:worker-2", channel: "orca_orch", event_kind: "dispatch",
    })],
  });
  await sleep(600);
  check("同客户端不同会话（AGY → AGY）点亮协作态", VA.coop === true, "coop=" + VA.coop);
  check("同客户端不同会话（AGY → AGY）播 dispatch 与 receive",
    heard.some((u) => u.includes("antigravity/zh/dispatch")) && heard.some((u) => u.includes("antigravity/zh/receive")),
    "heard=" + JSON.stringify(heard));

  // 10b) 同客户端同会话自发（from === to）仍被拦截
  advanceClock(40000);
  heard.length = 0;
  VA.observeMessages({
    messages: [msg("m-agy-self", "antigravity", "antigravity", nowSec(), {
      from: "antigravity:same-1", to: "antigravity:same-1", channel: "orca_orch", event_kind: "dispatch",
    })],
  });
  await sleep(200);
  check("同客户端同会话自发不触发协作", heard.length === 0 && !VA.coop, "heard=" + JSON.stringify(heard) + " coop=" + VA.coop);

  // 11) worker_done / reply_to 播 complete 而非 dispatch + 与 working→idle 防双播
  heard.length = 0;
  VA.observe(snap([agent("doubao:w9", "doubao", "working"), agent("antigravity:c9", "antigravity", "idle")]));
  VA.observeMessages({
    messages: [msg("m-done-1", "doubao", "antigravity", nowSec(), {
      from: "doubao:w9", to: "antigravity:c9", channel: "orca_orch", event_kind: "complete", reply_to: "orca-d-1",
    })],
  });
  await sleep(400);
  const doneOnlyComplete = heard.filter((u) => u.includes("doubao/zh/complete")).length === 1
    && !heard.some((u) => u.includes("dispatch"))
    && !heard.some((u) => u.includes("receive"));
  check("worker_done / reply_to 播 complete 而非 dispatch/receive", doneOnlyComplete, "heard=" + JSON.stringify(heard));

  // 紧接着 3 秒内 doubao:w9 状态跳变为 idle，不应再次双播 complete
  advanceClock(3000);
  VA.observe(snap([agent("doubao:w9", "doubao", "idle"), agent("antigravity:c9", "antigravity", "idle")]));
  await sleep(300);
  check("complete 消息后短窗口内 working→idle 不双播 complete",
    heard.filter((u) => u.includes("doubao/zh/complete")).length === 1,
    "heard=" + JSON.stringify(heard));

  // 12) silent_voice 消息不出声但维持协作态
  advanceClock(40000);
  heard.length = 0;
  VA.observeMessages({
    messages: [msg("m-silent-1", "antigravity", "codex", nowSec(), {
      from: "antigravity:c10", to: "codex:w10", channel: "orca_orch", event_kind: "status", silent_voice: true,
    })],
  });
  await sleep(300);
  check("silent_voice 消息维持协作态但不发声", VA.coop === true && heard.length === 0, "coop=" + VA.coop + " heard=" + JSON.stringify(heard));

  const failed = results.filter((r) => !r.ok);
  console.log("\n=== " + (results.length - failed.length) + "/" + results.length + " 通过 ===");
  process.exit(failed.length ? 1 : 0);
})();
