#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
桌面仪表 · 可选 Claude Code Stop Hook 自动领信脚本（默认不安装，按需手动启用）

原理（参考 Agent HUD 的 completion hook 续跑思路）：
- 当 Claude Code 一轮回答结束触发 Stop Hook 时，本脚本从 stdin 读取事件 JSON，
  向本机桌面仪表（127.0.0.1:8780）查询该 session_id 是否有排队中的跨 Agent 消息；
- 若有未读消息且未超过续跑次数，输出 {"decision": "block", "reason": "<消息正文>"}，
  让 Claude Code 自动把这条消息作为下一轮输入继续执行；
- 若没有消息或桌面仪表未运行，静默退出 0，完全不影响 Claude Code 正常使用。
"""

import json
import os
import sys
import urllib.parse
import urllib.request

DEFAULT_PORT = 8780
HOOK_DIR = os.path.dirname(os.path.abspath(__file__))


def _read_server_port():
    try:
        with open(os.path.join(HOOK_DIR, "server.port"), "r", encoding="utf-8") as f:
            port = int(f.read().strip())
        if 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return None


def _read_config_port():
    try:
        with open(os.path.join(HOOK_DIR, "config.json"), "r", encoding="utf-8-sig") as f:
            port = int(json.load(f).get("port") or 0)
        if 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return None


def resolve_api():
    env_api = (os.environ.get("DESKTOP_DASHBOARD_API") or "").strip()
    if env_api:
        return env_api.rstrip("/")
    port = _read_server_port() or _read_config_port() or DEFAULT_PORT
    return f"http://127.0.0.1:{port}"


API = resolve_api()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def main():
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "ignore").strip()
        event = json.loads(raw) if raw else {}
    except Exception:
        return

    # 防止无限续跑：若 Claude 已在 stop_hook_active 状态，仍受 server.py 的 max_passes 保护
    session_id = str(
        event.get("session_id")
        or os.environ.get("CLAUDE_CODE_SESSION_ID")
        or ""
    ).strip()
    if not session_id:
        return

    recipient = session_id if ":" in session_id else f"claude:{session_id}"
    url = f"{API}/api/msg/inbox?" + urllib.parse.urlencode({"recipient": recipient})
    try:
        with OPENER.open(url, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return

    msgs = data.get("messages") or []
    if not msgs:
        return

    combined = "\n\n---\n\n".join(m.get("formatted_text") or m.get("text") or "" for m in msgs)
    out = {
        "decision": "block",
        "reason": combined,
    }
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
