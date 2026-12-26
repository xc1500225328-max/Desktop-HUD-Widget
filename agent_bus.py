#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
桌面仪表 · Agent 互通总线与客户端适配器注册表

参考 Agent HUD 的跨客户端消息机制，面向 Windows + 本机 HTTP/SSE 场景做轻量化设计：
- 零第三方依赖（纯 Python 标准库）
- 支持主力客户端（Claude Code / Antigravity / Codex / DeepSeek Harness）互通，
  并为 Agent HUD 覆盖的其余客户端预留统一适配器接口（Adapter Registry）
- 借鉴的核心保护机制：
  1. 消息信封（标明来源、会话 ID、消息 ID 与回信方式）
  2. Chain + Pass 连续传递跳数上限（防 Agent 互发死循环烧 Token）
  3. 幂等回执日志（Journal + call_id 去重 + SHA-256 指纹，超时不盲目重发）
  4. 默认只读/收件箱排队，不强行打断运行中的轮次；主动唤醒投递由配置显式开关
"""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 互通历史（messages-journal.json）落盘上限。
# 历史消息的实用价值很低，但文件会随会话数持续增长；限制条数可稳定控制占用。
# 实际取值：messages.journal_keep（config.json）> 本默认值。
JOURNAL_KEEP = 20

# ============================================================
# 客户端元数据与预留适配器注册表
# ============================================================

# 覆盖主力客户端 + Agent HUD 支持的全部客户端预留定义
CLIENT_SPECS = {
    # --- 核心互通客户端（已实现只读会话发现 + MCP/HTTP 收件箱 + 预留主动投递接口）---
    "claude": {
        "id": "claude",
        "label": "Claude Code",
        "short": "Claude",
        "tier": "primary",
        "discover": True,
        "inbox": True,
        "active_delivery": "hook_channel",   # 支持通过 Stop Hook / 插件目录主动投递
        "steer": False,
        "start_session": "cli_bg",
        "env_hints": ["CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR"],
        "notes": "支持只读轨迹发现、MCP 互通收件箱，以及可选 Stop Hook 轮次结束自动续跑。",
    },
    "antigravity": {
        "id": "antigravity",
        "label": "Antigravity",
        "short": "AGY",
        "tier": "primary",
        "discover": True,
        "inbox": True,
        "active_delivery": "cli_runner",
        "steer": False,
        "start_session": "cli_bg",
        "env_hints": ["GEMINI_CLI_HOME", "AGY_EXE", "ANTIGRAVITY_CONVERSATION_ID"],
        "notes": "支持只读 brain/transcript（含 Orca 托管会话）发现、MCP 互通收件箱与 agy -p CLI 自动唤醒调度。",
    },
    "codex": {
        "id": "codex",
        "label": "Codex",
        "short": "Codex",
        "tier": "primary",
        "discover": True,
        "inbox": True,
        "active_delivery": "cli_runner",
        "steer": False,
        "start_session": "cli_bg",
        "env_hints": ["CODEX_HOME", "CODEX_THREAD_ID"],
        "notes": "支持只读 rollout 发现、MCP 互通收件箱与 codex exec CLI 自动唤醒调度。",
    },
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek Harness",
        "short": "DSH",
        "tier": "primary",
        "discover": True,
        "inbox": True,
        "active_delivery": "file_channel",   # 预留与插件共享目录通道
        "steer": False,
        "start_session": "cli_bg",
        "env_hints": ["DSH_HOME", "DSH_SESSION_ID"],
        "notes": "支持只读 sessions 发现、MCP 互通收件箱与 dsh headless CLI 调度。",
    },
    "codebuddy": {
        "id": "codebuddy",
        "label": "CodeBuddy Code",
        "short": "CB",
        "tier": "primary",
        "discover": True,
        "inbox": True,
        "active_delivery": "cli_runner",
        "steer": False,
        "start_session": "cli_bg",
        "env_hints": ["CODEBUDDY_SESSION_ID", "CODEBUDDY_CONFIG_DIR"],
        "notes": "支持只读 projects 轨迹发现、MCP 互通收件箱与 codebuddy -p CLI 自动唤醒调度。",
    },
    "doubao": {
        "id": "doubao",
        "label": "豆包",
        "short": "豆包",
        "tier": "primary",
        "discover": True,
        "inbox": True,
        "active_delivery": "cli_runner",
        "steer": False,
        "start_session": "cli_bg",
        "env_hints": ["DOUBAO_EXE", "DOUBAO_SESSION_ID"],
        "notes": "支持桌面端只读监控、豆包 CLI ACP 自动注入 MCP 双向互通与后台自动唤醒派单。",
    },
    "custom": {
        "id": "custom",
        "label": "自定义脚本",
        "short": "脚本",
        "tier": "primary",
        "discover": True,
        "inbox": True,
        "active_delivery": "sse_push",
        "steer": False,
        "start_session": "none",
        "env_hints": ["DESKTOP_DASHBOARD_AGENT_ID"],
        "notes": "通过 /api/report 上报状态，订阅 /api/stream 或轮询 /api/msg/inbox 实时收信。",
    },
    # --- 以下为对齐 Agent HUD 全家桶的预留客户端接口 ---
    "cursor": {
        "id": "cursor", "label": "Cursor", "short": "Cursor", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_stop_hook",
        "steer": False, "start_session": "none", "env_hints": [],
        "notes": "预留接口：配置 MCP 后立即可用收件箱互通，后续可接入 Stop Hook 自动续跑。",
    },
    "trae": {
        "id": "trae", "label": "TRAE", "short": "TRAE", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_stop_hook",
        "steer": False, "start_session": "none", "env_hints": ["TRAE_PROJECT_DIR"],
        "notes": "预留接口：支持 MCP 收件箱互通，后续可接入 ~/.trae/hooks.json。",
    },
    "trae_cn": {
        "id": "trae_cn", "label": "TRAE CN", "short": "TRAE CN", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_stop_hook",
        "steer": False, "start_session": "none", "env_hints": ["TRAE_CN_PROJECT_DIR"],
        "notes": "预留接口：支持 TRAE CN MCP 收件箱互通。",
    },
    "workbuddy": {
        "id": "workbuddy", "label": "WorkBuddy", "short": "WorkBuddy", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_stop_hook",
        "steer": False, "start_session": "none", "env_hints": [],
        "notes": "预留接口：支持 MCP 收件箱互通，后续可接入 completion hook。",
    },
    "zcode": {
        "id": "zcode", "label": "ZCode", "short": "ZCode", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_stop_hook",
        "steer": False, "start_session": "none", "env_hints": [],
        "notes": "预留接口：支持 MCP 收件箱互通（单条 Hook 回复建议 <= 24,000 字符）。",
    },
    "qoder": {
        "id": "qoder", "label": "Qoder", "short": "Qoder", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_rewake_hook",
        "steer": False, "start_session": "none", "env_hints": ["QODER_CONFIG_DIR"],
        "notes": "预留接口：支持 MCP 收件箱互通，后续可接入 Qoder rewake hook。",
    },
    "qoder_cn": {
        "id": "qoder_cn", "label": "Qoder CN", "short": "Qoder CN", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_rewake_hook",
        "steer": False, "start_session": "none", "env_hints": ["QODER_CN_CONFIG_DIR"],
        "notes": "预留接口：支持 Qoder CN MCP 收件箱互通。",
    },
    "kimi": {
        "id": "kimi", "label": "Kimi Code", "short": "Kimi", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_stop_hook",
        "steer": False, "start_session": "none", "env_hints": ["KIMI_CODE_HOME"],
        "notes": "预留接口：支持 MCP 收件箱互通，后续可接入 config.toml hooks。",
    },
    "pi": {
        "id": "pi", "label": "Pi", "short": "Pi", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_observer_mailbox",
        "steer": False, "start_session": "reserved_cli", "env_hints": ["PI_CODING_AGENT_DIR"],
        "notes": "预留接口：支持 MCP 收件箱互通，后续可接入扩展邮箱投递。",
    },
    "opencode": {
        "id": "opencode", "label": "OpenCode", "short": "OpenCode", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "reserved_observer_mailbox",
        "steer": False, "start_session": "reserved_cli", "env_hints": [],
        "notes": "预留接口：支持 MCP 收件箱互通，后续可接入 OpenCode 插件邮箱。",
    },
    "copilot": {
        "id": "copilot", "label": "Copilot CLI", "short": "Copilot", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": ["COPILOT_HOME"],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
    "cline": {
        "id": "cline", "label": "Cline / Roo", "short": "Cline", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": [],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
    "droid": {
        "id": "droid", "label": "Factory Droid", "short": "Droid", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": ["FACTORY_HOME_OVERRIDE"],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
    "goose": {
        "id": "goose", "label": "Goose", "short": "Goose", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": ["GOOSE_PATH_ROOT"],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
    "hermes": {
        "id": "hermes", "label": "Hermes", "short": "Hermes", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": ["HERMES_HOME"],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
    "devin": {
        "id": "devin", "label": "Devin", "short": "Devin", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": ["DEVIN_PROJECT_DIR"],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
    "qwen": {
        "id": "qwen", "label": "Qwen Code", "short": "Qwen", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": ["QWEN_HOME"],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
    "openclaw": {
        "id": "openclaw", "label": "OpenClaw", "short": "OpenClaw", "tier": "reserved",
        "discover": False, "inbox": True, "active_delivery": "none",
        "steer": False, "start_session": "none", "env_hints": ["OPENCLAW_STATE_DIR"],
        "notes": "预留接口：支持 MCP 收件箱互通。",
    },
}

DEFAULT_MESSAGING_CONFIG = {
    "enabled": True,
    "max_passes": 10,                # 单条对话链最大连续自动传递次数（防死循环）
    "require_reply_mode": "when_needed",  # never | when_needed | always
    "allow_active_delivery": False,  # 是否启用写文件/Hook 主动唤醒投递（默认关闭以保持只读）
    "retention_days": 7,
    "message_ttl_seconds": 3600,
    "max_text_chars": 64000,
    "journal_keep": 20,              # 互通历史落盘只保留最近 N 条（见 JOURNAL_KEEP 说明）
    "clients": {},                   # 可按客户端覆盖，如 {"claude": {"enabled": true}}
    "cli_runner": {
        "enabled": True,
        "default_timeout_sec": 120,
        "agy_mode": "auto",
        "agy_effort": "low",
        "agy_model": "",
        "codex_effort": "low",
        "codex_sandbox": "workspace-write",
        "codex_network": True,
        "claude_permission_mode": "dontAsk",
        "codebuddy_permission_mode": "dontAsk",
        "doubao_transport": "acp",
        "doubao_permission_mode": "bypass_permissions",
        "doubao_effort": "medium",
        "doubao_model": "",
    },
    "orca_observer": {
        "enabled": True,
        "poll_interval": 2.0,
        "reader": "auto",
    },
}


def _resolve_python_exe():
    """MCP stdio 桥接必须使用带标准输入/输出通道的 python.exe，避免 pythonw.exe 无管道。"""
    import sys
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def _find_cli_exe(client_id):
    """查找受支持的 CLI 可执行文件路径（支持 PATH、%APPDATA%\\npm、AGY CLI、Doubao CLI 与 Codex Desktop 内置 exe）。"""
    bin_map = {
        "antigravity": "agy",
        "codex": "codex",
        "claude": "claude",
        "codebuddy": "codebuddy",
        "deepseek": "dsh",
        "doubao": "doubao",
    }
    name = bin_map.get(client_id)
    if not name:
        return None
    if client_id == "antigravity":
        for env_key in ("AGY_EXE", "AGY_CLI_PATH"):
            env_bin = os.environ.get(env_key, "").strip().strip('"')
            if env_bin and Path(env_bin).is_file():
                return env_bin
        found_agy = shutil.which("agy")
        if found_agy:
            return found_agy
        if os.name == "nt":
            home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            local_root = Path(local_app) if local_app else (home / "AppData" / "Local")
            native_agy = local_root / "agy" / "bin" / "agy.exe"
            if native_agy.is_file():
                return str(native_agy)
    if client_id == "doubao":
        env_bin = os.environ.get("DOUBAO_EXE", "").strip().strip('"')
        if env_bin and Path(env_bin).is_file():
            return env_bin
        if os.name == "nt":
            home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            local_root = Path(local_app) if local_app else (home / "AppData" / "Local")
            native_exe = local_root / "doubao_cli" / "app" / "current" / "doubao.exe"
            if native_exe.is_file():
                return str(native_exe)
    if client_id == "codex":
        for env_key in ("OAR_CODEX_BIN", "CODEX_CLI_PATH"):
            env_bin = os.environ.get(env_key, "").strip().strip('"')
            if env_bin and Path(env_bin).is_file():
                return env_bin
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
        npm_dir = Path(appdata) / "npm" if appdata else (home / "AppData" / "Roaming" / "npm")
        for ext in (".cmd", ".exe", ".bat"):
            cand = npm_dir / f"{name}{ext}"
            if cand.exists():
                return str(cand)
        if client_id == "codex":
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            local_root = Path(local_app) if local_app else (home / "AppData" / "Local")
            candidates = []
            try:
                bin_dir = local_root / "OpenAI" / "Codex" / "bin"
                if bin_dir.is_dir():
                    for cand in bin_dir.glob("*/codex.exe"):
                        if cand.is_file():
                            candidates.append(cand)
                    direct_cand = bin_dir / "codex.exe"
                    if direct_cand.is_file():
                        candidates.append(direct_cand)
            except Exception:
                pass
            codex_home = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
            cfg_toml = codex_home / "config.toml"
            if cfg_toml.exists():
                try:
                    txt = cfg_toml.read_text(encoding="utf-8", errors="ignore")
                    m = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+codex\.exe)['\"]", txt, re.I)
                    if m and Path(m.group(1)).is_file():
                        candidates.append(Path(m.group(1)))
                except Exception:
                    pass
            if candidates:
                candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return str(candidates[0])
    return None


# ============================================================
# 投递适配器接口（可按客户端扩展）
# ============================================================

class DeliveryAdapter:
    """
    客户端投递适配器基类。
    所有客户端默认支持中心 HTTP/MCP 收件箱（enqueue）；
    需要主动唤醒/文件通道投递的客户端只需继承并实现 deliver_active / start_session。
    """

    client_id = "generic"

    def __init__(self, base_dir, cfg):
        self.base_dir = Path(base_dir)
        self.cfg = cfg

    def spec(self):
        return CLIENT_SPECS.get(self.client_id, {
            "id": self.client_id,
            "label": self.client_id,
            "short": self.client_id,
            "tier": "reserved",
            "discover": False,
            "inbox": True,
            "active_delivery": "none",
            "steer": False,
            "start_session": "none",
            "env_hints": [],
            "notes": "",
        })

    def reachability(self, session, registered_entry=None, allow_active=False):
        """返回 (reachable: bool|None, channel: str, reason: str)。"""
        if registered_entry is not None:
            return True, "mcp_inbox", "已连接到本机互通总线（MCP/HTTP 收件箱实时可达）"
        if session.get("source") == "custom":
            return True, "http_inbox", "自定义脚本可通过 /api/msg/inbox 或 SSE 收信"
        if session.get("source") == "doubao":
            # 注意：agent 模式会话（桌面版与 CLI 都是）id 形如 doubao:<session>:<agent>，
            # 含两个冒号，不能按冒号数量判定来源——旧逻辑会把它们全误判成桌面端对话。
            # 只有 IndexedDB 抓来的普通对话才是 doubao:chat:<cid>，那类确实无法注入。
            sid = str(session.get("id") or "")
            if sid.startswith("doubao:chat:"):
                return False, "manual", "豆包桌面端对话不支持外部注入（可使用 dispatch_task 唤醒豆包 CLI）"
            return None, "mcp_inbox", "豆包 agent 会话可通过 MCP 收件箱互通或由 dispatch_task 唤醒"
        if allow_active and self.supports_active_delivery():
            return self.active_reachability(session)
        return None, "mcp_inbox", "待接收方通过 MCP check_inbox 领信（启用主动投递后可自动唤醒）"

    def supports_active_delivery(self):
        return False

    def active_reachability(self, session):
        return None, "mcp_inbox", "未启用主动投递适配器"

    def deliver_active(self, session, msg_record, formatted_text):
        """
        主动投递钩子。返回 (handled: bool, state: str, reason: str)。
        默认不拦截，交由中心收件箱排队。
        """
        return False, "queued", "已放入中心收件箱等待接收方领取"

    def start_session(self, folder, text, model=None):
        """预留拉起新会话接口。返回 (ok: bool, session_id: str|None, reason: str)。"""
        return False, None, f"客户端 {self.client_id} 暂未开启自动启动新会话（接口已预留）"


class FileChannelAdapter(DeliveryAdapter):
    """
    基于共享目录的文件信箱适配器（参考 Agent HUD 的 claude-channel / deepseek-channel 协议）。
    当 messaging.allow_active_delivery = true 时，除了写入中心收件箱，
    也会在 <base_dir>/channels/<client>/<session_id>/<msg_id>.json 投递一份副本，
    供 Stop Hook 或客户端插件认领并自动续跑。
    """

    def __init__(self, base_dir, cfg, client_id):
        super().__init__(base_dir, cfg)
        self.client_id = client_id

    def supports_active_delivery(self):
        return True

    def _channel_dir(self):
        return self.base_dir / "channels" / self.client_id

    def active_reachability(self, session):
        sid = session.get("session") or session.get("id", "")
        checkin = self._channel_dir() / "checkins" / f"{_safe_filename(sid)}.json"
        if checkin.exists():
            try:
                if time.time() - checkin.stat().st_mtime <= 60:
                    return True, "file_channel", f"{self.client_id} 通道插件/Hook 已签到，支持自动投递"
            except Exception:
                pass
        return None, "file_channel", f"已开启 {self.client_id} 文件通道（等待 Hook/插件签到或 MCP 领信）"

    def deliver_active(self, session, msg_record, formatted_text):
        sid = session.get("session") or session.get("id", "")
        target_dir = self._channel_dir() / "prompts" / _safe_filename(sid)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "id": msg_record["id"],
                "client": self.client_id,
                "session_id": sid,
                "target_id": msg_record["to"],
                "from": msg_record["from"],
                "from_client": msg_record["from_client"],
                "reply_to": msg_record.get("reply_to"),
                "chain_id": msg_record["chain_id"],
                "pass": msg_record["pass"],
                "created_at": msg_record["created_at"],
                "expires_at": msg_record["expires_at"],
                "text": formatted_text,
                "state": "waiting",
            }
            fpath = target_dir / f"{msg_record['id']}.json"
            tmp = target_dir / f"{msg_record['id']}.tmp"
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, fpath)
            return True, "queued", f"已写入中心收件箱并同步投递到 {self.client_id} 通道目录"
        except Exception as exc:
            return False, "queued", f"文件通道写入失败（已回退中心收件箱）：{exc}"


class ReservedLocalServiceAdapter(DeliveryAdapter):
    """
    预留适配器：用于 Antigravity 本地语言服务 / Codex app-server 等需要本地 RPC 协议的客户端。
    收件箱互通立即可用；后续扩展只需在此类补全 RPC 投递实现即可。
    """

    def __init__(self, base_dir, cfg, client_id, protocol_hint):
        super().__init__(base_dir, cfg)
        self.client_id = client_id
        self.protocol_hint = protocol_hint

    def active_reachability(self, session):
        return None, "mcp_inbox", f"已预留 {self.protocol_hint} 主动投递接口，当前走 MCP 通用收件箱"


class CliRunnerAdapter(DeliveryAdapter):
    """
    统一 CLI 非交互调度适配器（Antigravity / Codex / Claude Code / CodeBuddy / DeepSeek Harness / Doubao CLI）。
    通过 stdin 或 --print= 投递 UTF-8 提示词并自动关闭 EOF，避免 Windows 命令行转义与挂起问题；
    豆包 CLI 优先使用 ACP v1 JSON-RPC 动态注入 desktop-dashboard MCP，实现全双工互通。
    """

    SUPPORTED = ("antigravity", "codex", "claude", "codebuddy", "deepseek", "doubao")

    def __init__(self, base_dir, cfg, client_id):
        super().__init__(base_dir, cfg)
        self.client_id = client_id

    def find_exe(self):
        return _find_cli_exe(self.client_id)

    def _resolve_api_url(self):
        port = None
        port_file = self.base_dir / "server.port"
        try:
            if port_file.exists():
                p = port_file.read_text(encoding="utf-8").strip()
                if p.isdigit():
                    port = int(p)
        except Exception:
            pass
        if not port and isinstance(self.cfg, dict):
            try:
                port = int(self.cfg.get("port") or 8780)
            except Exception:
                port = 8780
        return f"http://127.0.0.1:{port or 8780}"

    def _doubao_transport(self):
        rcfg = (self.cfg.get("cli_runner") or {}) if isinstance(self.cfg, dict) else {}
        t = str(rcfg.get("doubao_transport") or "").strip().lower()
        # 若用户在 MCP 管理页动态切换了 config.json，优先读取最新落盘值
        cfg_file = self.base_dir / "config.json"
        if cfg_file.exists():
            try:
                raw = json.loads(cfg_file.read_text(encoding="utf-8"))
                disk_t = str(((raw.get("messaging") or {}).get("cli_runner") or {}).get("doubao_transport") or "").strip().lower()
                if disk_t in ("acp", "cli"):
                    t = disk_t
            except Exception:
                pass
        return t if t in ("acp", "cli") else "acp"

    def _build_doubao_mcp_env(self, api_url, target_id):
        """Windows 下 doubao_mcp_helper 启动 stdio MCP 子进程需要显式透传系统关键环境变量。"""
        seen = set()
        out = []
        keep_keys = (
            "SYSTEMROOT", "COMSPEC", "WINDIR", "PATH",
            "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
            "HOMEDRIVE", "HOMEPATH",
        )
        env_upper = {k.upper(): (k, v) for k, v in os.environ.items() if v}
        for key in keep_keys:
            pair = env_upper.get(key)
            if pair and key not in seen:
                seen.add(key)
                out.append({"name": pair[0], "value": pair[1]})
        extras = [
            ("PYTHONIOENCODING", "utf-8"),
            ("PYTHONUTF8", "1"),
            ("DESKTOP_DASHBOARD_API", api_url),
            ("DESKTOP_DASHBOARD_CLIENT", "doubao"),
            ("DOUBAO_SESSION_ID", target_id),
        ]
        for k, v in extras:
            if k.upper() not in seen:
                seen.add(k.upper())
                out.append({"name": k, "value": v})
        return out

    def run_doubao_acp(self, exe, folder, target_id, prompt, model=None, effort=None,
                       permission_mode=None, timeout_sec=120.0, on_pid=None):
        """
        通过 `doubao acp serve`（ACP v1 JSON-RPC 2.0）启动豆包会话并动态注入 desktop-dashboard MCP。
        返回 (rc: int, reply_text: str, stderr_text: str, meta: dict)。
        """
        rcfg = (self.cfg.get("cli_runner") or {}) if isinstance(self.cfg, dict) else {}
        pm = str(permission_mode or rcfg.get("doubao_permission_mode") or "bypass_permissions").strip()
        if pm == "always_allow":
            pm = "bypass_permissions"
        if pm not in ("default", "auto", "plan", "bypass_permissions"):
            pm = "bypass_permissions"

        eff = str(effort or rcfg.get("doubao_effort") or "medium").strip()
        mdl = str(model or rcfg.get("doubao_model") or "").strip()

        cmd = [exe, "acp", "serve", "--permission-mode", pm, "-C", folder]
        if mdl:
            cmd += ["--model", mdl]
        if eff:
            cmd += ["--effort", eff]

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["DOUBAO_SESSION_ID"] = target_id

        api_url = self._resolve_api_url()
        py_exe = _resolve_python_exe()
        bridge_path = str((self.base_dir / "mcp_bridge.py").resolve())

        proc = subprocess.Popen(
            cmd,
            cwd=folder,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
        if callable(on_pid):
            try:
                on_pid(proc.pid)
            except Exception:
                pass

        stderr_lines = []
        def _drain_stderr():
            try:
                for raw in iter(proc.stderr.readline, b""):
                    ln = raw.decode("utf-8", "replace").rstrip()
                    if ln:
                        stderr_lines.append(ln)
                        if len(stderr_lines) > 40:
                            del stderr_lines[:10]
            except Exception:
                pass

        threading.Thread(target=_drain_stderr, daemon=True).start()

        timed_out = [False]
        def _kill_on_timeout():
            timed_out[0] = True
            try:
                proc.terminate()
            except Exception:
                pass
            time.sleep(0.5)
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

        timer = threading.Timer(timeout_sec, _kill_on_timeout)
        timer.daemon = True
        timer.start()

        req_seq = [0]
        def _send(obj):
            raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            proc.stdin.write(raw)
            proc.stdin.flush()

        def _rpc(method, params):
            req_seq[0] += 1
            cid = req_seq[0]
            _send({"jsonrpc": "2.0", "id": cid, "method": method, "params": params})
            chunks = []
            while True:
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError("doubao acp serve 提前断开连接")
                txt = line.decode("utf-8", "replace").strip()
                if not txt:
                    continue
                try:
                    msg = json.loads(txt)
                except Exception:
                    continue
                # 服务端回调请求（如 MCP 工具调用审批 session/request_permission）
                if "method" in msg and "id" in msg:
                    m = msg.get("method")
                    if m == "session/request_permission":
                        opts = (msg.get("params") or {}).get("options") or []
                        pick = None
                        for o in opts:
                            if o.get("kind") in ("allow_always", "allow_once") or "allow" in str(o.get("optionId", "")):
                                pick = o.get("optionId")
                                break
                        if not pick and opts:
                            pick = opts[0].get("optionId")
                        _send({
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {"outcome": {"outcome": "selected", "optionId": pick or "allow_once"}},
                        })
                    else:
                        _send({
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {"code": -32601, "message": f"Unsupported client method: {m}"},
                        })
                    continue
                # 服务端流式推送通知
                if "method" in msg and "id" not in msg:
                    p = msg.get("params") or {}
                    upd = p.get("update") if isinstance(p.get("update"), dict) else p
                    if isinstance(upd, dict) and upd.get("sessionUpdate") == "agent_message_chunk":
                        c = upd.get("content") or {}
                        if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                            chunks.append(c["text"])
                    continue
                if msg.get("id") == cid:
                    return msg, "".join(chunks)

        meta = {"mcp_injected": False, "acp_session_id": None}
        try:
            init_res, _ = _rpc("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "desktop-dashboard", "version": "2.0.0"},
            })
            if init_res.get("error"):
                err = init_res["error"]
                return 1, "", f"ACP initialize 失败: {err.get('message') or err}", meta

            mcp_server_entry = {
                "name": "desktop-dashboard",
                "command": py_exe,
                "args": [bridge_path, "--client", "doubao", "--session", target_id, "--api", api_url],
                "env": self._build_doubao_mcp_env(api_url, target_id),
            }
            sess_res, _ = _rpc("session/new", {
                "cwd": folder,
                "mcpServers": [mcp_server_entry],
            })
            if sess_res.get("error"):
                # 若 MCP 注入受限，自动降级为无 MCP 的纯净 ACP 会话，确保派单不失败
                err_data = (sess_res["error"] or {}).get("data") or {}
                if err_data.get("reason") in ("mcp_server_start_failed", "mcp_scope_unavailable", "mcp_start_timeout"):
                    stderr_lines.append(f"[acp-fallback] MCP 注入失败({err_data.get('reason')})，已降级为纯净会话")
                    sess_res, _ = _rpc("session/new", {"cwd": folder, "mcpServers": []})
                if sess_res.get("error"):
                    err = sess_res["error"]
                    return 1, "", f"ACP session/new 失败: {err.get('message') or err}", meta
            else:
                meta["mcp_injected"] = True

            acp_sid = (sess_res.get("result") or {}).get("sessionId")
            if not acp_sid:
                return 1, "", "ACP session/new 未返回 sessionId", meta
            meta["acp_session_id"] = acp_sid

            prompt_res, reply_text = _rpc("session/prompt", {
                "sessionId": acp_sid,
                "prompt": [{"type": "text", "text": prompt}],
            })
            if prompt_res.get("error"):
                err = prompt_res["error"]
                return 1, reply_text.strip(), f"ACP session/prompt 失败: {err.get('message') or err}", meta
            return 0, reply_text.strip(), "\n".join(stderr_lines[-20:]), meta
        except Exception as exc:
            if timed_out[0]:
                return -1, "", "\n".join(stderr_lines[-20:]), meta
            return 1, "", f"{exc}\n" + "\n".join(stderr_lines[-15:]), meta
        finally:
            timer.cancel()
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def build_command(self, exe, folder, session_uuid, prompt, model=None, effort=None,
                      permission_mode=None, out_file=None):
        rcfg = (self.cfg.get("cli_runner") or {}) if isinstance(self.cfg, dict) else {}
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"

        if self.client_id == "antigravity":
            mode = str(permission_mode or rcfg.get("agy_mode") or "auto").strip()
            if mode not in ("auto", "accept-edits", "plan"):
                mode = "auto"
            eff = str(effort or rcfg.get("agy_effort") or "low").strip()
            if eff not in ("none", "low", "medium", "high", "xhigh", "max"):
                eff = "low"
            mdl = str(model or rcfg.get("agy_model") or "").strip()
            # agy.exe 要求 --print=<prompt> 内联传参（不读 stdin）；Windows CreateProcess 命令行上限约 32KB
            p_text = prompt if len(prompt) <= 24000 else (prompt[:24000] + "\n...[已截断]")
            cmd = [exe, "--output-format", "text", "--mode", mode, "--effort", eff]
            if mdl:
                cmd += ["--model", mdl]
            cmd.append(f"--print={p_text}")
            env["ANTIGRAVITY_CONVERSATION_ID"] = session_uuid
            return cmd, env, ""

        if self.client_id == "codex":
            sandbox = str(rcfg.get("codex_sandbox") or "workspace-write")
            eff = str(effort or rcfg.get("codex_effort") or "low")
            cmd = [
                exe, "exec", "--skip-git-repo-check",
                "-C", folder,
                "-s", sandbox,
                "-c", f'model_reasoning_effort="{eff}"',
            ]
            if rcfg.get("codex_network", True) and sandbox == "workspace-write":
                cmd += ["-c", "sandbox_workspace_write.network_access=true"]
            if model:
                cmd += ["-m", str(model)]
            if out_file:
                cmd += ["-o", str(out_file)]
            cmd.append("-")
            stdin_text = (
                f"{prompt}\n\n"
                "[调度提示：当前为桌面仪表 CLI 自动执行模式，请勿调用 computer-use 桌面自动化，直接给出清晰结果即可。]"
            )
            return cmd, env, stdin_text

        if self.client_id == "claude":
            pm = str(permission_mode or rcfg.get("claude_permission_mode") or "dontAsk")
            cmd = [
                exe, "-p",
                "--session-id", session_uuid,
                "--permission-mode", pm,
                "--output-format", "text",
                "--allowedTools", "mcp__desktop-dashboard__*,Read,Glob,Grep,WebSearch,WebFetch",
            ]
            if model:
                cmd += ["--model", str(model)]
            env["CLAUDE_CODE_SESSION_ID"] = session_uuid
            return cmd, env, prompt

        if self.client_id == "codebuddy":
            pm = str(permission_mode or rcfg.get("codebuddy_permission_mode") or "dontAsk")
            cmd = [
                exe, "-p",
                "--session-id", session_uuid,
                "--permission-mode", pm,
                "--output-format", "text",
                "--allowedTools", "mcp__desktop-dashboard__*,Read,Glob,Grep,WebSearch,WebFetch",
            ]
            if model:
                cmd += ["--model", str(model)]
            env["CODEBUDDY_SESSION_ID"] = session_uuid
            return cmd, env, prompt

        if self.client_id == "deepseek":
            cmd = [exe, "headless", "-"]
            env["DSH_SESSION_ID"] = session_uuid
            return cmd, env, prompt

        if self.client_id == "doubao":
            pm = str(permission_mode or rcfg.get("doubao_permission_mode") or "always_allow").strip()
            if pm == "bypass_permissions":
                pm = "always_allow"
            if pm not in ("ask_always", "ask_risky", "always_allow"):
                pm = "always_allow"
            eff = str(effort or rcfg.get("doubao_effort") or "medium").strip()
            mdl = str(model or rcfg.get("doubao_model") or "").strip()
            cmd = [exe, "-C", folder, "-p", "-", "--permission-mode", pm, "--output-format", "json"]
            if mdl:
                cmd += ["--model", mdl]
            if eff:
                cmd += ["--effort", eff]
            env["DOUBAO_SESSION_ID"] = session_uuid
            return cmd, env, prompt

        return None, env, prompt


def build_adapter_registry(base_dir, cfg):
    reg = {}
    for cid in CLIENT_SPECS:
        if cid in ("claude", "deepseek"):
            reg[cid] = FileChannelAdapter(base_dir, cfg, cid)
        elif cid in ("antigravity", "codex", "codebuddy", "doubao"):
            reg[cid] = CliRunnerAdapter(base_dir, cfg, cid)
        else:
            ad = DeliveryAdapter(base_dir, cfg)
            ad.client_id = cid
            reg[cid] = ad
    return reg


def _safe_filename(text):
    out = []
    for ch in str(text or "unknown"):
        if ch.isalnum() or ch in ("-", "_", "."):
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)[:120] or "unknown"


def _sha256_text(text):
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:24]


def _short_preview(text, limit=72):
    s = " ".join(str(text or "").split()).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def _reply_tool_hint(target_client):
    """不同客户端的 MCP 工具名略有差异，按接收方习惯给一句清晰提示。"""
    if target_client in ("claude", "deepseek", "codebuddy"):
        return "mcp__desktop-dashboard__send_message"
    if target_client == "codex":
        return "mcp__desktop_dashboard__send_message"
    return "desktop-dashboard 的 send_message 工具"


# ============================================================
# 中心消息总线（AgentBus）
# ============================================================

class AgentBus:
    def __init__(self, base_dir, cfg, agent_collector=None):
        self.base_dir = Path(base_dir)
        self.cfg = cfg
        self.mcfg = self._load_mcfg(cfg)
        self.agent_collector = agent_collector
        self.adapters = build_adapter_registry(self.base_dir, self.mcfg)
        self.journal_path = self.base_dir / "messages-journal.json"

        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.version = 0

        self._messages = []        # 完整消息队列（含未读正文，过期后清理正文仅留元数据）
        self._by_id = {}           # msg_id -> record
        self._by_call = {}         # call_id -> msg_id（防 MCP 超时重发）
        self._external_messages = []   # 只读外部投影事件（如 Orca 编排），不落盘、不进 queued 收件箱
        self._external_by_id = {}      # ext_id -> record（外部事件幂等去重）
        self._registered = {}      # session_id -> {id, client, title, project, last_seen, pid}
        self._cli_tasks = {}       # msg_id -> {event, status, reply_text, reply_id, started_at, finished_at}

        self._load_journal()

    @staticmethod
    def _load_mcfg(cfg):
        out = json.loads(json.dumps(DEFAULT_MESSAGING_CONFIG))
        user = cfg.get("messaging")
        if isinstance(user, dict):
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(out.get(k), dict):
                    out[k].update(v)
                else:
                    out[k] = v
        return out

    def is_enabled(self):
        return bool(self.mcfg.get("enabled", True))

    def is_client_enabled(self, client_id):
        c = (self.mcfg.get("clients") or {}).get(client_id)
        if isinstance(c, dict) and "enabled" in c:
            return bool(c["enabled"])
        return True

    def _adapter_for(self, client_id):
        return self.adapters.get(client_id) or self.adapters["custom"]

    # ---------- 持久化（只保存结构化回执与近期摘要） ----------
    def _load_journal(self):
        if not self.journal_path.exists():
            return
        try:
            data = json.loads(self.journal_path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return
            cutoff = time.time() - float(self.mcfg.get("retention_days", 7)) * 86400
            for rec in data:
                if not isinstance(rec, dict) or not rec.get("id"):
                    continue
                if float(rec.get("created_at") or 0) < cutoff:
                    continue
                self._messages.append(rec)
                self._by_id[rec["id"]] = rec
                if rec.get("call_id"):
                    self._by_call[rec["call_id"]] = rec["id"]
        except Exception:
            pass

    def _save_journal_locked(self):
        cutoff = time.time() - float(self.mcfg.get("retention_days", 7)) * 86400
        kept = []
        for m in self._messages:
            if m["created_at"] < cutoff:
                continue
            # 落盘记录保留元数据和简短预览，已投递/已回复的消息不把长正文永久写盘
            item = {
                "id": m["id"],
                "call_id": m.get("call_id"),
                "from": m["from"],
                "from_client": m["from_client"],
                "from_title": m["from_title"],
                "to": m["to"],
                "to_client": m["to_client"],
                "to_title": m["to_title"],
                "chain_id": m["chain_id"],
                "pass": m["pass"],
                "reply_to": m.get("reply_to"),
                "replied_by": m.get("replied_by"),
                "require_reply": m.get("require_reply", False),
                "delivery": m.get("delivery", "queue"),
                "channel": m.get("channel", "mcp_inbox"),
                "state": m["state"],
                "reason": m.get("reason", ""),
                "fingerprint": m["fingerprint"],
                "preview": m["preview"],
                "created_at": m["created_at"],
                "expires_at": m["expires_at"],
                "delivered_at": m.get("delivered_at"),
                "replied_at": m.get("replied_at"),
            }
            if m.get("silent_ack"):
                item["silent_ack"] = True
            # 未领走的排队消息保留正文，避免重启 server.py 后丢失待领消息
            if m["state"] == "queued" and m.get("formatted_text"):
                item["formatted_text"] = m["formatted_text"]
                item["text"] = m.get("text", "")
            kept.append(item)
        # 落盘只保留最近 keep 条：更早的互通记录价值很低，而 journal 会随会话数
        # 线性增长，限制条数能稳定控制磁盘占用。
        try:
            keep = int(self.mcfg.get("journal_keep", JOURNAL_KEEP) or JOURNAL_KEEP)
        except (TypeError, ValueError):
            keep = JOURNAL_KEEP
        keep = max(1, min(keep, 400))
        kept = kept[-keep:]
        try:
            tmp = self.journal_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.journal_path)
        except Exception:
            pass

    def _bump_locked(self):
        self.version += 1
        self.cond.notify_all()

    # ---------- 会话注册与统一视图 ----------
    def register_session(self, payload):
        """MCP 客户端或自定义脚本主动签到，标记自身为实时可达。"""
        now = time.time()
        client = str(payload.get("client") or "custom").strip().lower()
        raw_sid = str(payload.get("session_id") or payload.get("id") or "").strip()
        if not raw_sid:
            return None
        full_id = raw_sid if ":" in raw_sid else f"{client}:{raw_sid}"
        title = _short_preview(payload.get("title") or payload.get("name") or raw_sid, 60)
        project = str(payload.get("project") or payload.get("cwd") or "").strip()
        entry = {
            "id": full_id,
            "client": client,
            "session": raw_sid.split(":", 1)[1] if ":" in raw_sid else raw_sid,
            "title": title,
            "project": project,
            "pid": payload.get("pid"),
            "last_seen": now,
        }
        with self.lock:
            self._registered[full_id] = entry
            self._bump_locked()
        return entry

    def _prune_locked(self, now):
        # 清理 5 分钟未心跳的显式注册项
        for k in [k for k, v in self._registered.items() if now - v["last_seen"] > 300]:
            self._registered.pop(k, None)
        # 标记超时未领走的排队消息为 expired
        changed = False
        for m in self._messages:
            if m["state"] == "queued" and now > m["expires_at"]:
                m["state"] = "expired"
                m["reason"] = "超过有效期未被接收方领取"
                m.pop("formatted_text", None)
                m.pop("text", None)
                changed = True
        if changed:
            self._save_journal_locked()
            self._bump_locked()

    def _all_sessions_unlocked(self, caller_id=None):
        """合并 AgentCollector 扫描到的会话 + 通过 MCP/HTTP 注册的会话。"""
        now = time.time()
        discovered = []
        if self.agent_collector is not None:
            snap = self.agent_collector.get() or {}
            discovered = list(snap.get("agents") or [])

        with self.lock:
            self._prune_locked(now)
            regs = dict(self._registered)
            unread_counts = {}
            for m in self._messages:
                if m["state"] == "queued":
                    unread_counts[m["to"]] = unread_counts.get(m["to"], 0) + 1

        allow_active = bool(self.mcfg.get("allow_active_delivery", False))
        by_id = {}
        order = []

        for a in discovered:
            sid = a.get("id")
            if not sid:
                continue
            client = a.get("source") or "custom"
            adapter = self._adapter_for(client)
            reg = regs.get(sid)
            reachable, channel, reason = adapter.reachability(a, reg, allow_active)
            if not self.is_client_enabled(client):
                reachable = False
                reason = f"配置已禁用客户端 {client} 的消息投递"
            row = {
                "id": sid,
                "client": client,
                "client_label": adapter.spec().get("label", client),
                "session": a.get("session") or sid,
                "name": a.get("name") or sid,
                "title": a.get("title") or a.get("name") or "（无标题）",
                "project": a.get("project_path") or "",
                "status": a.get("status") or "idle",
                "age_sec": a.get("age_sec", 0),
                "last_active": a.get("last_active", 0),
                "reachable": reachable,
                "channel": channel,
                "reach_reason": reason,
                "steerable": False,
                "unread": unread_counts.get(sid, 0),
                "self": bool(caller_id and self._same_session(caller_id, sid, a.get("session"))),
            }
            by_id[sid] = row
            order.append(sid)

        # 补充仅通过 MCP 注册、尚未落盘轨迹文件的在线会话
        for sid, reg in regs.items():
            if sid in by_id:
                continue
            client = reg["client"]
            adapter = self._adapter_for(client)
            row = {
                "id": sid,
                "client": client,
                "client_label": adapter.spec().get("label", client),
                "session": reg["session"],
                "name": Path(reg["project"]).name if reg["project"] else reg["session"][:24],
                "title": reg["title"],
                "project": reg["project"],
                "status": reg.get("cli_status") or ("working" if (now - reg["last_seen"] < 120) else "idle"),
                "age_sec": int(max(0, now - reg["last_seen"])),
                "last_active": reg["last_seen"],
                "reachable": True if self.is_client_enabled(client) else False,
                "channel": "mcp_inbox",
                "reach_reason": "已通过 MCP/HTTP 注册到本机互通总线",
                "steerable": False,
                "unread": unread_counts.get(sid, 0),
                "self": bool(caller_id and self._same_session(caller_id, sid, reg["session"])),
            }
            by_id[sid] = row
            order.append(sid)

        return [by_id[k] for k in order], by_id

    @staticmethod
    def _same_session(a, b_full, b_raw=None):
        if not a:
            return False
        if a == b_full:
            return True
        if b_raw and a == b_raw:
            return True
        if ":" in b_full and a == b_full.split(":", 1)[1]:
            return True
        if ":" in a and a.split(":", 1)[1] == b_raw:
            return True
        return False

    def _resolve_session(self, ref, by_id):
        """支持传完整 id（如 claude:abc）或裸 session id（如 abc）。"""
        if not ref:
            return None
        ref = str(ref).strip()
        if ref in by_id:
            return by_id[ref]
        for row in by_id.values():
            if self._same_session(ref, row["id"], row.get("session")):
                return row
        return None

    def list_sessions(self, caller_id=None, active_only=False):
        rows, _ = self._all_sessions_unlocked(caller_id=caller_id)
        if active_only:
            rows = [r for r in rows if r["status"] != "ended" or r["unread"] > 0]
        return {
            "enabled": self.is_enabled(),
            "max_passes": int(self.mcfg.get("max_passes", 10)),
            "require_reply_mode": self.mcfg.get("require_reply_mode", "when_needed"),
            "allow_active_delivery": bool(self.mcfg.get("allow_active_delivery", False)),
            "sessions": rows,
        }

    def list_clients(self):
        allow_active = bool(self.mcfg.get("allow_active_delivery", False))
        out = []
        for cid, spec in CLIENT_SPECS.items():
            item = dict(spec)
            item["enabled"] = self.is_client_enabled(cid)
            item["active_delivery_enabled"] = bool(
                allow_active and self._adapter_for(cid).supports_active_delivery()
            )
            out.append(item)
        return out

    # ---------- 发送消息 ----------
    def send_message(self, payload, caller_id=None, caller_client=None, is_user=False):
        if not self.is_enabled():
            return {"delivered": False, "reason": "config.json 中已关闭 messaging.enabled"}

        text = str(payload.get("text") or "").strip()
        if not text:
            return {"delivered": False, "reason": "消息正文不能为空"}
        max_chars = int(self.mcfg.get("max_text_chars", 64000))
        if len(text) > max_chars:
            return {"delivered": False, "reason": f"消息长度 {len(text)} 超过上限 {max_chars}"}

        delivery = str(payload.get("delivery") or "queue").strip().lower()
        if delivery not in ("queue", "steer"):
            return {"delivered": False, "reason": f"不支持的投递模式：{delivery}"}
        if delivery == "steer":
            return {
                "delivered": False,
                "reason": "当前版本默认采用安全排队模式（queue），未启用运行中打断（steer）",
            }

        call_id = str(payload.get("call_id") or "").strip() or None
        reply_to = str(payload.get("reply_to") or "").strip() or None
        to_ref = str(payload.get("to") or "").strip() or None

        # 解析发送方与接收方
        _, by_id = self._all_sessions_unlocked(caller_id=caller_id)

        if is_user:
            sender_id = "user:dashboard"
            sender_client = "user"
            sender_title = "用户（仪表盘）"
        else:
            sender_row = self._resolve_session(caller_id, by_id) if caller_id else None
            if sender_row:
                sender_id = sender_row["id"]
                sender_client = sender_row["client"]
                sender_title = sender_row["title"]
            elif caller_id:
                sender_client = str(caller_client or (caller_id.split(":", 1)[0] if ":" in caller_id else "custom"))
                sender_id = caller_id if ":" in caller_id else f"{sender_client}:{caller_id}"
                sender_title = sender_id
            else:
                return {
                    "delivered": False,
                    "reason": "未能识别发送方会话身份（请通过带身份的 MCP 桥接或先调用 register_session）",
                }

        # 处理 reply_to（若未填 to，自动回信给原消息发送方）
        parent_msg = None
        with self.lock:
            if call_id and call_id in self._by_call:
                existing = self._by_id.get(self._by_call[call_id])
                if existing:
                    fp = _sha256_text(text)
                    if existing["fingerprint"] != fp:
                        return {"delivered": False, "reason": "call_id 冲突：相同请求 ID 但内容不同"}
                    return {
                        "delivered": existing["state"] in ("queued", "delivered", "replied"),
                        "id": existing["id"],
                        "state": existing["state"],
                        "chain_id": existing["chain_id"],
                        "pass": existing["pass"],
                        "deduplicated": True,
                        "reason": "幂等命中已有发送记录，未重复投递",
                    }
            if reply_to:
                parent_msg = self._by_id.get(reply_to)
                if not parent_msg:
                    return {"delivered": False, "reason": f"未找到要回复的消息：{reply_to}"}
                if not to_ref:
                    to_ref = parent_msg["from"]

        if not to_ref:
            return {"delivered": False, "reason": "缺少目标会话 ID（to）"}

        target_row = self._resolve_session(to_ref, by_id)
        if not target_row:
            # 允许发给尚未扫描到的显式目标（例如 user:dashboard 仅作回信收件箱）
            if to_ref == "user:dashboard":
                target_row = {
                    "id": "user:dashboard",
                    "client": "user",
                    "title": "用户（仪表盘）",
                    "reachable": True,
                    "channel": "dashboard",
                    "session": "dashboard",
                }
            else:
                return {"delivered": False, "reason": f"未找到目标会话：{to_ref}（请先调用 list_sessions）"}

        target_id = target_row["id"]
        target_client = target_row["client"]

        if target_id == sender_id:
            return {"delivered": False, "reason": "不能给自己所在会话发消息"}

        if target_client != "user" and not self.is_client_enabled(target_client):
            return {"delivered": False, "reason": f"配置已禁用向 {target_client} 发送消息"}

        if target_client == "doubao":
            is_reg = False
            with self.lock:
                is_reg = target_id in self._registered
            if not is_reg and not target_row.get("reachable"):
                return {
                    "delivered": False,
                    "reason": "该豆包桌面端会话不支持外部注入，请改用 dispatch_task(client=\"doubao\") 唤醒豆包 CLI 或发给已注册的豆包 MCP 会话",
                }

        # Chain & Pass 防死循环计算
        max_passes = int(self.mcfg.get("max_passes", 10))
        if is_user:
            chain_id = "c-" + secrets.token_hex(4)
            pass_no = 0
        elif parent_msg:
            chain_id = parent_msg["chain_id"]
            pass_no = int(parent_msg["pass"]) + 1
        else:
            # 查找发送方最近收到的一条未过期消息，若是连环传递则延续其 chain
            chain_id = "c-" + secrets.token_hex(4)
            pass_no = 1
            with self.lock:
                for prev in reversed(self._messages):
                    if prev["to"] == sender_id and prev["state"] in ("delivered", "queued"):
                        if time.time() - prev["created_at"] < 1800:
                            chain_id = prev["chain_id"]
                            pass_no = int(prev["pass"]) + 1
                        break

        if not is_user and max_passes > 0 and pass_no > max_passes:
            return {
                "delivered": False,
                "chain_id": chain_id,
                "pass": pass_no,
                "reason": f"已达连续自动传递上限（{max_passes} 次），为防死循环已拦截，请由用户介入后继续",
            }

        # 是否要求对方回复（借鉴 Agent HUD 三档策略）
        mode = str(self.mcfg.get("require_reply_mode", "when_needed"))
        req_arg = payload.get("require_reply")
        if mode == "never":
            require_reply = False
        elif mode == "always":
            require_reply = bool(req_arg) if reply_to else True
        else:  # when_needed
            require_reply = bool(req_arg)

        now = time.time()
        msg_id = "m-" + secrets.token_hex(6)
        ttl = float(self.mcfg.get("message_ttl_seconds", 3600))

        # 构造标准消息信封
        re_part = f" · re {reply_to}" if reply_to else ""
        header = f"[桌面仪表 · from {sender_client} · {sender_title} · {msg_id} · sender {sender_id}{re_part}]"
        footer = ""
        if require_reply and target_client != "user":
            tool_hint = _reply_tool_hint(target_client)
            footer = f"\n\n[处理完成后，请调用 {tool_hint}，传 reply_to: \"{msg_id}\" 回复发送方]"
        formatted_text = f"{header}\n{text}{footer}"

        record = {
            "id": msg_id,
            "call_id": call_id,
            "from": sender_id,
            "from_client": sender_client,
            "from_title": sender_title,
            "to": target_id,
            "to_client": target_client,
            "to_title": target_row["title"],
            "chain_id": chain_id,
            "pass": pass_no,
            "reply_to": reply_to,
            "replied_by": None,
            "require_reply": require_reply,
            "delivery": delivery,
            "channel": "dashboard" if target_client == "user" else "mcp_inbox",
            "state": "delivered" if target_client == "user" else "queued",
            "reason": "已送达仪表盘" if target_client == "user" else "已进入中心收件箱排队",
            "fingerprint": _sha256_text(text),
            "preview": _short_preview(text),
            "text": text,
            "formatted_text": formatted_text,
            "created_at": round(now, 3),
            "expires_at": round(now + ttl, 3),
            "delivered_at": round(now, 3) if target_client == "user" else None,
            "replied_at": None,
        }

        # 可选主动投递（仅当 allow_active_delivery 显式开启时）
        if target_client != "user" and self.mcfg.get("allow_active_delivery", False):
            adapter = self._adapter_for(target_client)
            if adapter.supports_active_delivery():
                handled, new_state, reason = adapter.deliver_active(target_row, record, formatted_text)
                if handled:
                    record["channel"] = adapter.spec().get("active_delivery", "active")
                    record["state"] = new_state
                    record["reason"] = reason

        implicit_acked = 0
        with self.lock:
            self._messages.append(record)
            self._by_id[msg_id] = record
            if call_id:
                self._by_call[call_id] = msg_id
            if parent_msg and not parent_msg.get("replied_by"):
                parent_msg["replied_by"] = msg_id
                parent_msg["replied_at"] = round(now, 3)
                if not parent_msg.get("delivered_at"):
                    parent_msg["delivered_at"] = round(now, 3)
                parent_msg["state"] = "replied"
                parent_msg["reason"] = f"已由 {msg_id} 回复"
            # 隐式签收：A 给 B 发消息时（哪怕没传 reply_to），把之前 B → A 的 queued 消息一并标为 delivered
            if sender_client != "user" and target_client != "user":
                for prev in self._messages:
                    if prev["id"] == msg_id or prev["state"] != "queued":
                        continue
                    if (
                        self._same_session(sender_id, prev["to"])
                        and self._same_session(target_id, prev["from"])
                    ):
                        prev["state"] = "delivered"
                        prev["delivered_at"] = round(now, 3)
                        prev["reason"] = f"对方已通过 {msg_id} 回复（隐式签收）"
                        implicit_acked += 1
            self._messages = self._messages[-500:]
            self._save_journal_locked()
            self._bump_locked()

        resp = {
            "delivered": True,
            "id": msg_id,
            "to": target_id,
            "to_client": target_client,
            "state": record["state"],
            "channel": record["channel"],
            "chain_id": chain_id,
            "pass": pass_no,
            "reason": record["reason"],
        }
        if implicit_acked > 0:
            resp["implicit_acked"] = implicit_acked
        return resp

    # ---------- 收件箱领取（支持长轮询等待） ----------
    def check_inbox(self, recipient_id, peek=False, wait_sec=0.0):
        if not recipient_id:
            return {"messages": [], "error": "缺少接收方会话 ID"}
        wait_sec = max(0.0, min(30.0, float(wait_sec or 0.0)))
        deadline = time.time() + wait_sec

        with self.lock:
            while True:
                now = time.time()
                self._prune_locked(now)
                matches = [
                    m for m in self._messages
                    if m["state"] == "queued" and self._same_session(recipient_id, m["to"])
                ]
                if matches or now >= deadline:
                    break
                self.cond.wait(timeout=min(1.0, max(0.05, deadline - now)))

            out = []
            changed = False
            for m in matches:
                out.append({
                    "id": m["id"],
                    "from": m["from"],
                    "from_client": m["from_client"],
                    "from_title": m["from_title"],
                    "to": m["to"],
                    "reply_to": m.get("reply_to"),
                    "require_reply": m.get("require_reply", False),
                    "chain_id": m["chain_id"],
                    "pass": m["pass"],
                    "created_at": m["created_at"],
                    "text": m.get("text") or m.get("preview", ""),
                    "formatted_text": m.get("formatted_text") or m.get("text") or m.get("preview", ""),
                })
                if not peek:
                    m["state"] = "delivered"
                    m["delivered_at"] = round(time.time(), 3)
                    m["reason"] = "接收方已领取"
                    changed = True

            if changed:
                self._save_journal_locked()
                self._bump_locked()

        return {"recipient": recipient_id, "count": len(out), "messages": out}

    def ack_message(self, msg_id, state="delivered", reason="", silent=False):
        if state not in ("delivered", "replied", "refused"):
            return {"ok": False, "error": "非法状态"}
        with self.lock:
            m = self._by_id.get(msg_id)
            if not m:
                return {"ok": False, "error": "消息不存在"}
            m["state"] = state
            if state == "delivered" and not m.get("delivered_at"):
                m["delivered_at"] = m["created_at"] if silent else round(time.time(), 3)
            if silent:
                m["silent_ack"] = True
            if reason:
                m["reason"] = str(reason)[:160]
            self._save_journal_locked()
            self._bump_locked()
        return {"ok": True, "id": msg_id, "state": state}

    def ack_all_queued(self, reason="用户手动全部签收", silent=True):
        """一键将当前总线中所有处于 queued 待领状态的消息标为已签收。"""
        now = round(time.time(), 3)
        acked_ids = []
        with self.lock:
            self._prune_locked(now)
            for m in self._messages:
                if m["state"] != "queued":
                    continue
                m["state"] = "delivered"
                if not m.get("delivered_at"):
                    m["delivered_at"] = m["created_at"] if silent else now
                if silent:
                    m["silent_ack"] = True
                if reason:
                    m["reason"] = str(reason)[:160]
                acked_ids.append(m["id"])
            if acked_ids:
                self._save_journal_locked()
                self._bump_locked()
        return {"ok": True, "acked": len(acked_ids), "ids": acked_ids}

    def list_sent(self, caller_id, limit=20, since=None):
        limit = max(1, min(100, int(limit or 20)))
        since_ts = float(since) / 1000.0 if (since and float(since) > 1e12) else (float(since) if since else 0.0)
        with self.lock:
            rows = []
            for m in reversed(self._messages):
                if caller_id and not self._same_session(caller_id, m["from"]):
                    continue
                if since_ts and m["created_at"] < since_ts:
                    continue
                rows.append(self._public_summary(m))
                if len(rows) >= limit:
                    break
        return {"messages": rows}

    def start_session(self, payload, caller_id=None, caller_client=None, is_user=False):
        """
        通过本机 CLI 自动唤醒并派发任务（支持 antigravity / codex / claude / codebuddy / deepseek / doubao）。
        立即写入中心总线去程消息（点亮星轨与消息流），后台执行子进程并自动回写结果。
        支持 wait_sec（0~60s）短等同步返回，超时未完成则转为异步回信到收件箱。
        """
        if not self.is_enabled():
            return {"delivered": False, "reason": "config.json 中已关闭 messaging.enabled"}

        client = str(payload.get("client") or "").strip().lower()
        if client in ("agy", "ag"):
            client = "antigravity"
        elif client == "dsh":
            client = "deepseek"
        elif client == "cb":
            client = "codebuddy"
        elif client == "db":
            client = "doubao"
        if client not in CLIENT_SPECS:
            return {"delivered": False, "reason": f"未知客户端：{client}"}
        if client not in CliRunnerAdapter.SUPPORTED:
            return {"delivered": False, "reason": f"客户端 {client} 暂不支持 CLI 自动唤醒"}
        if not self.is_client_enabled(client):
            return {"delivered": False, "reason": f"配置已禁用客户端 {client}"}

        text = str(payload.get("text") or "").strip()
        if not text:
            return {"delivered": False, "reason": "任务内容不能为空"}
        max_chars = int(self.mcfg.get("max_text_chars", 64000))
        if len(text) > max_chars:
            return {"delivered": False, "reason": f"任务内容长度 {len(text)} 超过上限 {max_chars}"}

        folder = str(payload.get("folder") or payload.get("cwd") or "").strip()
        if not folder or not Path(folder).is_dir():
            folder = str(self.base_dir)

        model = payload.get("model")
        effort = payload.get("effort")
        permission_mode = payload.get("permission_mode")
        rcfg = self.mcfg.get("cli_runner") or {}
        default_timeout = float(rcfg.get("default_timeout_sec", 120))
        timeout_sec = max(15.0, min(300.0, float(payload.get("timeout_sec") or default_timeout)))
        wait_sec = max(0.0, min(60.0, float(payload.get("wait_sec") if payload.get("wait_sec") is not None else 0.0)))

        runner = CliRunnerAdapter(self.base_dir, self.mcfg, client)
        exe = runner.find_exe()
        if not exe:
            return {"delivered": False, "client": client, "reason": f"未在本机找到 {client} CLI 可执行文件"}

        # 解析发起方身份
        _, by_id = self._all_sessions_unlocked(caller_id=caller_id)
        if is_user or not caller_id:
            sender_id = "user:dashboard"
            sender_client = "user"
            sender_title = "用户（仪表盘）"
        else:
            srow = self._resolve_session(caller_id, by_id)
            if srow:
                sender_id = srow["id"]
                sender_client = srow["client"]
                sender_title = srow["title"]
            else:
                sender_client = str(caller_client or (caller_id.split(":", 1)[0] if ":" in caller_id else "custom"))
                sender_id = caller_id if ":" in caller_id else f"{sender_client}:{caller_id}"
                sender_title = sender_id

        session_uuid = str(uuid.uuid4())
        target_id = f"{client}:{session_uuid}"
        now = time.time()
        msg_id = "m-" + secrets.token_hex(6)
        chain_id = "c-" + secrets.token_hex(4)
        ttl = float(self.mcfg.get("message_ttl_seconds", 3600))
        target_title = f"{CLIENT_SPECS[client]['short']} CLI · {_short_preview(text, 28)}"

        # 立即注册托管会话并记入去程消息，点亮星轨与消息流
        record = {
            "id": msg_id,
            "call_id": None,
            "from": sender_id,
            "from_client": sender_client,
            "from_title": sender_title,
            "to": target_id,
            "to_client": client,
            "to_title": target_title,
            "chain_id": chain_id,
            "pass": 1,
            "reply_to": None,
            "replied_by": None,
            "require_reply": True,
            "delivery": "queue",
            "channel": "cli_runner",
            "state": "delivered",
            "reason": f"已通过 {client} CLI 自动唤醒执行",
            "fingerprint": _sha256_text(text),
            "preview": _short_preview(text),
            "text": text,
            "formatted_text": text,
            "created_at": round(now, 3),
            "expires_at": round(now + ttl, 3),
            "delivered_at": round(now, 3),
            "replied_at": None,
        }

        done_evt = threading.Event()
        task_state = {
            "event": done_evt,
            "status": "running",
            "reply_text": "",
            "reply_id": None,
            "exit_code": None,
            "started_at": now,
            "finished_at": None,
        }

        with self.lock:
            self._registered[target_id] = {
                "id": target_id,
                "client": client,
                "session": session_uuid,
                "title": target_title,
                "project": folder,
                "pid": None,
                "last_seen": now,
                "cli_status": "working",
            }
            self._messages.append(record)
            self._by_id[msg_id] = record
            self._messages = self._messages[-500:]
            self._cli_tasks[msg_id] = task_state
            self._save_journal_locked()
            self._bump_locked()

        def _worker():
            out_file = None
            tmp_path = None
            try:
                use_doubao_acp = (client == "doubao" and runner._doubao_transport() == "acp")
                if use_doubao_acp:
                    def _on_pid(pid):
                        with self.lock:
                            if target_id in self._registered:
                                self._registered[target_id]["pid"] = pid

                    rc, final_txt, stderr_txt, acp_meta = runner.run_doubao_acp(
                        exe, folder, target_id, text,
                        model=model, effort=effort, permission_mode=permission_mode,
                        timeout_sec=timeout_sec, on_pid=_on_pid,
                    )
                    stdout_txt = final_txt
                    if acp_meta.get("acp_session_id"):
                        with self.lock:
                            if target_id in self._registered:
                                self._registered[target_id]["acp_session_id"] = acp_meta["acp_session_id"]
                                self._registered[target_id]["mcp_injected"] = bool(acp_meta.get("mcp_injected"))
                else:
                    if client == "codex":
                        fd, tmp_path = tempfile.mkstemp(prefix="dd_codex_", suffix=".txt")
                        os.close(fd)
                        out_file = tmp_path

                    cmd, env, stdin_text = runner.build_command(
                        exe, folder, session_uuid, text,
                        model=model, effort=effort, permission_mode=permission_mode, out_file=out_file
                    )
                    proc = subprocess.Popen(
                        cmd,
                        cwd=folder,
                        env=env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    with self.lock:
                        if target_id in self._registered:
                            self._registered[target_id]["pid"] = proc.pid

                    try:
                        raw_out, raw_err = proc.communicate(
                            input=stdin_text.encode("utf-8"), timeout=timeout_sec
                        )
                        rc = proc.returncode
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        raw_out, raw_err = proc.communicate()
                        rc = -1

                    stdout_txt = (raw_out or b"").decode("utf-8", "replace").strip()
                    stderr_txt = (raw_err or b"").decode("utf-8", "replace").strip()

                    final_txt = ""
                    if out_file and Path(out_file).exists():
                        try:
                            final_txt = Path(out_file).read_text(encoding="utf-8", errors="replace").strip()
                        except Exception:
                            final_txt = ""
                    if not final_txt and client == "doubao" and stdout_txt:
                        try:
                            parsed = json.loads(stdout_txt)
                            if isinstance(parsed, dict):
                                res_obj = parsed.get("result")
                                if isinstance(res_obj, dict) and res_obj.get("content") is not None:
                                    final_txt = str(res_obj.get("content")).strip()
                                if parsed.get("session_id"):
                                    with self.lock:
                                        if target_id in self._registered:
                                            self._registered[target_id]["doubao_session_id"] = str(parsed["session_id"])
                        except Exception:
                            pass
                    if not final_txt:
                        final_txt = stdout_txt

                ok_run = (rc == 0 and bool(final_txt))
                if rc == -1:
                    reply_body = f"[{client} CLI 执行超时（>{int(timeout_sec)}s）]" + (f"\n已捕获部分输出：\n{final_txt[-1200:]}" if final_txt else "")
                elif not ok_run:
                    if client == "deepseek" and "MISSING_CREDENTIAL" in (stderr_txt + "\n" + stdout_txt):
                        reply_body = (
                            "[DSH CLI 未配置 DEEPSEEK_API_KEY 凭据]\n"
                            "请在系统环境变量或 DSH Web Models 页面配置 DEEPSEEK_API_KEY 后重试，"
                            "或改用 send_message 向已打开的 DSH 桌面会话发信。"
                        )
                    else:
                        err_snip = (stderr_txt or stdout_txt or f"退出码 {rc}")[-1200:]
                        reply_body = f"[{client} CLI 执行失败（exit={rc}）]\n{err_snip}"
                else:
                    reply_body = final_txt

                # 若子进程尚未主动调 MCP send_message 回复，则由调度器自动回写总线完成闭环
                already_replied = None
                with self.lock:
                    parent = self._by_id.get(msg_id)
                    if parent and parent.get("replied_by"):
                        already_replied = parent.get("replied_by")
                    if target_id in self._registered:
                        self._registered[target_id]["last_seen"] = time.time()
                        self._registered[target_id]["cli_status"] = "idle" if ok_run else "error"

                if already_replied:
                    task_state["reply_id"] = already_replied
                    task_state["reply_text"] = reply_body
                else:
                    res_send = self.send_message(
                        {"text": reply_body, "reply_to": msg_id, "require_reply": False},
                        caller_id=target_id,
                        caller_client=client,
                    )
                    task_state["reply_id"] = res_send.get("id")
                    task_state["reply_text"] = reply_body

                task_state["exit_code"] = rc
                task_state["status"] = "replied" if ok_run else "error"
            except Exception as exc:
                err_msg = f"[{client} CLI 调度异常] {exc}"
                with self.lock:
                    if target_id in self._registered:
                        self._registered[target_id]["cli_status"] = "error"
                        self._registered[target_id]["last_seen"] = time.time()
                res_send = self.send_message(
                    {"text": err_msg, "reply_to": msg_id, "require_reply": False},
                    caller_id=target_id,
                    caller_client=client,
                )
                task_state["reply_id"] = res_send.get("id")
                task_state["reply_text"] = err_msg
                task_state["status"] = "error"
            finally:
                task_state["finished_at"] = time.time()
                if tmp_path:
                    try:
                        Path(tmp_path).unlink(missing_ok=True)
                    except Exception:
                        pass
                done_evt.set()

        t = threading.Thread(target=_worker, name=f"cli-{client}-{msg_id}", daemon=True)
        t.start()

        if wait_sec > 0 and done_evt.wait(timeout=wait_sec):
            dur = round((task_state["finished_at"] or time.time()) - now, 2)
            # 若回程消息发给的是 caller_id，直接标记为已领取免重复未读
            if task_state.get("reply_id") and sender_id != "user:dashboard":
                self.ack_message(task_state["reply_id"], state="delivered", reason="dispatch_task 同步返回已签收")
            return {
                "delivered": True,
                "id": msg_id,
                "session_id": target_id,
                "client": client,
                "state": task_state["status"],
                "reply_id": task_state.get("reply_id"),
                "reply_text": task_state.get("reply_text", ""),
                "exit_code": task_state.get("exit_code"),
                "duration_sec": dur,
                "reason": "CLI 执行完成并已自动回写总线",
            }

        return {
            "delivered": True,
            "id": msg_id,
            "session_id": target_id,
            "client": client,
            "state": "running",
            "reason": f"已通过 {client} CLI 自动唤醒并后台运行中，完成后将自动回信至收件箱（可调用 check_inbox 领取）",
        }

    def ingest_external_events(self, events):
        """只读投影外部协同事件（如 Orca 编排）到内存消息流并触发 SSE 推送。

        严格隔离：
        - 按事件 id 幂等去重；
        - 强制状态为 delivered / replied，绝不进入 queued 收件箱，不干扰 check_inbox / ack；
        - 仅驻留内存，绝不写入或污染 messages-journal.json 的真实 MCP 队列。
        """
        if not events:
            return 0
        added = 0
        now = round(time.time(), 3)
        with self.lock:
            for raw in events:
                if not isinstance(raw, dict):
                    continue
                eid = str(raw.get("id") or "").strip()
                if not eid or eid in self._external_by_id or eid in self._by_id:
                    continue
                state = "replied" if str(raw.get("state") or "") == "replied" else "delivered"
                created_at = float(raw.get("created_at") or now)
                delivered_at = float(raw.get("delivered_at") or created_at)
                replied_at = raw.get("replied_at")
                rec = {
                    "id": eid,
                    "from": str(raw.get("from") or ""),
                    "from_client": str(raw.get("from_client") or "custom"),
                    "from_title": str(raw.get("from_title") or ""),
                    "to": str(raw.get("to") or ""),
                    "to_client": str(raw.get("to_client") or "custom"),
                    "to_title": str(raw.get("to_title") or ""),
                    "chain_id": str(raw.get("chain_id") or ("ext-" + eid)),
                    "pass": int(raw.get("pass") or 1),
                    "reply_to": raw.get("reply_to"),
                    "replied_by": raw.get("replied_by"),
                    "require_reply": bool(raw.get("require_reply", False)),
                    "channel": str(raw.get("channel") or "orca_orch"),
                    "event_kind": str(raw.get("event_kind") or ""),
                    "silent_voice": bool(raw.get("silent_voice", False)),
                    "state": state,
                    "reason": str(raw.get("reason") or ""),
                    "preview": str(raw.get("preview") or ""),
                    "created_at": round(created_at, 3),
                    "delivered_at": round(delivered_at, 3),
                    "replied_at": round(float(replied_at), 3) if replied_at is not None else None,
                    "silent_ack": False,
                }
                self._external_messages.append(rec)
                self._external_by_id[eid] = rec
                added += 1

            if added > 0:
                if len(self._external_messages) > 200:
                    overflow = self._external_messages[:-200]
                    self._external_messages = self._external_messages[-200:]
                    for old in overflow:
                        self._external_by_id.pop(old["id"], None)
                self._bump_locked()
        return added

    @staticmethod
    def _public_summary(m):
        return {
            "id": m["id"],
            "from": m["from"],
            "from_client": m["from_client"],
            "from_title": m["from_title"],
            "to": m["to"],
            "to_client": m["to_client"],
            "to_title": m["to_title"],
            "chain_id": m["chain_id"],
            "pass": m["pass"],
            "reply_to": m.get("reply_to"),
            "replied_by": m.get("replied_by"),
            "require_reply": m.get("require_reply", False),
            "channel": m.get("channel", "mcp_inbox"),
            "event_kind": m.get("event_kind") or "",
            "silent_voice": bool(m.get("silent_voice", False)),
            "state": m["state"],
            "reason": m.get("reason", ""),
            "preview": m.get("preview", ""),
            "created_at": m["created_at"],
            "delivered_at": m.get("delivered_at"),
            "replied_at": m.get("replied_at"),
            "silent_ack": bool(m.get("silent_ack", False)),
        }

    def snapshot(self, limit=30):
        """供仪表盘、小组件与 SSE 推送使用的消息快照（合并真实 MCP 消息与只读外部投影事件）。"""
        now = time.time()
        with self.lock:
            self._prune_locked(now)
            queued = sum(1 for m in self._messages if m["state"] == "queued")
            if self._external_messages:
                merged = list(self._messages[-limit:]) + list(self._external_messages[-limit:])
                merged.sort(key=lambda m: (float(m.get("created_at") or 0.0), str(m.get("id") or "")))
                recent = [self._public_summary(m) for m in reversed(merged[-limit:])]
            else:
                recent = [self._public_summary(m) for m in reversed(self._messages[-limit:])]
            reg_count = len(self._registered)
            ver = self.version
        return {
            "enabled": self.is_enabled(),
            "version": ver,
            "queued": queued,
            "registered": reg_count,
            "total": len(recent),
            "messages": recent,
        }
