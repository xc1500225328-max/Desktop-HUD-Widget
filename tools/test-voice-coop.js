// 语音协作判定回归测试（临时脚本，测完删除）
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

const heard = [];
const sandbox = {
  console,
  setTimeout, clearTimeout, setInterval, clearInterval,
  Date, Math, JSON, Object, Array, Set, Map, Number, String,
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
const msg = (id, from, to, tsSec) => ({ id, from_client: from, to_client: to, created_at: tsSec });
const nowSec = () => Date.now() / 1000;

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

  // 2) 两个客户端并行、无任何消息 → 仍静音（本次修复核心）
  heard.length = 0;
  VA.observe(snap([agent("deepseek:s2", "deepseek", "idle"), agent("doubao:d2", "doubao", "idle")]));
  for (let i = 0; i < 3; i++) {
    VA.observe(snap([agent("deepseek:s2", "deepseek", "working"), agent("doubao:d2", "doubao", "thinking")]));
    await sleep(30);
    VA.observe(snap([agent("deepseek:s2", "deepseek", "idle"), agent("doubao:d2", "doubao", "idle")]));
    await sleep(30);
  }
  await sleep(80);
  check("两个客户端并行但无协作消息 → 静音（本次修复核心）", heard.length === 0 && !VA.coop, "heard=" + heard.length + " coop=" + VA.coop);

  // 3) 真实跨 Agent 消息 → 点亮 + 双方播报
  heard.length = 0;
  VA.observeMessages({ messages: [msg("m1", "deepseek", "doubao", nowSec())] });
  await sleep(900);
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

  const failed = results.filter((r) => !r.ok);
  console.log("\n=== " + (results.length - failed.length) + "/" + results.length + " 通过 ===");
  process.exit(failed.length ? 1 : 0);
})();
