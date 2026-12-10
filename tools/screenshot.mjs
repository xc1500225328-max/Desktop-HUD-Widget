#!/usr/bin/env node
/**
 * 桌面仪表 · 页面截图工具（零依赖，走 Chrome DevTools Protocol）
 *
 * 为什么不用 `chrome --headless --screenshot`：
 * portrait.html 会建立一条 SSE 长连接（/api/stream），headless 的
 * --virtual-time-budget 会一直等不到"网络空闲"，导致进程挂死不出图。
 * 这里改用 CDP：导航后按固定时间等待渲染，再显式截图，彻底绕开空闲判定。
 *
 * 用法：
 *   node tools/screenshot.mjs --url <url> --out <file.png> [--width 1920] [--height 1080] [--wait 7000] [--scale 1]
 */

import { spawn } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync, mkdirSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, resolve } from "node:path";

const CHROME_CANDIDATES = [
  "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
  "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
];

function argOf(name, dflt) {
  const i = process.argv.indexOf("--" + name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : dflt;
}

const url = argOf("url");
const out = argOf("out");
const width = parseInt(argOf("width", "1920"), 10);
const height = parseInt(argOf("height", "1080"), 10);
const waitMs = parseInt(argOf("wait", "7000"), 10);
const scale = parseFloat(argOf("scale", "1"));
const port = parseInt(argOf("port", "9333"), 10);

if (!url || !out) {
  console.error("用法: node tools/screenshot.mjs --url <url> --out <file.png>");
  process.exit(2);
}

const chrome = CHROME_CANDIDATES.find((p) => existsSync(p));
if (!chrome) {
  console.error("未找到 Chrome / Edge");
  process.exit(2);
}

const profile = mkdtempSync(join(tmpdir(), "dd-shot-"));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const proc = spawn(
  chrome,
  [
    "--headless=new",
    "--disable-gpu",
    "--hide-scrollbars",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${profile}`,
    "--window-size=" + width + "," + height,
    "about:blank",
  ],
  { stdio: "ignore" }
);

let ws = null;
let msgId = 0;
const pending = new Map();

function send(method, params = {}, sessionId) {
  const id = ++msgId;
  const payload = { id, method, params };
  if (sessionId) payload.sessionId = sessionId;
  ws.send(JSON.stringify(payload));
  return new Promise((res, rej) => {
    pending.set(id, { res, rej });
    setTimeout(() => {
      if (pending.has(id)) {
        pending.delete(id);
        rej(new Error("CDP timeout: " + method));
      }
    }, 30000);
  });
}

async function waitForDevtools() {
  for (let i = 0; i < 80; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${port}/json/version`);
      if (r.ok) return (await r.json()).webSocketDebuggerUrl;
    } catch (_) {}
    await sleep(250);
  }
  throw new Error("DevTools 端口未就绪");
}

async function main() {
  const browserWs = await waitForDevtools();
  ws = new WebSocket(browserWs);

  await new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = (e) => rej(new Error("WS 连接失败"));
  });

  ws.onmessage = (ev) => {
    let m;
    try {
      m = JSON.parse(ev.data);
    } catch (_) {
      return;
    }
    if (m.id && pending.has(m.id)) {
      const { res, rej } = pending.get(m.id);
      pending.delete(m.id);
      if (m.error) rej(new Error(m.error.message));
      else res(m.result);
    }
  };

  const { targetId } = await send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });

  await send("Page.enable", {}, sessionId);
  await send("Emulation.setDeviceMetricsOverride", {
    width,
    height,
    deviceScaleFactor: scale,
    mobile: false,
  }, sessionId);

  await send("Page.navigate", { url }, sessionId);

  // 固定等待：让首屏 fetch + SSE 首帧 + 布局动画都落定
  await sleep(waitMs);

  const { data } = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: false }, sessionId);

  const abs = resolve(out);
  mkdirSync(dirname(abs), { recursive: true });
  writeFileSync(abs, Buffer.from(data, "base64"));
  console.log("saved: " + abs + "  (" + Math.round(Buffer.from(data, "base64").length / 1024) + " KB, " + width + "x" + height + " @" + scale + "x)");
}

main()
  .then(() => 0)
  .catch((e) => {
    console.error("截图失败: " + e.message);
    return 1;
  })
  .finally(async () => {
    try {
      ws?.close();
    } catch (_) {}
    try {
      proc.kill();
    } catch (_) {}
    await sleep(400);
    try {
      rmSync(profile, { recursive: true, force: true });
    } catch (_) {}
    process.exit(process.exitCode || 0);
  });
