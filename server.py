#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
桌面仪表 · 采集、推送与 Agent 互通服务

- 只监听本机回环地址（默认 127.0.0.1），数据不出机器
- 对所有 Agent 默认只读：扫描本地轨迹文件（Claude Code / Antigravity / Codex / DSH / 豆包），
  不改任何客户端配置；互通消息默认走本机中心收件箱（可按需在 config.json 开关主动投递）
- 硬件每秒采集一次，Agent 每 3 秒扫描一次，通过 SSE 实时推给网页与小组件

接口：
  GET  /                    全屏仪表盘页面
  GET  /widget.html         网页版透明小卡片
  GET  /api/config          配置（阈值、卡片开关、互通配置）
  GET  /api/hw              硬件快照（JSON）
  GET  /api/agents          Agent 快照（JSON）
  GET  /api/summary         合并快照（hw + agents + messages，供小组件单次拉取）
  GET  /api/clients         全部支持与预留的 Agent 客户端适配器清单
  GET  /api/stream          SSE 实时推送（hw / agents / messages）
  POST /api/report          自定义脚本/Agent 状态上报
  GET  /api/msg/sessions    统一会话清单（含可达性与未读数）
  POST /api/msg/send        发送跨 Agent 或用户消息
  GET  /api/msg/inbox       领取/查看收件箱消息（支持长轮询 wait）
  POST /api/msg/ack         确认消息状态
  GET  /api/msg/sent        查看发送记录与回执
  GET  /api/msg/history     近期互通消息流
  POST /api/msg/register    MCP 客户端/脚本在线签到
  POST /api/msg/start       预留：拉起新会话
"""

import argparse
import atexit
import base64
import collections
import ctypes
import ctypes.wintypes as wintypes
import glob as globmod
import gzip
import io
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
import urllib.request

try:
    import psutil
except ImportError:
    sys.stderr.write("缺少 psutil，请先执行：python -m pip install psutil\n")
    raise SystemExit(1)

from agent_bus import AgentBus, DEFAULT_MESSAGING_CONFIG, build_adapter_registry
from mcp_manager import McpManager, detect_extra_client_available
from orca_coop_observer import OrcaCoopObserver

def _resolve_base_dir():
    """定位「程序目录」（存放 config.json / *.html / sounds / sensors 的那一层）。

    - 源码运行：本文件所在目录。
    - PyInstaller 冻结运行（server.exe）：sys.frozen 为真，__file__ 指向
      sys._MEIPASS 的临时解包目录，写日志、存配置、放 pid 都会落到临时目录，
      退出即丢。此时取 server.exe 自身所在目录，与源码运行行为一致。

    便携版会把本服务解到 %LOCALAPPDATA% 下的固定目录，因此这里的 BASE_DIR
    指向那个常驻目录，日志与配置得以跨次保留。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _resolve_base_dir()
CONFIG_PATH = BASE_DIR / "config.json"
CONFIG_BAK_PATH = BASE_DIR / "config.json.bak"
DASHBOARD_PATH = BASE_DIR / "dashboard.html"
PID_PATH = BASE_DIR / "server.pid"
LOG_PATH = BASE_DIR / "server.log"
PORT_PATH = BASE_DIR / "server.port"
SOUNDS_DIR = BASE_DIR / "sounds"
AVATARS_DIR = BASE_DIR / "avatars"
AVATAR_MANIFEST_PATH = AVATARS_DIR / "manifest.json"
SOUNDS_PREFS_PATH = SOUNDS_DIR / "prefs.json"
UI_STATE_PATH = BASE_DIR / "ui_state.json"
DATA_PATH = BASE_DIR / "portrait_data.json"
HOST_STATE_PATH = BASE_DIR / "widget-host.json"

# 空转降频：任意 HTTP/SSE 请求都会刷新 Handler.last_client_ts，超过该秒数即视为空闲。
# 空闲时把三条采集/推送环路的间隔放宽（hw 1→3s、agent 3→15s、proc 5→20s），
# 有请求进来立刻恢复并把当前这一轮拉一次，避免用户看到停顿。
IDLE_AFTER_SEC = 30.0
IDLE_INTERVALS = {"hw": 3.0, "agent": 15.0, "proc": 20.0}

# 上传类接口的统一约束（见 docs/settings-api.md §5）
UPLOAD_MAX_BYTES = 4 * 1024 * 1024
# base64 约为原始字节的 4/3，再加 JSON 包装与文件名等字段的余量。
# 上传接口必须用这个上限读 body，否则一张正常立绘（>100 KB）就会被
# 默认的 128 KB 上限挡下，表现为浏览器端 Failed to fetch。
UPLOAD_BODY_MAX_BYTES = (UPLOAD_MAX_BYTES * 4) // 3 + 512 * 1024
# 带图片/音频 base64 的接口，读 body 时用上面的放宽上限
UPLOAD_PATHS = ("/api/avatars/upload", "/api/sounds/upload")
AVATARS_MAX_TOTAL_BYTES = 200 * 1024 * 1024
AVATAR_EXTS = (".png", ".jpg", ".jpeg", ".webp")
AVATAR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
AVATAR_ITEM_ROLES = ("avatar", "led")  # manifest 里两个图片槽位
CLIENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")
LANG_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,7}$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# 布局模块注册表（契约 §3 固定 12 个，顺序即默认渲染顺序）
UI_MODULES = (
    "hero", "kpi", "waves", "sensors", "io", "vram",
    "cputop", "agents", "notes", "mcp", "prompts", "clipboard",
)
UI_MODES = ("portrait", "landscape")

# MCP 互通历史的界面快照上限。三处（/api/summary、SSE、/api/msg/history）必须同值：
# 早前 summary=15 而 SSE=30 的不一致，会让首屏多出来的旧消息被误判为新消息。
MSG_SNAPSHOT_LIMIT = 20

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_LOG_LOCK = threading.RLock()
_SERVER_MUTEX = []  # 持有命名互斥体句柄，进程退出由内核释放


def log(msg, level="INFO"):
    """落盘日志。

    本服务通常由 widget-host.exe 以 --no-browser 无窗口方式拉起，父进程是
    /target:winexe，没有控制台，stderr 直接进黑洞。此前任何启动失败（端口被占、
    依赖缺失、语法错误）都不留痕迹，故障无从定位。所有诊断信息一律写 server.log。
    """
    line = "%s [%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), level, msg)
    try:
        with _LOG_LOCK:
            try:
                if LOG_PATH.exists() and LOG_PATH.stat().st_size > 512 * 1024:
                    backup = BASE_DIR / "server.log.1"
                    try:
                        if backup.exists():
                            backup.unlink()
                    except Exception:
                        pass
                    LOG_PATH.rename(backup)
            except Exception:
                pass
            with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as fh:
                fh.write(line)
    except Exception:
        pass
    try:
        sys.stderr.write(line)
        sys.stderr.flush()
    except Exception:
        pass


def _install_excepthook():
    """未捕获异常落盘：无控制台运行时这是唯一的死因记录。"""
    def _hook(exc_type, exc_value, exc_tb):
        try:
            import traceback as _tb
            log("未捕获异常：\n" + "".join(_tb.format_exception(exc_type, exc_value, exc_tb)), "ERROR")
        except Exception:
            pass

    def _thread_hook(args):
        try:
            import traceback as _tb
            name = getattr(getattr(args, "thread", None), "name", "?")
            log(
                "线程 %s 未捕获异常：\n" % name
                + "".join(_tb.format_exception(args.exc_type, args.exc_value, args.exc_traceback)),
                "ERROR",
            )
        except Exception:
            pass

    sys.excepthook = _hook
    try:
        threading.excepthook = _thread_hook
    except Exception:
        pass


_install_excepthook()

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8780,
    "open_browser": True,
    "hw_interval": 1.0,
    "agent_interval": 3.0,
    "proc_interval": 5.0,
    "sensor_interval": 3.0,
    "disk_interval": 15.0,
    "top_processes": 8,
    "thresholds": {
        "cpu_warn": 80, "cpu_crit": 92,
        "mem_warn": 80, "mem_crit": 92,
        "gpu_temp_warn": 75, "gpu_temp_crit": 88,
        "disk_warn": 85, "disk_crit": 95,
        "working_seconds": 120, "stuck_minutes": 10, "ended_minutes": 30,
    },
    "paths": {
        "doubao_sessions": "",
        "claude_projects": "",
        "codebuddy_projects": "",
        "codex_sessions": "",
        "antigravity_home": "",
        "orca_agy_sessions": "",
        "dsh_sessions": "",
    },
    "messaging": DEFAULT_MESSAGING_CONFIG,
    "cards": [],
}


def _expand_home(text):
    s = str(text or "").strip()
    if not s:
        return ""
    if s == "~":
        return str(Path.home())
    if s.startswith(("~/", "~\\")):
        return str(Path.home() / s[2:])
    return s


def doubao_session_roots(local=None):
    """豆包会话根目录候选表（只含真实存在的）。

    桌面版与 CLI 是两套互不相干的存储：
      - 桌面版：%LOCALAPPDATA%\\Doubao\\User Data\\Default\\.doubao\\...
      - CLI   ：%LOCALAPPDATA%\\doubao_cli\\...
    两者目录结构一致（<session>/agents/<agent>/system/trajectory.jsonl），
    因此交给同一套解析器处理即可。
    """
    local = local or os.environ.get("LOCALAPPDATA", "")
    if not local:
        return []
    local_p = Path(local)
    candidates = [
        # 桌面版（历史默认位置）
        local_p / "Doubao" / "User Data" / "Default" / ".doubao"
        / "agent_mode" / "workspace" / ".sessions",
        # 豆包 CLI
        local_p / "doubao_cli" / "agent_mode" / "workspace" / ".sessions",
    ]
    # CLI 的 agent_mode 下还有一层账号 ID（如 370982222570512）
    try:
        for acct in sorted((local_p / "doubao_cli" / "agent_mode").glob("*/workspace/.sessions")):
            candidates.append(acct)
    except Exception:
        pass

    out, seen = [], set()
    for c in candidates:
        try:
            if not c.is_dir():
                continue
            key = str(c).lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(c)
        except Exception:
            continue
    return out


def _orca_agy_sessions_root(cfg=None):
    """定位 Orca 托管的 Antigravity 会话根目录（支持 config.paths.orca_agy_sessions 覆盖）。"""
    configured = ""
    if isinstance(cfg, dict):
        configured = _expand_home((cfg.get("paths") or {}).get("orca_agy_sessions") or "").strip()
    if configured:
        return Path(configured)
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else (home / "AppData" / "Roaming")
        return base / "orca" / "agy-sessions"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "orca" / "agy-sessions"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else (home / ".config")
    return base / "orca" / "agy-sessions"


def antigravity_brain_roots(cfg=None):
    """Antigravity brain 目录候选表，返回 [(brain_dir: Path, surface: str), ...]。

    覆盖两类运行形态：
      1. 原生安装：antigravity_home 下的 antigravity (Desktop) / antigravity-ide (IDE) / antigravity-cli (CLI)
      2. Orca 托管：%APPDATA%\\orca\\agy-sessions\\<hash>\\brain（或 paths.orca_agy_sessions 指定目录）
    """
    paths = (cfg.get("paths") or {}) if isinstance(cfg, dict) else {}
    gem_home_raw = _expand_home(paths.get("antigravity_home") or "").strip()
    if not gem_home_raw:
        gem_env = os.environ.get("GEMINI_CLI_HOME", "").strip()
        home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
        gem_home_raw = str(Path(gem_env) if gem_env else (home / ".gemini"))

    raw_candidates = []
    gem_home = Path(gem_home_raw)
    if gem_home.is_dir():
        for sub, surface in (
            ("antigravity", "Desktop"),
            ("antigravity-ide", "IDE"),
            ("antigravity-cli", "CLI"),
        ):
            raw_candidates.append((gem_home / sub / "brain", surface))

    orca_root = _orca_agy_sessions_root(cfg)
    if orca_root.is_dir():
        direct_brain = orca_root / "brain"
        if direct_brain.is_dir():
            raw_candidates.append((direct_brain, "Orca"))
        try:
            with os.scandir(orca_root) as it:
                for entry in it:
                    if not entry.is_dir():
                        continue
                    b = Path(entry.path) / "brain"
                    if b.is_dir():
                        raw_candidates.append((b, "Orca"))
        except Exception:
            pass

    out, seen = [], set()
    for brain_dir, surface in raw_candidates:
        try:
            if not brain_dir.is_dir():
                continue
            key = str(brain_dir.resolve()).lower()
        except Exception:
            key = str(brain_dir).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append((brain_dir, surface))
    return out


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            # utf-8-sig：用 PowerShell Set-Content / ConvertTo-Json 保存会写入 BOM，
            # 严格 utf-8 解码会抛 "Unexpected UTF-8 BOM" 并整份丢弃配置。
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception as exc:
            log(f"config.json 读取失败，使用默认配置：{exc}", "WARN")

    # 路径自动发现（配置留空时按系统与环境变量推导，避免写死用户名）
    local = os.environ.get("LOCALAPPDATA", "")
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    paths = cfg["paths"]

    if not paths.get("doubao_sessions") and local:
        paths["doubao_sessions"] = str(doubao_session_roots(local)[0])
    if not paths.get("claude_projects"):
        cdir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        paths["claude_projects"] = str((Path(cdir) if cdir else (home / ".claude")) / "projects")
    if not paths.get("codebuddy_projects"):
        cbdir = os.environ.get("CODEBUDDY_CONFIG_DIR", "").strip()
        paths["codebuddy_projects"] = str((Path(cbdir) if cbdir else (home / ".codebuddy")) / "projects")
    if not paths.get("codex_sessions"):
        codex_home = os.environ.get("CODEX_HOME", "").strip()
        paths["codex_sessions"] = str((Path(codex_home) if codex_home else (home / ".codex")) / "sessions")
    if not paths.get("antigravity_home"):
        gem_home = os.environ.get("GEMINI_CLI_HOME", "").strip()
        paths["antigravity_home"] = str(Path(gem_home) if gem_home else (home / ".gemini"))
    if not paths.get("dsh_sessions"):
        dsh_home = _expand_home(os.environ.get("DSH_HOME", ""))
        paths["dsh_sessions"] = str((Path(dsh_home) if dsh_home else (home / ".dsh")) / "sessions")

    return cfg


# ============================================================
# 设置中心：config.json 写通道（契约 §2）
# ============================================================

# 数值型键的夹取区间。越界一律夹到边界并回执实际生效值，不报错（契约 §2 表格）。
_CFG_INTERVALS = {
    "hw_interval": (0.3, 10.0),
    "agent_interval": (1.0, 60.0),
    "proc_interval": (1.0, 120.0),
    "sensor_interval": (1.0, 60.0),
    "disk_interval": (5.0, 300.0),
    "top_processes": (3, 30),
}

# thresholds.* 中语义特殊的三个（分钟/秒）走单独区间，其余统一 0~100
_TH_SPECIAL = {
    "working_seconds": (5, 3600),
    "stuck_minutes": (1, 180),
    "ended_minutes": (1, 720),
}

# 顶层白名单：只有这 8 个标量键可以直接写，其余走子表（thresholds/paths/messaging/cards）
_CFG_TOP_KEYS = (
    "host", "port", "open_browser",
    "hw_interval", "agent_interval", "proc_interval", "sensor_interval", "disk_interval",
    "top_processes",
)
_CFG_DICT_TABLES = ("thresholds", "paths", "messaging")
_CFG_NEEDS_RESTART = ("host", "port")


def _clamp(value, lo, hi, want_int=False):
    """把 value 夹到 [lo, hi]；无法转成数字时返回 None（由调用方拒绝）。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    f = min(max(f, float(lo)), float(hi))
    return int(round(f)) if want_int else f


def _save_json_atomic(path, payload, indent=2, backup=None):
    """原子写 JSON：先落 .tmp 再 os.replace，任何异常都不留半截文件。

    backup 给定时先把现有目标文件复制一份（写失败时用户仍有旧文件可用）。
    """
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        if backup is not None and path.exists():
            try:
                shutil.copy2(path, backup)
            except Exception as exc:
                log("备份 %s 失败（继续写入）：%s" % (Path(backup).name, exc), "WARN")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception as exc:
        log("写入 %s 失败：%s" % (path.name, exc), "ERROR")
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        return False


def save_config_patch(cfg, patch):
    """把 patch 应用到 cfg 并原子落盘，返回 (applied, needs_restart, rejected)。

    - 白名单：不在 config.json 已知键内的路径一律进 rejected；
    - 夹取：数值越界夹到边界，回执的是【实际生效值】，不报错；
    - host/port 只写盘并进 needs_restart（监听地址只能启动时决定），其余热生效。
    """
    applied, needs_restart, rejected = [], [], []
    if not isinstance(patch, dict) or not patch:
        return applied, needs_restart, ["<空 patch>"]

    changes = {}   # 扁平化后的 "阈值.键" -> 新值，最后统一写回

    for key, value in patch.items():
        if key in _CFG_DICT_TABLES:
            # 子表逐键校验，未列出的键直接拒绝（避免把未知字段写进 config.json）
            if not isinstance(value, dict):
                rejected.append(key)
                continue
            if key == "messaging":
                # /api/settings 返回的是合并默认值后的 messaging，前端大概率整块回传；
                # 因此「已知键」取 config.json 现有键 ∪ DEFAULT_MESSAGING_CONFIG 键。
                known_sub = set(cfg.get(key) or {}) | set(DEFAULT_MESSAGING_CONFIG)
            else:
                known_sub = set(cfg.get(key) or {})
            for sub, sval in value.items():
                dotted = "%s.%s" % (key, sub)
                if sub not in known_sub:
                    rejected.append(dotted)
                    continue
                if key == "thresholds":
                    lo, hi = _TH_SPECIAL.get(sub, (0, 100))
                    got = _clamp(sval, lo, hi, want_int=True)
                elif key == "paths":
                    if not isinstance(sval, str):
                        rejected.append(dotted)
                        continue
                    got = _expand_home(sval).strip()[:1024]
                else:  # messaging：结构自由，原样接收（AgentBus 自己会做默认值合并）
                    got = sval
                if got is None:
                    rejected.append(dotted)
                    continue
                changes[dotted] = (key, sub, got)
            continue

        if key == "cards":
            if not isinstance(value, list):
                rejected.append(key)
                continue
            clean = []
            for item in value:
                if (isinstance(item, dict) and isinstance(item.get("id"), str)
                        and item["id"].strip() and len(item["id"]) <= 40):
                    clean.append({"id": item["id"].strip()[:40], "enabled": bool(item.get("enabled", True))})
                else:
                    rejected.append("cards[]")
            changes[key] = (None, None, clean[:64])
            continue

        if key not in _CFG_TOP_KEYS:
            rejected.append(key)
            continue

        if key == "host":
            got = value.strip()[:128] if isinstance(value, str) else None
            if not got:
                rejected.append(key)
                continue
        elif key == "port":
            got = _clamp(value, 1, 65535, want_int=True)
            if got is None:
                rejected.append(key)
                continue
        elif key == "open_browser":
            got = bool(value)
        else:
            lo, hi = _CFG_INTERVALS[key]
            got = _clamp(value, lo, hi, want_int=(key == "top_processes"))
            if got is None:
                rejected.append(key)
                continue
        changes[key] = (None, None, got)

    # 契约 §2 第 1 条：未知键进 rejected 数组并【整体】返回 400 —— 一个未知键就整体不落盘，
    # 避免出现「一半写进去、一半被拒」的半途状态，前端重试时也无从判断实际生效了什么。
    if rejected:
        return [], [], rejected

    for path_key, (table, sub, got) in changes.items():
        if table is None:
            cfg[path_key] = got
        else:
            cfg.setdefault(table, {})[sub] = got
        applied.append(path_key)
        if path_key in _CFG_NEEDS_RESTART:
            needs_restart.append(path_key)

    if applied:
        # 落盘用 patch 合并后的 cfg：与内存保持同一份，避免重启后行为不一致
        if not _save_json_atomic(CONFIG_PATH, cfg, backup=CONFIG_BAK_PATH):
            return [], [], applied  # 写盘失败：全部当作未生效
        log("设置已更新：%s%s" % (
            ", ".join(applied[:12]) + ("…" if len(applied) > 12 else ""),
            "（需重启：%s）" % ",".join(needs_restart) if needs_restart else "",
        ))
    return applied, needs_restart, rejected


# ============================================================
# 布局与模块（ui_state.json）—— 契约 §3
# ============================================================

# 12 个模块的默认 w×h。取值刻意对齐当前 portrait.html 的实际视觉：
# hero/kpi/waves/mcp 各占满 12 列，sensors+io、vram+cputop、prompts+clipboard 两两一行，
# agents+notes 一行。这样 ui_state.json 尚未生成时首屏与改造前基本一致。
_UI_DEFAULT_MODS = {
    "hero":      {"enabled": True, "w": 12, "h": 14},
    "kpi":       {"enabled": True, "w": 12, "h": 11},
    "waves":     {"enabled": True, "w": 12, "h": 9},
    "sensors":   {"enabled": True, "w": 6,  "h": 12},
    "io":        {"enabled": True, "w": 6,  "h": 12},
    "vram":      {"enabled": True, "w": 6,  "h": 10},
    "cputop":    {"enabled": True, "w": 6,  "h": 10},
    "agents":    {"enabled": True, "w": 7,  "h": 40},
    "notes":     {"enabled": True, "w": 5,  "h": 40},
    "mcp":       {"enabled": True, "w": 12, "h": 22},
    "prompts":   {"enabled": True, "w": 6,  "h": 18},
    "clipboard": {"enabled": True, "w": 6,  "h": 18},
}

UI_PERF_PROFILES = ("high", "balanced", "eco")
UI_VOICE_MODES = ("off", "coop", "always")
UI_VOICE_LANGS = ("zh", "ja")


def ui_default_layout():
    return {
        "order": list(UI_MODULES),
        "mods": {m: dict(v) for m, v in _UI_DEFAULT_MODS.items()},
    }


def ui_default_voice():
    return {
        "mode": "coop",
        "volume": 0.7,
        "lang_map": {},
    }


def ui_default_state():
    return {
        "version": 1,
        "layouts": {mode: ui_default_layout() for mode in UI_MODES},
        "agents": {"custom": [], "visible": {}, "orbit": {}},
        "perf": {"profile": "balanced", "idle_throttle": True},
        "voice": ui_default_voice(),
    }


def _ui_norm_layout(raw, fallback):
    """把一份 layout 规范成 {order, mods}：补全缺失模块、夹取 w/h、去重。"""
    base_order = list(fallback.get("order") or UI_MODULES)
    base_mods = fallback.get("mods") or {}

    order = []
    seen = set()
    for mid in (raw.get("order") if isinstance(raw, dict) else None) or []:
        mid = str(mid).strip()
        if mid in _UI_DEFAULT_MODS and mid not in seen:
            seen.add(mid)
            order.append(mid)
    # 缺失的模块自动补到末尾（契约 §3 校验要求）
    for mid in base_order:
        if mid not in seen:
            seen.add(mid)
            order.append(mid)

    mods = {}
    raw_mods = raw.get("mods") if isinstance(raw, dict) else None
    for mid in _UI_DEFAULT_MODS:
        dflt = dict(base_mods.get(mid) or _UI_DEFAULT_MODS[mid])
        cur = raw_mods.get(mid) if isinstance(raw_mods, dict) else None
        if not isinstance(cur, dict):
            mods[mid] = dflt
            continue
        w = _clamp(cur.get("w", dflt["w"]), 1, 12, want_int=True)
        h = _clamp(cur.get("h", dflt["h"]), 4, 200, want_int=True)
        mods[mid] = {
            "enabled": bool(cur.get("enabled", dflt.get("enabled", True))),
            "w": w if w is not None else dflt["w"],
            "h": h if h is not None else dflt["h"],
        }
    return {"order": order, "mods": mods}


def _ui_norm_perf(raw, fallback=None):
    fallback = fallback or {}
    out = {
        "profile": fallback.get("profile", "balanced"),
        "idle_throttle": bool(fallback.get("idle_throttle", True)),
    }
    if isinstance(raw, dict):
        p = str(raw.get("profile") or "").strip().lower()
        if p in UI_PERF_PROFILES:
            out["profile"] = p
        if "idle_throttle" in raw:
            out["idle_throttle"] = bool(raw.get("idle_throttle"))
    return out


def _ui_norm_voice_volume(val, fallback=0.7):
    try:
        v = float(val)
    except (TypeError, ValueError):
        return fallback
    if v != v:  # NaN
        return fallback
    if v > 1.01:
        v = v / 100.0
    if v < 0.0:
        v = 0.0
    if v > 1.0:
        v = 1.0
    return round(v, 2)


def _ui_norm_voice_lang_map(raw, limit=200):
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        aid_raw = str(k or "").strip()
        if not aid_raw or not CLIENT_ID_RE.match(aid_raw):
            continue
        aid = aid_raw.lower()
        lg = str(v or "").strip().lower()
        if lg in UI_VOICE_LANGS:
            out[aid] = lg
        if len(out) >= limit:
            break
    return out


def _ui_norm_voice(raw, fallback=None):
    base = fallback if isinstance(fallback, dict) else ui_default_voice()
    mode = str(base.get("mode") or "coop").strip().lower()
    if mode not in UI_VOICE_MODES:
        mode = "coop"
    vol = _ui_norm_voice_volume(base.get("volume", 0.7), 0.7)
    lang_map = _ui_norm_voice_lang_map(base.get("lang_map"))
    if isinstance(raw, dict):
        m = str(raw.get("mode") or "").strip().lower()
        if m in UI_VOICE_MODES:
            mode = m
        if "volume" in raw:
            vol = _ui_norm_voice_volume(raw.get("volume"), vol)
        if "lang_map" in raw and isinstance(raw.get("lang_map"), dict):
            incoming = _ui_norm_voice_lang_map(raw.get("lang_map"))
            if raw.get("lang_map_replace"):
                lang_map = incoming
            else:
                lang_map.update(incoming)
    return {"mode": mode, "volume": vol, "lang_map": lang_map}


def _ui_norm_custom_agents(raw, limit=50):
    """自定义 Agent 定义过滤：只保留合法 id + 合法 discover 结构。"""
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or "").strip()
        if not CLIENT_ID_RE.match(aid) or any(x.get("id") == aid for x in out):
            continue
        out.append(_norm_agent_def(item))
        if len(out) >= limit:
            break
    return out


def _ui_norm_visible(raw, limit=200):
    """「在看板中显示」开关表：{agent_id: bool}。

    只保留键名合法的条目；没出现在表里的 Agent 由前端按默认规则判定
    （available / 有会话 / 自定义 → 显示），这样新装的客户端不用手动登记。
    """
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        aid = str(k or "").strip()
        if not aid or not CLIENT_ID_RE.match(aid):
            continue
        out[aid] = bool(v)
        if len(out) >= limit:
            break
    return out


def _norm_agent_def(item):
    """规范化一条自定义 Agent 定义（供 ui_state.json 与服务端扫描复用）。"""
    disc = item.get("discover") if isinstance(item.get("discover"), dict) else {}
    kind = str(disc.get("kind") or "none").strip().lower()
    if kind not in ("jsonl", "mtime", "none"):
        kind = "none"
    paths = []
    for p in (disc.get("paths") or [])[:8]:
        s = str(p or "").strip()
        if s:
            paths.append(s[:512])
    fields = {}
    if isinstance(disc.get("fields"), dict):
        for k in ("title", "text", "ts"):
            v = str(disc["fields"].get(k) or "").strip()
            if v:
                fields[k] = v[:120]
    return {
        "id": str(item.get("id") or "").strip(),
        "label": clean_text(item.get("label"), 40) or str(item.get("id") or ""),
        "short": clean_text(item.get("short"), 12) or str(item.get("id") or "")[:6],
        "color": str(item.get("color") or "#7cc4fa")[:9],
        "icon": str(item.get("icon") or "")[:160],
        "cli_dispatch": bool(item.get("cli_dispatch")),
        "avatar": str(item.get("avatar") or "")[:160],
        "voice_dir": str(item.get("voice_dir") or "")[:160],
        "tier": "custom",
        "origin": "custom",
        "discover": {"kind": kind, "paths": paths, "fields": fields},
    }


def load_ui_state():
    """读 ui_state.json。

    - 文件缺失 → 返回内置默认，且【不写盘】（契约 §3）
    - 文件损坏 → 记 WARN 返回默认，且【不覆盖用户文件】
    """
    default = ui_default_state()
    if not UI_STATE_PATH.exists():
        return default
    try:
        # utf-8-sig：与 config.json 一样兼容 PowerShell 写出的 BOM
        raw = json.loads(UI_STATE_PATH.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        log("ui_state.json 解析失败，本次使用默认布局（不改动该文件）：%s" % exc, "WARN")
        return default
    if not isinstance(raw, dict):
        log("ui_state.json 根节点不是对象，本次使用默认布局（不改动该文件）", "WARN")
        return default

    out = ui_default_state()
    ver = _clamp(raw.get("version"), 1, 9999, want_int=True)
    out["version"] = ver or 1

    raw_layouts = raw.get("layouts") if isinstance(raw.get("layouts"), dict) else {}
    for mode in UI_MODES:
        out["layouts"][mode] = _ui_norm_layout(raw_layouts.get(mode), ui_default_layout())

    raw_agents = raw.get("agents") if isinstance(raw.get("agents"), dict) else {}
    out["agents"]["custom"] = _ui_norm_custom_agents(raw_agents.get("custom"))
    out["agents"]["visible"] = _ui_norm_visible(raw_agents.get("visible"))
    out["agents"]["orbit"] = _ui_norm_visible(raw_agents.get("orbit"))

    out["perf"] = _ui_norm_perf(raw.get("perf"))
    out["voice"] = _ui_norm_voice(raw.get("voice"))
    return out


def save_ui_state(data):
    """原子写 ui_state.json；失败返回 False 且不改动原文件。"""
    return _save_json_atomic(UI_STATE_PATH, data)


class UIStateStore:
    """ui_state.json 的内存视图 + 单调 revision（供 SSE `event: ui` 使用）。"""

    def __init__(self, path=None):
        self.path = Path(path) if path else UI_STATE_PATH
        self.lock = threading.RLock()
        self.data = load_ui_state()
        self.revision = 0
        self.kind = "layout"
        self._dirty_ts = 0.0

    # ---------- 读 ----------
    def get(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

    def layouts(self):
        with self.lock:
            return json.loads(json.dumps(self.data.get("layouts") or {}))

    def perf(self):
        with self.lock:
            return dict(self.data.get("perf") or {})

    def custom_agents(self):
        with self.lock:
            return [dict(a) for a in (self.data.get("agents") or {}).get("custom", [])]

    def visible_agents(self):
        """「在看板中显示」开关表；未登记的 Agent 由调用方按默认规则判断。"""
        with self.lock:
            return dict((self.data.get("agents") or {}).get("visible") or {})

    def orbit_agents(self):
        """「在星轨中显示」开关表；未登记的 Agent 由调用方按默认规则判断。"""
        with self.lock:
            return dict((self.data.get("agents") or {}).get("orbit") or {})

    def idle_throttle_enabled(self):
        with self.lock:
            return bool((self.data.get("perf") or {}).get("idle_throttle", True))

    # ---------- 写 ----------
    def _commit(self, kind):
        """落盘 + revision 自增。返回 revision；写盘失败返回 None。"""
        self.revision += 1
        self.kind = kind
        self._dirty_ts = time.time()
        if not save_ui_state(self.data):
            self.revision -= 1
            return None
        return self.revision

    def update(self, payload):
        """局部更新。返回 (revision, error)。error 非空时 status 用 400。"""
        with self.lock:
            changed_kind = None

            layout = payload.get("layout")
            if layout is not None:
                if not isinstance(layout, dict):
                    return None, "layout 必须是对象"
                mode = str(layout.get("mode") or "").strip().lower()
                if mode not in UI_MODES:
                    return None, "mode 只接受 portrait / landscape"
                cur = self.data["layouts"].get(mode) or ui_default_layout()
                # 允许只传 order 或只传 mods：缺的沿用当前值
                merged = {
                    "order": layout.get("order", cur.get("order")),
                    "mods": layout.get("mods", cur.get("mods")),
                }
                self.data["layouts"][mode] = _ui_norm_layout(merged, cur)
                changed_kind = "layout"

            perf = payload.get("perf")
            if perf is not None:
                if not isinstance(perf, dict):
                    return None, "perf 必须是对象"
                merged_perf = dict(self.data.get("perf") or {})
                merged_perf.update(
                    {k: v for k, v in perf.items() if k in ("profile", "idle_throttle")}
                )
                self.data["perf"] = _ui_norm_perf(merged_perf, self.data.get("perf"))
                changed_kind = changed_kind or "perf"

            agents = payload.get("agents")
            if agents is not None:
                if not isinstance(agents, dict):
                    return None, "agents 只接受 { custom / visible / orbit }"
                if "custom" in agents:
                    self.data["agents"]["custom"] = _ui_norm_custom_agents(agents.get("custom"))
                    changed_kind = "agents"
                if "visible" in agents:
                    cur_vis = dict((self.data.get("agents") or {}).get("visible") or {})
                    cur_vis.update(_ui_norm_visible(agents.get("visible")))
                    self.data["agents"]["visible"] = cur_vis
                    changed_kind = changed_kind or "agents"
                if "orbit" in agents:
                    cur_orb = dict((self.data.get("agents") or {}).get("orbit") or {})
                    cur_orb.update(_ui_norm_visible(agents.get("orbit")))
                    self.data["agents"]["orbit"] = cur_orb
                    changed_kind = changed_kind or "agents"

            voice = payload.get("voice")
            if voice is not None:
                if not isinstance(voice, dict):
                    return None, "voice 必须是对象"
                cur_voice = self.data.get("voice") or ui_default_voice()
                self.data["voice"] = _ui_norm_voice(voice, cur_voice)
                changed_kind = changed_kind or "voice"

            ver = _clamp(payload.get("version"), 1, 9999, want_int=True)
            if ver:
                self.data["version"] = ver

            if changed_kind is None:
                return None, "没有可更新的字段（layout / perf / agents / voice）"
            rev = self._commit(changed_kind)
            if rev is None:
                return None, "ui_state.json 写入失败"
            return rev, None

    def reset(self, mode=None):
        """恢复默认布局；mode 为空时竖横屏全部恢复。返回 (revision, error)。"""
        with self.lock:
            if mode:
                mode = str(mode).strip().lower()
                if mode not in UI_MODES:
                    return None, "mode 只接受 portrait / landscape"
                self.data["layouts"][mode] = ui_default_layout()
            else:
                for m in UI_MODES:
                    self.data["layouts"][m] = ui_default_layout()
            rev = self._commit("layout")
            if rev is None:
                return None, "ui_state.json 写入失败"
            return rev, None

    def set_custom_agents(self, items, kind="agents"):
        """整体替换自定义 Agent 列表（供 /api/agents/defs 使用）。"""
        with self.lock:
            self.data["agents"]["custom"] = _ui_norm_custom_agents(items)
            rev = self._commit(kind)
            return rev, list(self.data["agents"]["custom"])

    def bump(self, kind):
        """仅递增 revision（头像/语音等不落在 ui_state.json 的变更用）。"""
        with self.lock:
            self.revision += 1
            self.kind = kind
            return self.revision


def parse_ts(text):
    """ISO 时间戳或 epoch 毫秒/秒 -> epoch 秒；解析不了返回 None。"""
    if text is None or text == "":
        return None
    if isinstance(text, (int, float)):
        val = float(text)
        return val / 1000.0 if val > 1e12 else val
    try:
        s = str(text).strip().replace("Z", "+00:00")
        m = re.match(r"(.*\.\d{6})\d*([+-]\d\d:\d\d)$", s)
        if m:
            s = m.group(1) + m.group(2)
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def to_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def clean_text(text, limit=60):
    if not text:
        return ""
    s = str(text)
    # 去掉 markdown 链接 [name](url) -> name 以及粗体/标题符号，让实时预览更清爽
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[#*`]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


_TOOL_ZH = {
    "run_command": "执行命令",
    "read_file": "读取文件",
    "write_file": "写入文件",
    "edit_file": "修改文件",
    "search_web": "联网搜索",
    "invoke_subagent": "调用子代理",
    "send_message": "发送消息",
    "ask_question": "等待用户选择",
    "call_mcp_tool": "调用 MCP",
    "Bash": "执行命令",
    "Read": "读取文件",
    "Edit": "修改文件",
    "Write": "写入文件",
    "Grep": "搜索代码",
    "Glob": "查找文件",
    "WebFetch": "抓取网页",
    "WebSearch": "联网搜索",
    "shell_command": "执行命令",
    "exec_command": "执行命令",
    "apply_patch": "应用补丁",
}


def _friendly_tools(names):
    meta = {"update_focus", "update_steps"}
    cleaned = [n for n in names if n and n not in meta] or [n for n in names if n]
    if not cleaned:
        return ""
    zh = []
    for n in cleaned:
        lbl = _TOOL_ZH.get(n, n)
        if lbl not in zh:
            zh.append(lbl)
    return "正在" + "、".join(zh)[:36]


def _clean_ag_user_content(raw):
    """提取 Antigravity `<USER_REQUEST>` 内的用户原文，去除附加元数据与 Orca 系统模板壳。"""
    s = str(raw or "")
    if "<USER_REQUEST>" in s and "</USER_REQUEST>" in s:
        s = s.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
    for open_tag, close_tag in (
        ("<ADDITIONAL_METADATA>", "</ADDITIONAL_METADATA>"),
        ("<USER_SETTINGS_CHANGE>", "</USER_SETTINGS_CHANGE>"),
        ("<CONTEXT_SUMMARY>", "</CONTEXT_SUMMARY>"),
    ):
        while open_tag in s and close_tag in s:
            a = s.find(open_tag)
            b = s.find(close_tag, a)
            if b < 0:
                break
            s = s[:a] + s[b + len(close_tag):]
    s = s.strip()
    if not s:
        return ""

    # 1) Orca dispatched worker 模板：正文在 === TASK === 之后
    if "=== TASK ===" in s:
        task_body = s.split("=== TASK ===", 1)[1].strip()
        if task_body:
            return task_body

    # 2) Orca 首轮引导模板：[Orca: you are in your first run...]
    if s.startswith("[Orca: you are in your first run"):
        paras = [p.strip() for p in re.split(r"\n\s*\n", s) if p.strip()]
        kept = []
        for p in paras:
            if p.startswith(("[Orca", "## ", "- ", "Orca: you were just created")):
                continue
            kept.append(p)
        return "\n".join(kept).strip()

    # 3) Orca 规则更新包：[Orca rules update...]
    if s.startswith("[Orca rules update"):
        # 若末尾包含编排邮件 Subject，提取 Subject 作为可读标题；纯规则更新返回空以继续找真实用户输入
        m_subj = re.search(r"(?m)^Subject:\s*(.+)$", s)
        if m_subj:
            return m_subj.group(1).strip()
        return ""

    # 4) 其他 [Orca: ...] 通知/信封前缀
    if s.startswith("[Orca:"):
        m_subj = re.search(r"(?m)^Subject:\s*(.+)$", s)
        if m_subj:
            return m_subj.group(1).strip()
        lines = []
        for ln in s.splitlines():
            st_ln = ln.strip()
            if not st_ln or st_ln.startswith(("[Orca:", "────", "───")):
                continue
            lines.append(st_ln)
        return " ".join(lines).strip()

    return s


# 可选 zstd 解压支持（Python 3.14 内置 compression.zstd 或第三方 zstandard）
def _open_zstd_lines(path, max_bytes=262144):
    try:
        import compression.zstd as zstd_mod  # Python 3.14+
        with open(path, "rb") as raw_f:
            with zstd_mod.open(raw_f, "rb") as zf:
                data = zf.read(max_bytes)
        return [ln for ln in data.split(b"\n") if ln.strip()]
    except Exception:
        pass
    try:
        import zstandard  # 可选依赖
        dctx = zstandard.ZstdDecompressor()
        with open(path, "rb") as raw_f:
            with dctx.stream_reader(raw_f) as reader:
                data = reader.read(max_bytes)
        return [ln for ln in data.split(b"\n") if ln.strip()]
    except Exception:
        return None


def _zstd_tail_lines(path, tail_bytes=393216, head_lines=60):
    """解压 zstd 会话并返回「开头若干行 + 尾部若干字节」的行。

    为什么不能只读前 N 字节：DSH 的 session.v4.jsonl.zstd 是单一 zstd 帧
    顺序写入，解压后会到十几 MB，而 zstd 的尾部并没有可随机访问的索引。
    旧实现 `_open_zstd_lines(path, max_bytes)` 只解压了文件**开头**的字节，
    等于只看到会话最初的事件——最新的 step/start、tool/call、assistant/message
    全在文件末尾，于是状态判定永远拿不到实时信号，只能退化成按 mtime 猜。

    这里改成：流式解压全部内容，但只保留头部 head_lines 行与末尾 tail_bytes
    字节，内存与返回量都是常数级，不会因为会话变长而膨胀。
    返回 (lines, ok)：ok=False 表示本次没能解压（让调用方退回旧逻辑）。
    """
    readers = []
    try:
        import compression.zstd as zstd_mod  # Python 3.14+
        readers.append(("mod", zstd_mod))
    except Exception:
        pass
    try:
        import zstandard
        readers.append(("pkg", zstandard))
    except Exception:
        pass

    chunk = 1 << 20
    for kind, mod in readers:
        try:
            head = []
            tail = b""
            leftover = b""
            with open(path, "rb") as raw_f:
                reader = mod.open(raw_f, "rb") if kind == "mod" else \
                    mod.ZstdDecompressor().stream_reader(raw_f)
                try:
                    while True:
                        buf = reader.read(chunk)
                        if not buf:
                            break
                        if len(head) < head_lines:
                            # 拼上上次的半行，按行切分后留下最后一段残行
                            parts = (leftover + buf).split(b"\n")
                            leftover = parts.pop() if parts else b""
                            need = head_lines - len(head)
                            for ln in parts[:need]:
                                if ln.strip():
                                    head.append(ln)
                        # 尾部缓冲：只在超过阈值时才裁剪，避免每块都整体拷贝
                        tail = tail + buf
                        if len(tail) > tail_bytes * 2:
                            tail = tail[-tail_bytes:]
                finally:
                    try:
                        reader.close()
                    except Exception:
                        pass
            if len(tail) > tail_bytes:
                tail = tail[-tail_bytes:]
            body = [ln for ln in tail.split(b"\n") if ln.strip()]
            # 头部与尾部可能重叠（小文件），按内容去重保持顺序
            merged = list(head)
            seen = set(head)
            for ln in body:
                if ln not in seen:
                    merged.append(ln)
            return merged, True
        except Exception:
            continue
    return None, False


# ============================================================
# 硬件采集
# ============================================================

_CPU_NAME_CACHE = None


def _cpu_name():
    global _CPU_NAME_CACHE
    if _CPU_NAME_CACHE is None:
        name = platform.processor() or "CPU"
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                name = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except Exception:
            pass
        _CPU_NAME_CACHE = name
    return _CPU_NAME_CACHE


class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMem(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class _NvmlProcV2(ctypes.Structure):
    _fields_ = [
        ("pid", ctypes.c_uint),
        ("usedGpuMemory", ctypes.c_ulonglong),
        ("gpuInstanceId", ctypes.c_uint),
        ("computeInstanceId", ctypes.c_uint),
    ]


class _PdhCounterValue(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("largeValue", ctypes.c_longlong)]


class _PdhCounterItemW(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPCWSTR), ("FmtValue", _PdhCounterValue)]


class _PdhCounterItemD(ctypes.Structure):
    """PDH_FMT_COUNTERVALUE_ITEM_DOUBLE：按 DOUBLE 取格式化值时的返回项。"""
    _fields_ = [("szName", wintypes.LPWSTR), ("CStatus", wintypes.DWORD), ("dValue", ctypes.c_double)]


class _GpuVramMonitor:
    """读取 Windows GPU 进程实际驻留显存（PDH Local Usage 优先，Dedicated 兜底，NVML 补充），零子进程开销。

    注：Windows PDH 的 Dedicated Usage 统计进程挂账配额，长期运行 3D 渲染软件时常出现
    单进程虚高甚至超过物理显存总量；Local Usage 反映当前实际驻留在本地物理显存中的大小。
    """

    PDH_FMT_LARGE = 0x00000400

    def __init__(self, nvml=None):
        self._nvml = nvml
        self._pdh = None
        self._query = None
        self._counter = None
        self._init_pdh()

    def _init_pdh(self):
        if os.name != "nt":
            return
        try:
            pdh = ctypes.WinDLL("pdh.dll")
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
            ]
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            q = ctypes.c_void_p()
            c = ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
                return
            added = False
            for path in (
                r"\GPU Process Memory(*)\Local Usage",
                r"\GPU Process Memory(*)\Dedicated Usage",
            ):
                if pdh.PdhAddEnglishCounterW(q, path, 0, ctypes.byref(c)) == 0:
                    added = True
                    break
            if not added:
                pdh.PdhCloseQuery(q)
                return
            self._pdh = pdh
            self._query = q
            self._counter = c
        except Exception:
            self._pdh = None
            self._query = None
            self._counter = None

    def _read_pdh_bytes(self):
        if not self._pdh or not self._query or not self._counter:
            return {}
        try:
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return {}
            buf_sz = wintypes.DWORD(0)
            item_cnt = wintypes.DWORD(0)
            self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, self.PDH_FMT_LARGE, ctypes.byref(buf_sz), ctypes.byref(item_cnt), None
            )
            if buf_sz.value <= 0 or item_cnt.value <= 0:
                return {}
            buf = (ctypes.c_byte * buf_sz.value)()
            rc = self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, self.PDH_FMT_LARGE, ctypes.byref(buf_sz), ctypes.byref(item_cnt), buf
            )
            if rc != 0:
                return {}
            items = ctypes.cast(buf, ctypes.POINTER(_PdhCounterItemW))
            by_pid = {}
            for i in range(item_cnt.value):
                if items[i].FmtValue.CStatus not in (0, 1):
                    continue
                val = items[i].FmtValue.largeValue
                if val <= 0:
                    continue
                nm = items[i].szName or ""
                m = re.search(r"pid_(\d+)_", nm)
                if m:
                    pid = int(m.group(1))
                    by_pid[pid] = by_pid.get(pid, 0) + val
            return by_pid
        except Exception:
            return {}

    def _read_nvml_bytes(self):
        if not self._nvml or not self._nvml.ok or self._nvml.lib is None:
            return {}
        lib = self._nvml.lib
        by_pid = {}
        try:
            cnt_dev = ctypes.c_uint(0)
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(cnt_dev)) != 0 or cnt_dev.value == 0:
                return {}
            for idx in range(cnt_dev.value):
                h = ctypes.c_void_p()
                if lib.nvmlDeviceGetHandleByIndex_v2(idx, ctypes.byref(h)) != 0:
                    continue
                for fn_name in (
                    "nvmlDeviceGetComputeRunningProcesses_v3",
                    "nvmlDeviceGetGraphicsRunningProcesses_v3",
                ):
                    fn = getattr(lib, fn_name, None)
                    if fn is None:
                        continue
                    cap = 64
                    for _ in range(2):
                        c = ctypes.c_uint(cap)
                        arr = (_NvmlProcV2 * cap)()
                        rc = fn(h, ctypes.byref(c), arr)
                        if rc == 7 and c.value > cap:
                            cap = min(512, c.value + 16)
                            continue
                        if rc == 0:
                            for i in range(c.value):
                                pid = int(arr[i].pid)
                                raw_mem = int(arr[i].usedGpuMemory)
                                valid_mem = raw_mem if 0 < raw_mem < (1 << 50) else 0
                                if pid > 0:
                                    by_pid[pid] = max(by_pid.get(pid, 0), valid_mem)
                        break
        except Exception:
            pass
        return by_pid

    def scan(self, limit=8):
        by_pid = self._read_pdh_bytes()
        nv_pid = self._read_nvml_bytes()
        for pid, b in nv_pid.items():
            if b > by_pid.get(pid, 0):
                by_pid[pid] = b
            elif pid not in by_pid and not by_pid:
                by_pid[pid] = b

        grouped = {}
        for pid, vram_b in by_pid.items():
            if vram_b < 4 * 1048576 and len(by_pid) > limit:
                continue
            try:
                p = psutil.Process(pid)
                name = p.name()
                ram_b = p.memory_info().rss
            except Exception:
                continue
            key = name.lower()
            entry = grouped.get(key)
            if entry is None:
                grouped[key] = {
                    "name": name,
                    "pid": pid,
                    "count": 1,
                    "vram_b": vram_b,
                    "ram_b": ram_b,
                    "_max_b": vram_b,
                }
            else:
                entry["count"] += 1
                entry["vram_b"] += vram_b
                entry["ram_b"] += ram_b
                if vram_b > entry["_max_b"]:
                    entry["_max_b"] = vram_b
                    entry["pid"] = pid

        rows = sorted(grouped.values(), key=lambda x: (x["vram_b"], x["ram_b"]), reverse=True)
        out = []
        for r in rows[:limit]:
            out.append({
                "name": r["name"],
                "pid": r["pid"],
                "count": r["count"],
                "vram_mb": round(r["vram_b"] / 1048576.0, 1),
                "mem_mb": round(r["ram_b"] / 1048576.0, 1),
            })
        return out

    def close(self):
        if self._pdh and self._query:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._query = None
            self._counter = None


class _NvmlGpu:
    """直接调用 NVIDIA 显卡驱动自带的 nvml.dll 读取 GPU 指标，0 子进程开销。"""

    def __init__(self):
        self.lib = None
        self.ok = False
        if os.name != "nt":
            return
        for cand in ("nvml.dll", r"C:\Windows\System32\nvml.dll"):
            try:
                lib = ctypes.WinDLL(cand)
                if lib.nvmlInit_v2() == 0:
                    self.lib = lib
                    self.ok = True
                    break
            except Exception:
                continue

    def read(self):
        if not self.ok or self.lib is None:
            return None
        lib = self.lib
        cnt = ctypes.c_uint(0)
        if lib.nvmlDeviceGetCount_v2(ctypes.byref(cnt)) != 0 or cnt.value == 0:
            return []
        gpus = []
        for idx in range(cnt.value):
            h = ctypes.c_void_p()
            if lib.nvmlDeviceGetHandleByIndex_v2(idx, ctypes.byref(h)) != 0:
                continue
            name_buf = ctypes.create_string_buffer(96)
            name = name_buf.value.decode("utf-8", "ignore") if lib.nvmlDeviceGetName(h, name_buf, 96) == 0 else f"GPU {idx}"

            util = _NvmlUtil()
            util_v = float(util.gpu) if lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(util)) == 0 else None

            temp = ctypes.c_uint(0)
            temp_v = float(temp.value) if lib.nvmlDeviceGetTemperature(h, 0, ctypes.byref(temp)) == 0 else None

            mem = _NvmlMem()
            if lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(mem)) == 0:
                mem_used_mb = round(mem.used / 1048576.0, 1)
                mem_total_mb = round(mem.total / 1048576.0, 1)
            else:
                mem_used_mb = mem_total_mb = None

            pwr = ctypes.c_uint(0)
            pwr_v = round(pwr.value / 1000.0, 2) if lib.nvmlDeviceGetPowerUsage(h, ctypes.byref(pwr)) == 0 else None

            plim = ctypes.c_uint(0)
            plim_v = round(plim.value / 1000.0, 1) if lib.nvmlDeviceGetPowerManagementLimit(h, ctypes.byref(plim)) == 0 else None

            fan = ctypes.c_uint(0)
            fan_v = float(fan.value) if lib.nvmlDeviceGetFanSpeed(h, ctypes.byref(fan)) == 0 else None

            clk = ctypes.c_uint(0)
            clk_v = float(clk.value) if lib.nvmlDeviceGetClockInfo(h, 1, ctypes.byref(clk)) == 0 else None

            gpus.append({
                "index": idx,
                "name": name,
                "util": util_v,
                "temp": temp_v,
                "mem_used_mb": mem_used_mb,
                "mem_total_mb": mem_total_mb,
                "power_w": pwr_v,
                "power_limit_w": plim_v,
                "fan": fan_v,
                "clock_mhz": clk_v,
            })
        return gpus

    def close(self):
        if self.ok and self.lib is not None:
            try:
                self.lib.nvmlShutdown()
            except Exception:
                pass
            self.ok = False


class _GpuEngineUtil:
    """任务管理器口径的 GPU 占用率。

    Windows 任务管理器「性能 → GPU」的利用率来自 PDH 计数器
    \\GPU Engine(*)\\Utilization Percentage：每个 进程×引擎 一条实例，
    先按引擎类型（3D / Copy / VideoDecode ...）跨进程累加，
    再取最忙的那一个引擎，最后 clamp 到 100。

    与 nvmlDeviceGetUtilizationRates 的区别：NVML 只回答「采样区间内
    有没有 CUDA kernel 在跑」，对图形负载明显偏高。两者不可互换。
    """

    PDH_FMT_DOUBLE = 0x00000200
    _RE_ENGINE = re.compile(r"eng_\d+_engtype_([A-Za-z0-9]+?)(?:_\d+)?$")

    def __init__(self):
        self._pdh = None
        self._query = None
        self._counter = None
        self._primed = False
        self._init_pdh()

    def _init_pdh(self):
        if os.name != "nt":
            return
        try:
            pdh = ctypes.WinDLL("pdh.dll")
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
            ]
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            q = ctypes.c_void_p()
            c = ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
                return
            if pdh.PdhAddEnglishCounterW(
                q, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(c)
            ) != 0:
                pdh.PdhCloseQuery(q)
                return
            self._pdh = pdh
            self._query = q
            self._counter = c
            # 速率型计数器首次采集只建立基线，必须丢弃第一个样本
            pdh.PdhCollectQueryData(self._query)
            self._primed = True
        except Exception:
            self._pdh = None
            self._query = None
            self._counter = None

    def _raw_rows(self):
        if not self._pdh or not self._query or not self._counter:
            return None
        try:
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return None
            buf_sz = wintypes.DWORD(0)
            item_cnt = wintypes.DWORD(0)
            self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, self.PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(item_cnt), None
            )
            if buf_sz.value <= 0 or item_cnt.value <= 0:
                return None
            buf = (ctypes.c_byte * buf_sz.value)()
            rc = self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, self.PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(item_cnt), buf
            )
            if rc != 0:
                return None
            items = ctypes.cast(buf, ctypes.POINTER(_PdhCounterItemD))
            return [(items[i].szName or "", float(items[i].dValue)) for i in range(item_cnt.value)]
        except Exception:
            return None

    def read(self):
        """返回 {"util": 最忙引擎占用, "engines": {3D: x, ...}}；不可用时返回 None。"""
        rows = self._raw_rows()
        if rows is None:
            return None
        by_engine = {}
        for name, val in rows:
            m = self._RE_ENGINE.search(name or "")
            if not m:
                continue
            key = m.group(1)
            by_engine[key] = by_engine.get(key, 0.0) + max(0.0, val)
        if not by_engine:
            return None
        engines = {k: round(min(100.0, v), 1) for k, v in by_engine.items()}
        busiest = max(engines.values())
        return {"util": round(min(100.0, busiest), 1), "engines": engines}

    def close(self):
        if self._pdh and self._query:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._query = None
            self._counter = None


class _CpuUtility:
    """任务管理器口径的 CPU 占用率。

    自 Windows 8 起，任务管理器不再用 Processor\\% Processor Time（纯时间占比，
    即 psutil.cpu_percent 的口径），而是用
    Processor Information(*)\\% Processor Utility —— 该计数器按处理器性能状态
    (P-state / 睿频) 加权，反映「实际完成的工作量」而非「忙碌时长」。
    因此同一时刻 Utility 会高于 Processor Time，睿频时甚至可超过 100%。

    参考：Microsoft KB3200459。
    """

    PDH_FMT_DOUBLE = 0x00000200
    _RE_CORE = re.compile(r"^\d+,(\d+)$")
    _RE_INDEX_FLAT = re.compile(r"^\d+$")

    def __init__(self):
        self._pdh = None
        self._query = None
        self._counter = None
        self._init_pdh()

    def _init_pdh(self):
        if os.name != "nt":
            return
        try:
            pdh = ctypes.WinDLL("pdh.dll")
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
            ]
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            q = ctypes.c_void_p()
            c = ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
                return
            if pdh.PdhAddEnglishCounterW(
                q, r"\Processor Information(*)\% Processor Utility", 0, ctypes.byref(c)
            ) != 0:
                pdh.PdhCloseQuery(q)
                return
            self._pdh = pdh
            self._query = q
            self._counter = c
            pdh.PdhCollectQueryData(self._query)  # 速率型计数器首个样本仅作基线
        except Exception:
            self._pdh = None
            self._query = None
            self._counter = None

    def _raw_rows(self):
        if not self._pdh or not self._query or not self._counter:
            return None
        try:
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return None
            buf_sz = wintypes.DWORD(0)
            item_cnt = wintypes.DWORD(0)
            self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, self.PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(item_cnt), None
            )
            if buf_sz.value <= 0 or item_cnt.value <= 0:
                return None
            buf = (ctypes.c_byte * buf_sz.value)()
            rc = self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, self.PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(item_cnt), buf
            )
            if rc != 0:
                return None
            items = ctypes.cast(buf, ctypes.POINTER(_PdhCounterItemD))
            return [(items[i].szName or "", float(items[i].dValue)) for i in range(item_cnt.value)]
        except Exception:
            return None

    def read(self):
        """返回 {"total": 整机占用, "cores": [每逻辑核占用...]}；不可用时返回 None。

        实例名形如 "0,3"（组号,核号）或 "_Total"；单组系统上也可能只给 "3"。
        """
        rows = self._raw_rows()
        if rows is None:
            return None
        total = None
        cores = {}
        flat = {}
        for name, val in rows:
            val = max(0.0, val)
            if not name:
                continue
            if name == "_Total" or name.endswith(",_Total"):
                total = val
                continue
            m = self._RE_CORE.match(name)
            if m:
                cores[int(m.group(1))] = val
                continue
            if self._RE_INDEX_FLAT.match(name):
                flat[int(name)] = val
        if not cores and flat:
            cores = flat
        if not cores:
            return None
        ordered = [round(cores[k], 1) for k in sorted(cores)]
        if total is None:
            total = sum(ordered) / len(ordered)  # 无 _Total 时退回算术平均
        return {"total": round(total, 1), "cores": ordered}

    def close(self):
        if self._pdh and self._query:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._query = None
            self._counter = None


class HardwareCollector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self._stop = threading.Event()
        self.snapshot = {}
        self._snapshot_bytes = b"{}"
        self.version = 0

        self._procs = {}
        self._top_candidates = []    # 进程 Top 轮询候选集（见 _scan_top）
        self._top_refresh_ts = 0.0   # 上次全量刷新的时间戳
        self._last_io = None
        self._last_net = None
        self._last_ts = None
        self._nvml = _NvmlGpu()
        self._gpu_map = {}
        self._gpu = []
        self._gpu_ok = False
        self._gpu_proc = None
        self._sensor_proc = None
        self._sensors = None
        self._sensors_next_probe = 0.0
        self._sensor_wake = threading.Event()
        self._sensor_fast_until = 0.0
        self._swap_cache = None
        self._swap_ts = 0.0
        self._disk_cache = []
        self._disk_ts = 0.0
        self._ncpu = psutil.cpu_count() or 1
        self._top = []
        self._gpu_procs = []
        self._vram_mon = _GpuVramMonitor(self._nvml)
        self._gpu_engine = _GpuEngineUtil()
        self._cpu_utility = _CpuUtility()
        self._last_net_nics = None
        self._nics_cache = None          # (网卡名元组, 计算时间, 结果)，30 秒有效
        self._freq_cache = None          # (时间, freq_dict)，10 秒有效
        self._history = collections.deque(maxlen=120)
        self._boot = psutil.boot_time()
        # 空转降频：任意 HTTP 请求刷新 Handler.last_client_ts，这里按它决定 hw 间隔
        self.idle_state = None           # 由 main() 注入的 IdleState
        self.interval_override = None    # 当前生效的 override，供 SSE 相位对齐

        # 静态主机信息只取一次
        self._sys_static = {
            "host": socket.gethostname(),
            "platform": f"{platform.system()} {platform.release()}",
            "cpu_name": _cpu_name(),
            "boot": self._boot,
        }

        psutil.cpu_percent(percpu=True)
        psutil.cpu_percent()
        if not self._nvml.ok:
            threading.Thread(target=self._gpu_supervisor, daemon=True).start()
        threading.Thread(target=self._proc_loop, daemon=True).start()
        threading.Thread(target=self._sensor_loop, daemon=True).start()
        self.update()

    def close(self):
        self._stop.set()
        self._sensor_wake.set()
        self._vram_mon.close()
        self._gpu_engine.close()
        self._cpu_utility.close()
        self._nvml.close()
        for attr in ("_gpu_proc", "_sensor_proc"):
            proc = getattr(self, attr, None)
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                setattr(self, attr, None)

    # ---------- 显卡：常驻 nvidia-smi + 多卡支持 + 断线自愈 ----------
    def _gpu_supervisor(self):
        while not self._stop.is_set():
            proc = None
            try:
                proc = subprocess.Popen(
                    [
                        "nvidia-smi",
                        "--query-gpu=index,name,utilization.gpu,temperature.gpu,memory.used,"
                        "memory.total,power.draw,power.limit,fan.speed,clocks.sm",
                        "--format=csv,noheader,nounits",
                        "-l", "1",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    creationflags=CREATE_NO_WINDOW,
                )
                self._gpu_proc = proc
            except FileNotFoundError:
                return  # 本机没有 nvidia-smi，不再重试
            except Exception:
                self._stop.wait(10.0)
                continue

            try:
                for line in proc.stdout:
                    if self._stop.is_set():
                        break
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) < 10:
                        continue
                    idx = int(to_float(parts[0], 0) or 0)
                    item = {
                        "index": idx,
                        "name": parts[1],
                        "util": to_float(parts[2]),
                        "temp": to_float(parts[3]),
                        "mem_used_mb": to_float(parts[4]),
                        "mem_total_mb": to_float(parts[5]),
                        "power_w": to_float(parts[6]),
                        "power_limit_w": to_float(parts[7]),
                        "fan": to_float(parts[8]),
                        "clock_mhz": to_float(parts[9]),
                    }
                    with self.lock:
                        self._gpu_map[idx] = item
                        self._gpu = [self._gpu_map[k] for k in sorted(self._gpu_map)]
                        self._gpu_ok = True
            except Exception:
                pass
            finally:
                try:
                    proc.terminate()
                except Exception:
                    pass
                if self._gpu_proc is proc:
                    self._gpu_proc = None

            # 进程意外退出（如驱动重置/休眠唤醒）：清空旧状态并在 5 秒后自愈重启
            with self.lock:
                self._gpu_ok = False
                self._gpu = []
                self._gpu_map.clear()
            self._stop.wait(5.0)

    # ---------- 温度/风扇：支持 LHM WMI / OHM WMI / LHM HTTP (8085) 三重自动探测 ----------
    @staticmethod
    def _probe_lhm_http(url="http://127.0.0.1:8085/data.json"):
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=0.8) as resp:
                tree = json.loads(resp.read().decode("utf-8", "ignore"))
        except Exception:
            return None

        temps, fans, power, clocks = [], [], [], []

        def walk(node, group="", section=""):
            if not isinstance(node, dict):
                return
            text = str(node.get("Text") or "")
            val_str = str(node.get("Value") or "")
            img = str(node.get("ImageURL") or "").lower()
            cur_group = group
            if any(k in img for k in ("cpu", "amd", "intel", "nvidia", "mainboard", "hdd", "ram")):
                cur_group = text or group
            cur_sec = text if text in ("Temperatures", "Fans", "Powers", "Clocks") else section
            if val_str and not node.get("Children"):
                m = re.search(r"(-?\d+(?:\.\d+)?)", val_str.replace(",", "."))
                if m:
                    num = float(m.group(1))
                    item = {"name": text, "value": round(num, 1), "group": cur_group}
                    if cur_sec == "Temperatures" or "°C" in val_str:
                        temps.append(item)
                    elif cur_sec == "Fans" or "RPM" in val_str:
                        fans.append(item)
                    elif cur_sec == "Powers" or val_str.endswith(" W"):
                        power.append(item)
                    elif cur_sec == "Clocks" or "MHz" in val_str:
                        clocks.append(item)
            for ch in node.get("Children") or []:
                walk(ch, cur_group, cur_sec)

        walk(tree)
        if not temps and not fans:
            return None
        return {"source": "LibreHardwareMonitor (HTTP)", "temps": temps, "fans": fans,
                "power": power, "clocks": clocks, "reason": ""}

    @staticmethod
    def _sort_temps(temps):
        def rank(it):
            n = (it.get("name") or "").lower()
            g = (it.get("group") or "").lower()
            if "tctl" in n or "package" in n:
                return (0, n)
            if "core average" in n or "ccds max" in n:
                return (1, n)
            if "tdie" in n or "ccd" in n or "soc" in n or "cpu" in g:
                return (2, n)
            if "vrm" in n or "pch" in n or "superio" in g or "mainboard" in g:
                return (3, n)
            return (4, n)
        cleaned = [
            it for it in (temps or [])
            if "warning temperature" not in (it.get("name") or "").lower()
            and "critical temperature" not in (it.get("name") or "").lower()
        ]
        return sorted(cleaned, key=rank)

    @staticmethod
    def _is_admin():
        if os.name != "nt":
            return False
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    @classmethod
    def _probe_embedded_http(cls, port=8766):
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/sensors.json", timeout=0.6) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            if isinstance(data, dict) and data.get("source") and (data.get("temps") or data.get("fans")):
                data["temps"] = cls._sort_temps(data.get("temps") or [])
                return data
        except Exception:
            pass
        return None

    def _ensure_embedded_probe_if_admin(self):
        if not self._is_admin():
            return
        if self._sensor_proc is not None and self._sensor_proc.poll() is None:
            return
        probe = BASE_DIR / "sensors" / "sensor-probe.exe"
        if not probe.exists():
            return
        try:
            self._sensor_proc = subprocess.Popen(
                [str(probe), "--serve", "8766", "--interval", "2000"],
                cwd=str(probe.parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            time.sleep(0.8)
        except Exception:
            self._sensor_proc = None

    def _probe_sensors(self):
        # 1. 优先读取本程序内置的 sensor-probe 服务（不依赖任何外部监控软件）
        emb = self._probe_embedded_http(8766)
        if emb is not None:
            return emb

        # 若当前 server.py 本身具备管理员权限，自动在后台拉起内置 sensor-probe
        self._ensure_embedded_probe_if_admin()
        emb = self._probe_embedded_http(8766)
        if emb is not None:
            return emb

        running = False
        try:
            running = any(
                (p.info.get("name") or "").lower().startswith(("librehardwaremonitor", "openhardwaremonitor"))
                for p in psutil.process_iter(["name"])
            )
        except Exception:
            pass
        empty = {"source": None, "temps": [], "fans": [], "power": [], "clocks": [], "reason": ""}

        com_inited = False
        pythoncom = None
        try:
            import pythoncom as _pythoncom
            pythoncom = _pythoncom
            pythoncom.CoInitialize()
            com_inited = True
        except Exception:
            pass

        wmi_result = None
        try:
            import win32com.client
            for ns, label in (
                ("winmgmts:root\\LibreHardwareMonitor", "LibreHardwareMonitor"),
                ("winmgmts:root\\OpenHardwareMonitor", "OpenHardwareMonitor"),
            ):
                try:
                    svc = win32com.client.GetObject(ns)
                    rows = svc.ExecQuery("SELECT SensorType, Name, Value, Identifier FROM Sensor")
                    temps, fans, power, clocks = [], [], [], []
                    for r in rows:
                        val = to_float(getattr(r, "Value", None))
                        if val is None:
                            continue
                        ident = str(getattr(r, "Identifier", "") or "")
                        group = ident.strip("/").split("/")[0] if ident else ""
                        item = {"name": str(getattr(r, "Name", "")), "value": round(val, 1), "group": group}
                        stype = str(getattr(r, "SensorType", ""))
                        if stype == "Temperature":
                            temps.append(item)
                        elif stype == "Fan":
                            fans.append(item)
                        elif stype == "Power":
                            power.append(item)
                        elif stype == "Clock":
                            clocks.append(item)
                    if temps or fans:
                        wmi_result = {
                            "source": label,
                            "temps": self._sort_temps(temps),
                            "fans": fans,
                            "power": power,
                            "clocks": clocks,
                            "reason": "",
                        }
                        break
                except Exception:
                    continue
        except ImportError:
            pass
        finally:
            if com_inited and pythoncom is not None:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        if wmi_result is not None:
            return wmi_result

        # 回退尝试 LibreHardwareMonitor 内置 Remote Web Server（端口 8085）
        http_res = self._probe_lhm_http()
        if http_res is not None:
            http_res["temps"] = self._sort_temps(http_res["temps"])
            return http_res

        empty["reason"] = (
            "尚未开启内置传感器服务：点击「开启内置传感器」按钮（或运行 开启内置传感器.bat），即可不依赖外部软件读取 CPU 温度、功耗与主板风扇"
        )
        return empty

    # ---------- 进程 Top ----------
    def _scan_top(self, n):
        """取 CPU 占用最高的 n 个进程。

        性能（实测数据，本机 RTX3090/24 逻辑核/约 346 进程）：
          - process_iter(["pid","name"])      9 ms   ← psutil 唯一走快路径的组合
          - 全量 cpu_percent(None)          811 ms   ← 每进程一次系统调用
          - 全量 memory_info()              975 ms   ← 同样每进程一次系统调用
        一旦在 process_iter 的 attrs 里要 cpu_times/create_time，耗时直接变
        900ms（psutil 会为每个进程打开句柄）。按 proc_interval=5s 计算，
        这段就吃掉 16% 单核，是整条采集链最大的热点（老代码同样如此）。

        因此：
          1. 用 pid/name 快照（9ms）维护存活集合，顺带回收已退出进程；
          2. 「候选集」每 PROC_REFRESH_SEC 秒做一次全量 cpu_percent 刷新，
             两次刷新之间只轮询候选集里的进程（TOP_POLL 个），把 811ms
             摊薄到 ~30s 一次；
          3. memory_info() 只对最终 top n 调用（8 个 ≈ 20ms）。
        代价是「谁进 top」最多晚 30s 才反映，但显示数值仍是 5s 内真值。
        """
        try:
            snapshot = list(psutil.process_iter(["pid", "name"]))
        except Exception:
            return []
        ncpu = self._ncpu or 1
        now = time.time()
        refresh_due = (now - self._top_refresh_ts) >= PROC_REFRESH_SEC or not self._top_candidates

        # 维护 pid -> Process（name 很便宜，直接取）
        alive = set()
        names = {}
        for p in snapshot:
            try:
                pid = p.info["pid"]
                if pid == 0:
                    continue
                alive.add(pid)
                names[pid] = p.info.get("name") or "?"
            except Exception:
                continue
            if pid not in self._procs:
                self._procs[pid] = p
                # 全量刷新那一轮本来就会给所有进程取一次 cpu_percent，
                # 这里再 prime 一次等于白花 800ms，所以只在非刷新轮 prime。
                if not refresh_due:
                    try:
                        p.cpu_percent(None)   # 建立基准样本（新进程这轮会是 0）
                    except Exception:
                        self._procs.pop(pid, None)
        for pid in list(self._procs):
            if pid not in alive:
                self._procs.pop(pid, None)

        # 到点做一次全量刷新，重建候选集；否则只轮询已有候选集
        if refresh_due:
            poll = list(self._procs.keys())
        else:
            poll = [pid for pid in self._top_candidates if pid in self._procs]

        rows = []
        for pid in poll:
            p = self._procs.get(pid)
            if p is None:
                continue
            try:
                cpu = p.cpu_percent(None) / ncpu
            except Exception:
                self._procs.pop(pid, None)
                continue
            rows.append((cpu, pid, names.get(pid) or "?", p))
        rows.sort(key=lambda r: r[0], reverse=True)

        if refresh_due:
            # 全量刷新：把本轮算出的头部 pid 作为下 30 秒的轮询候选集
            self._top_candidates = [pid for _, pid, _, _ in rows[:TOP_POLL]]
            self._top_refresh_ts = now

        out = []
        for cpu, pid, name, p in rows[:n]:
            try:
                mem = p.memory_info().rss
            except Exception:
                mem = 0
            out.append({
                "pid": pid,
                "name": name or "?",
                "cpu": round(cpu, 1),
                "mem_mb": round(mem / 1048576, 1),
            })
        return out

    def _proc_loop(self):
        # 每轮重读 interval / top_processes：设置中心改完立刻热生效，无需重启
        first = True
        while not self._stop.is_set():
            try:
                top = self._scan_top(int(self.cfg.get("top_processes", 8) or 8))
                gprocs = self._vram_mon.scan(limit=8)
                with self.lock:
                    self._top = top
                    self._gpu_procs = gprocs
            except Exception:
                pass
            interval = float(self.cfg.get("proc_interval", 5.0) or 5.0)
            if self.idle_state is not None and self.idle_state.idle():
                interval = max(interval, IDLE_INTERVALS["proc"])
            self._stop.wait(1.0 if first else interval)
            first = False

    # ---------- 网卡过滤：只保留真实物理网卡 ----------
    _VIRT_NIC_HINTS = (
        "loopback", "npcap", "vethernet", "hyper-v", "wintun",
        "tailscale", "wireguard", "openvpn", "zerotier", "vmware",
        "virtualbox", "tap-", "tun", "vpn", "clash", "tunnel", "docker",
    )
    _VIRT_NIC_EXACT = ("本地连接", "以太网 2", "以太网 3")

    def _physical_nics(self, per_nic):
        """挑出物理网卡名。识别不了时返回空列表，由调用方回退到 psutil 合计。

        结果按「网卡名集合」做 30 秒缓存：net_if_stats() 在 Windows 上要枚举
        全部适配器，每秒调一次纯属浪费，而网卡拓扑几乎不会变。
        """
        key = tuple(sorted(per_nic))
        now = time.time()
        cached = self._nics_cache
        if cached and cached[0] == key and (now - cached[1]) < 30.0:
            return cached[2]
        names = []
        try:
            stats = psutil.net_if_stats()
        except Exception:
            stats = {}
        for name in per_nic:
            low = (name or "").lower()
            if any(h in low for h in self._VIRT_NIC_HINTS):
                continue
            if not low:
                continue
            st = stats.get(name)
            if st is not None and not st.isup:
                continue
            # 虚拟网卡常报告 4294.967 Mbps 这类伪造速率且 MTU 异常，作为补充判据
            if st is not None and getattr(st, "mtu", 0) > 4000:
                continue
            names.append(name)
        self._nics_cache = (key, now, names)
        return names

    # ---------- 交换区：30 秒缓存 ----------
    def _swap(self, now):
        if self._swap_cache is None or now - self._swap_ts > 30:
            try:
                sw = psutil.swap_memory()
                self._swap_cache = {"total": sw.total, "used": sw.used, "percent": round(sw.percent, 1)}
            except Exception:
                self._swap_cache = {"total": 0, "used": 0, "percent": 0.0}
            self._swap_ts = now
        return self._swap_cache

    # ---------- 磁盘分区容量：15 秒缓存（避免每秒唤醒机械盘） ----------
    def _disks(self, now):
        ttl = float(self.cfg.get("disk_interval", 15.0) or 15.0)
        if not self._disk_cache or now - self._disk_ts > ttl:
            parts = []
            try:
                for p in psutil.disk_partitions(all=False):
                    if "cdrom" in p.opts.lower() or not p.mountpoint:
                        continue
                    try:
                        u = psutil.disk_usage(p.mountpoint)
                    except Exception:
                        continue
                    if u.total < 1024 ** 3:
                        continue
                    parts.append({
                        "mount": p.mountpoint.rstrip("\\"),
                        "total": u.total,
                        "used": u.used,
                        "free": u.free,
                        "percent": round(u.percent, 1),
                    })
                parts.sort(key=lambda x: x["mount"])
            except Exception:
                pass
            self._disk_cache = parts
            self._disk_ts = now
        return self._disk_cache

    def wake_sensors(self, fast_sec=25.0):
        self._sensor_fast_until = max(self._sensor_fast_until, time.time() + float(fast_sec))
        self._sensor_wake.set()

    def _sensor_loop(self):
        while not self._stop.is_set():
            self._sensor_wake.clear()
            try:
                res = self._probe_sensors()
                with self.lock:
                    self._sensors = res
                if res and res.get("source"):
                    wait = float(self.cfg.get("sensor_interval", 3.0) or 3.0)
                elif time.time() < self._sensor_fast_until:
                    wait = 1.2
                else:
                    wait = 20.0
            except Exception:
                wait = 1.5 if time.time() < self._sensor_fast_until else 20.0
            self._sensor_wake.wait(wait)

    # ---------- 汇总 ----------
    def update(self):
        now = time.time()
        dt = (now - self._last_ts) if self._last_ts else 0.0
        self._last_ts = now

        # psutil 口径 = Processor\% Processor Time（纯时间占比）
        cpu_cores_time = psutil.cpu_percent(percpu=True)
        cpu_total_time = psutil.cpu_percent()
        # 任务管理器口径 = Processor Information\% Processor Utility（睿频加权）
        cpu_util = self._cpu_utility.read()
        if cpu_util:
            cpu_total = cpu_util["total"]
            cpu_cores = cpu_util["cores"] or cpu_cores_time
            cpu_util_src = "taskmanager"
        else:
            cpu_total = cpu_total_time
            cpu_cores = cpu_cores_time
            cpu_util_src = "psutil"
        freq = None
        try:
            # cpu_freq() 要读内核计数器，开销远大于其它项，而频率变化很慢：
            # 10 秒缓存足够，且不影响「睿频」显示观感。
            fc = self._freq_cache
            if fc is None or (now - fc[0]) > 10.0:
                f = psutil.cpu_freq()
                fc = (now, ({"current": round(f.current, 0), "max": round(f.max, 0)} if f else None))
                self._freq_cache = fc
            freq = fc[1]
        except Exception:
            freq = None

        vm = psutil.virtual_memory()
        sw = self._swap(now)
        parts = self._disks(now)

        read_bps = write_bps = None
        try:
            io_c = psutil.disk_io_counters()
            if io_c and self._last_io and dt > 0:
                read_bps = max(0, int((io_c.read_bytes - self._last_io.read_bytes) / dt))
                write_bps = max(0, int((io_c.write_bytes - self._last_io.write_bytes) / dt))
            self._last_io = io_c
        except Exception:
            pass

        up_bps = down_bps = None
        try:
            # 只统计物理网卡，排除回环 / 隧道 / 虚拟交换机，
            # 否则同一份流量会在「物理网卡」和「代理隧道」上各算一次。
            # 只调一次 pernic=True：原来的 net_io_counters() 在 Windows 上同样要
            # 枚举全部适配器，与 pernic 版本重复，合计值自己 sum 即可。
            per_nic = psutil.net_io_counters(pernic=True)
            real_nic = self._physical_nics(per_nic)
            if real_nic:
                sent = sum(per_nic[k].bytes_sent for k in real_nic)
                recv = sum(per_nic[k].bytes_recv for k in real_nic)
            else:
                sent = sum(v.bytes_sent for v in per_nic.values())
                recv = sum(v.bytes_recv for v in per_nic.values())
            if self._last_net_nics and dt > 0:
                prev = self._last_net_nics
                # 网卡上下线时用 max(0, ...) 防负数尖峰
                up_bps = max(0, int((sent - prev[0]) / dt))
                down_bps = max(0, int((recv - prev[1]) / dt))
            self._last_net_nics = (sent, recv)
            net_sent_total, net_recv_total = sent, recv
        except Exception:
            net_sent_total = net_recv_total = 0

        if self._nvml.ok:
            nv_gpus = self._nvml.read()
            if nv_gpus is not None:
                with self.lock:
                    self._gpu = nv_gpus
                    self._gpu_ok = bool(nv_gpus)

        # 用任务管理器口径覆盖 util，NVML 原值保留为 util_nvml 供对照
        engines = None
        eng = self._gpu_engine.read()
        util_tm = eng.get("util") if eng else None
        if eng:
            engines = eng.get("engines")
        with self.lock:
            if self._gpu:
                fixed = []
                for i, item in enumerate(self._gpu):
                    item = dict(item)
                    item["util_nvml"] = item.get("util")
                    if i == 0 and util_tm is not None:
                        item["util"] = util_tm
                    fixed.append(item)
                self._gpu = fixed
                gpu_util_src = "taskmanager" if util_tm is not None else "nvml"
            else:
                gpu_util_src = "none"

        with self.lock:
            gpus = list(self._gpu)
            gpu_ok = self._gpu_ok
            sensors = self._sensors
            top = list(self._top)
            gpu_procs = list(self._gpu_procs)

        sys_info = dict(self._sys_static)
        sys_info["uptime"] = int(now - self._boot)

        g0 = gpus[0] if gpus else None
        g0_util = float(g0.get("util") or 0.0) if g0 else 0.0
        g0_vram_pct = 0.0
        if g0 and g0.get("mem_total_mb"):
            g0_vram_pct = round(100.0 * float(g0.get("mem_used_mb") or 0.0) / float(g0["mem_total_mb"]), 1)

        snap = {
            "ts": round(now, 3),
            "system": sys_info,
            "cpu": {
                # percent = 任务管理器口径（% Processor Utility），前端直接显示这个
                "percent": round(cpu_total, 1),
                # percent_time = psutil 口径（% Processor Time），仅作对照
                "percent_time": round(cpu_total_time, 1),
                "source": cpu_util_src,
                "cores": [round(c, 1) for c in cpu_cores],
                "cores_time": [round(c, 1) for c in cpu_cores_time],
                "freq": freq,
                "top": top,
            },
            "mem": {
                "total": vm.total,
                "used": vm.used,
                "available": vm.available,
                "percent": round(vm.percent, 1),
                "swap_total": sw["total"],
                "swap_used": sw["used"],
                "swap_percent": sw["percent"],
            },
            "disk": {"partitions": parts, "read_bps": read_bps, "write_bps": write_bps},
            "net": {
                "up_bps": up_bps,
                "down_bps": down_bps,
                "sent_total": net_sent_total,
                "recv_total": net_recv_total,
            },
            "gpu": {
                "available": gpu_ok and bool(gpus),
                "gpus": gpus,
                "processes": gpu_procs,
                "util_source": gpu_util_src,
                "engines": engines,
            },
            "sensors": sensors or {"source": None, "temps": [], "fans": [], "reason": ""},
        }
        hist_pt = {
            "t": round(now, 1),
            "cpu": round(cpu_total, 1),
            "mem": round(vm.percent, 1),
            "gpu": round(g0_util, 1),
            "vram": g0_vram_pct,
            "up": up_bps or 0,
            "down": down_bps or 0,
        }
        encoded = json.dumps(snap, ensure_ascii=False).encode("utf-8")
        with self.lock:
            self._history.append(hist_pt)
            self.snapshot = snap
            self._snapshot_bytes = encoded
            self.version += 1
            self.cond.notify_all()
        return snap

    def get(self):
        with self.lock:
            return self.snapshot

    def get_history(self):
        with self.lock:
            return list(self._history)

    def get_bytes(self):
        with self.lock:
            return self.version, self._snapshot_bytes

    # ---------- 空转降频：每轮重读 interval，SSE 相位与采集节奏保持一致 ----------
    def current_interval(self):
        """当前生效的 hw 间隔（设置项 + 空闲降频叠加）。"""
        try:
            base = max(0.3, float(self.cfg.get("hw_interval", 1.0) or 1.0))
        except (TypeError, ValueError):
            base = 1.0
        if self.idle_state is not None and self.idle_state.idle():
            base = max(base, IDLE_INTERVALS["hw"])
        return base

    def sse_wait(self):
        """SSE 等待时长：不短于 0.3s，空闲时放宽到 3s，避免 300ms 级空转。"""
        return max(0.3, min(self.current_interval(), 3.0))


# ============================================================
# 空转降频（契约 §9）
# ============================================================

class IdleState:
    """全局「最近一次客户端请求」时间戳，驱动空转降频与 runtime.idle_* 上报。

    只有「页面/SSE 请求」算作活跃：像本服务自己的健康检查、托盘轮询一旦也算，
    降频就永远不会触发。调用方通过 touch() 显式登记。
    """

    def __init__(self, enabled=True):
        self.ts = time.time()
        self._enabled = enabled
        self._force = False   # 从空闲切回活跃的那一轮，强制立刻刷一帧
        self._lock = threading.Lock()

    def touch(self, activity=True):
        """记录一次请求时间。activity=False 时不推进时间（仅用于强制刷新标记）。"""
        with self._lock:
            if activity:
                was_idle = self.idle()
                self.ts = time.time()
                if was_idle:
                    self._force = True
            else:
                self._force = True
        # 立刻唤醒等待中的采集/推送线程，避免最长等满旧间隔。
        # 这里只 notify，不抢锁执行采集，避免 HTTP 线程被采集拖慢。
        try:
            hw = Handler.hw
            if hw is not None:
                with hw.lock:
                    hw.cond.notify_all()
        except Exception:
            pass

    def idle_seconds(self):
        return max(0.0, time.time() - self.ts)

    def enabled(self):
        return bool(self._enabled)

    def set_enabled(self, flag):
        self._enabled = bool(flag)
        if not self._enabled:
            self.touch(activity=False)

    def idle(self):
        """当前是否处于降频档（调用方仍可用 perf.idle_throttle 关掉该行为）。"""
        if not self._enabled:
            return False
        return self.idle_seconds() > IDLE_AFTER_SEC

    def take_force(self):
        with self._lock:
            f = self._force
            self._force = False
            return f


# AgentBus 的消息快照编码缓存：SSE 每个连接每次 version 变化都要 dumps 一次
# 56749B 的 messages，多页面同时打开时是纯重复劳动。这里按 version 缓存编码结果，
# 接口保持兼容（snapshot() 行为不变，只是新增 get_bytes() 快路径）。
_BUS_BYTES_CACHE = {"ver": -1, "limit": -1, "raw": b"{}"}
_BUS_BYTES_LOCK = threading.Lock()


def bus_bytes(bus, limit=MSG_SNAPSHOT_LIMIT):
    """返回 (version, 已编码的 messages 快照字节)。version 未变则命中缓存。"""
    ver = bus.version
    with _BUS_BYTES_LOCK:
        if _BUS_BYTES_CACHE["ver"] == ver and _BUS_BYTES_CACHE["limit"] == limit:
            return ver, _BUS_BYTES_CACHE["raw"]
    raw = json.dumps(bus.snapshot(limit=limit), ensure_ascii=False).encode("utf-8")
    with _BUS_BYTES_LOCK:
        _BUS_BYTES_CACHE["ver"] = bus.version
        _BUS_BYTES_CACHE["limit"] = limit
        _BUS_BYTES_CACHE["raw"] = raw
    return ver, raw


# ============================================================
# Agent 采集（支持多客户端 + 全量解析缓存）
# ============================================================

STATUS_ORDER = ["working", "thinking", "waiting", "stuck", "error", "lost", "idle", "ended"]

# _jsonl_stats() 单次扫描的字节上限（约 8 MB）。超过只扫尾部。
JSONL_SCAN_MAX_BYTES = 8 * 1024 * 1024

# 自定义 Agent 扫描：每个定义最多取多少个文件、只读尾部多少字节
GENERIC_MAX_FILES = 20
GENERIC_TAIL_BYTES = 65536

# 进程 Top：候选池大小与全量刷新周期。
# psutil 的 cpu_percent/memory_info 是「每进程一次系统调用」的昂贵操作（实测
# 全量分别 811ms / 975ms），所以把全量刷新间隔拉长到 60s，中途只轮询候选池。
# 摊薄后约 811ms/60s ≈ 1.4% 单核，相比原先每 5s 全量（约 16%）下降一个数量级。
TOP_POLL = 24
PROC_REFRESH_SEC = 60.0

# 天气刷新基础间隔与退避封顶（公网 API 长期超时时避免刷屏重试）
WEATHER_BASE_SEC = 180.0
WEATHER_MAX_SEC = 1800.0


class AgentCollector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.th = cfg["thresholds"]
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.snapshot = {"generated": 0, "counts": {}, "total": 0, "agents": [], "events": []}
        self._snapshot_bytes = b"{}"
        self.version = 0
        self._last_sig = None
        self._last_push_ts = 0.0

        self._file_cache = {}       # path -> (size, mtime, stats)
        self._parsed_cache = {}     # key  -> (sig, parsed_dict)
        self._seen_cache_keys = set()
        self._prev_status = {}
        self._review_at = {}       # agent_id -> completed timestamp (待验收提醒)
        self._events = []
        self._reports = {}
        self._generic_warned = set()   # 已记录过 WARN 的自定义 Agent id，避免刷屏
        self._dsh_cache = None         # dsh 会话候选目录缓存（见 _dsh_candidates）
        self._ag_dir_cache = None      # Antigravity 多根会话目录列表缓存

    # ---------- 通用文件读工具 ----------
    @staticmethod
    def _tail_lines(path, nbytes=131072):
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - nbytes))
                data = f.read()
        except Exception:
            return []
        lines = data.split(b"\n")
        if size > nbytes and lines:
            lines = lines[1:]
        return [ln for ln in lines if ln.strip()]

    @staticmethod
    def _head_lines(path, n=60):
        out = []
        try:
            with open(path, "rb") as f:
                for _ in range(n):
                    ln = f.readline()
                    if not ln:
                        break
                    if ln.strip():
                        out.append(ln)
        except Exception:
            pass
        return out

    def _jsonl_stats(self, path, marker=b'"tool_calls"'):
        try:
            st = os.stat(path)
        except Exception:
            return None
        key = str(path)
        cached = self._file_cache.get(key)
        if cached and cached[0] == st.st_size and cached[1] == st.st_mtime:
            return cached[2]
        # 单次扫描的字节上限：超大 trajectory 全量读完会拖慢整轮扫描（几 MB 起跳）。
        # 超限时只统计尾部——行数/工具数会略偏小，但状态判定依赖的是"最后一条"，
        # 而最后一条本来就从尾部取，实际观感不受影响。
        scan_bytes = JSONL_SCAN_MAX_BYTES
        truncated = st.st_size > scan_bytes
        lines = 0
        tool_calls = 0
        try:
            with open(path, "rb") as f:
                if truncated:
                    f.seek(st.st_size - scan_bytes)
                for chunk in iter(lambda: f.read(1048576), b""):
                    lines += chunk.count(b"\n")
                    tool_calls += chunk.count(marker)
        except Exception:
            return None
        if truncated:
            lines += 1          # 被切掉的开头那一行的换行不计入，补 1 让计数更接近真实
        last = None
        tail = self._tail_lines(path, 65536)
        if tail:
            try:
                last = json.loads(tail[-1].decode("utf-8", "ignore"))
            except Exception:
                last = None
        stats = {
            "lines": lines,
            "tool_calls": tool_calls,
            "last": last,
            "mtime": st.st_mtime,
            "size": st.st_size,
            "truncated": truncated,
        }
        self._file_cache[key] = (st.st_size, st.st_mtime, stats)
        return stats

    def _cached_parse(self, cache_key, sig, builder):
        self._seen_cache_keys.add(cache_key)
        hit = self._parsed_cache.get(cache_key)
        if hit and hit[0] == sig:
            return dict(hit[1]) if hit[1] is not None else None
        val = builder()
        self._parsed_cache[cache_key] = (sig, dict(val) if val is not None else None)
        return val

    # ---------- 1. 豆包 agent ----------
    def _doubao_agent(self, session_id, agent_dir):
        sysdir = agent_dir / "system"
        traj = sysdir / "trajectory.jsonl"
        assign = sysdir / "assignment.md"
        brief = agent_dir / "socket" / "briefing.md"
        findings = agent_dir / "socket" / "findings.jsonl"

        sig_parts = []
        mtimes = []
        for p in (traj, assign, brief, findings):
            try:
                st = p.stat()
                sig_parts.append((st.st_size, st.st_mtime))
                mtimes.append(st.st_mtime)
            except Exception:
                sig_parts.append(None)

        if sig_parts[0] is None and sig_parts[1] is None:
            return None

        cache_key = f"doubao:{agent_dir}"
        sig = tuple(sig_parts)

        def build():
            title, latest, last_assign_ts = "", "", None
            if assign.exists():
                try:
                    text = assign.read_text(encoding="utf-8", errors="ignore")
                    entries = re.findall(r"## \[([^\]]+)\]\s*需求\s*\n(.+?)(?=\n## |\Z)", text, re.S)
                    if entries:
                        title = clean_text(entries[0][1])
                        latest = clean_text(entries[-1][1])
                        last_assign_ts = parse_ts(entries[-1][0])
                except Exception:
                    pass

            stats = self._jsonl_stats(traj) if traj.exists() else None
            last_active = max(mtimes + ([last_assign_ts] if last_assign_ts else []) or [0])
            if last_active <= 0:
                return None

            last = (stats or {}).get("last") or {}
            role = last.get("role")
            last_action = ""
            waiting = False
            error = False
            in_progress = False
            if role == "assistant":
                calls = last.get("tool_calls") or []
                if calls:
                    names = [c.get("function", {}).get("name", "") for c in calls]
                    last_action = _friendly_tools(names) or ("调用 " + "、".join(n for n in names if n)[:40])
                    in_progress = True
                    if any(n.startswith("interaction") for n in names):
                        waiting = True
                        in_progress = False
                else:
                    last_action = clean_text(last.get("content"), 44)
                    if last_action.endswith(("？", "?")):
                        waiting = True
            elif role == "tool":
                content = str(last.get("content") or "")
                last_action = clean_text(content, 44)
                in_progress = True
                if re.search(r"exited with code [1-9]", content) or "Traceback" in content:
                    error = True
            elif role == "user":
                last_action = "用户：" + clean_text(last.get("content"), 36)
                in_progress = True

            return {
                "id": f"doubao:{session_id}:{agent_dir.name}",
                "source": "doubao",
                "session": session_id,
                "name": agent_dir.name,
                "title": title or latest or "（无标题）",
                "latest": latest,
                "project_path": "",
                "last_active": last_active,
                "messages": (stats or {}).get("lines", 0),
                "tool_calls": (stats or {}).get("tool_calls", 0),
                "has_subagent": (agent_dir / "socket").is_dir(),
                "last_action": last_action,
                "_waiting": waiting,
                "_error": error,
                "_in_progress": in_progress,
                "_had_tool": bool((stats or {}).get("tool_calls")),
            }

        return self._cached_parse(cache_key, sig, build)

    def _scan_doubao_chat_ldb(self):
        """只读解析豆包桌面端普通对话 IndexedDB WAL (.log)，捕获实时发消息与回复。"""
        local = os.environ.get("LOCALAPPDATA", "")
        if not local:
            return []
        ldb_dir = (
            Path(local) / "Doubao" / "User Data" / "Default"
            / "IndexedDB" / "chrome_doubao-chat_0.indexeddb.leveldb"
        )
        if not ldb_dir.is_dir():
            return []
        try:
            logs = sorted(ldb_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        except Exception:
            return []
        if not logs:
            return []
        log_file = logs[0]
        try:
            st = log_file.stat()
        except Exception:
            return []

        cache_key = f"doubao-chat:{log_file}"
        sig = (st.st_size, st.st_mtime)

        def read_v8_str(buf, pos):
            if pos < len(buf) and buf[pos] == 0x00:
                pos += 1
            if pos >= len(buf):
                return None, pos
            tag = buf[pos]
            if tag not in (0x22, 0x63):
                return None, pos
            j = pos + 1
            val = 0
            shift = 0
            while j < len(buf) and shift < 28:
                b = buf[j]
                j += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            if val <= 0 or val > 65536 or j + val > len(buf):
                return None, pos
            if tag == 0x22:
                return buf[j:j + val].decode("latin1", "ignore"), j + val
            return buf[j:j + val].decode("utf-16-le", "ignore"), j + val

        def build():
            try:
                with open(log_file, "rb") as f:
                    f.seek(max(0, st.st_size - 262144))
                    data = f.read()
            except Exception:
                return None

            cids = re.findall(rb'conversation_id"[\x00-\x20]([0-9]{10,25})', data)
            cid = cids[-1].decode("ascii", "ignore") if cids else "desktop"

            blocks = []
            for m in re.finditer(rb'text_blocko"\x04text', data):
                s, end_pos = read_v8_str(data, m.end())
                txt = clean_text(s, 60) if s else ""
                if not txt:
                    continue
                tail_ctx = data[end_pos:end_pos + 360]
                fin_m = re.search(rb'is_finish([TF])', tail_ctx)
                is_fin = (fin_m.group(1) == b"T") if fin_m else None
                blocks.append((txt, is_fin))

            # 同步抓取 tts_content 作为回复文本兜底
            tts_texts = []
            for m in re.finditer(rb'tts_content', data):
                s, _ = read_v8_str(data, m.end())
                txt = clean_text(s, 60) if s else ""
                if txt:
                    tts_texts.append(txt)

            briefs = []
            for m in re.finditer(rb'brief', data):
                s, _ = read_v8_str(data, m.end())
                txt = clean_text(s, 44) if s else ""
                if txt and not txt.startswith(("client_", "review_", "ext")):
                    briefs.append(txt)

            if not blocks and not tts_texts:
                return None

            # 最后一个文本块通常是最新回复或最新消息；前一个不同文本往往是用户提问
            latest_txt, latest_fin = blocks[-1] if blocks else (tts_texts[-1], True)
            title = ""
            if briefs:
                title = briefs[-1]
            else:
                for txt, _ in reversed(blocks[:-1]):
                    if txt != latest_txt and len(txt) >= 2:
                        title = txt
                        break
            if not title:
                title = latest_txt
            last_action = tts_texts[-1] if (tts_texts and len(tts_texts[-1]) >= len(latest_txt)) else latest_txt

            # 豆包普通对话在流式输出期间持续刷新 .log mtime（age<15s 即判为 working），
            # 输出停止后平滑转入 idle 并触发「待验收」，避免因内部 sub-block is_finish=F 误报卡住
            in_progress = False
            return {
                "id": f"doubao:chat:{cid}",
                "source": "doubao",
                "session": cid,
                "name": "豆包对话",
                "title": clean_text(title, 48) or "豆包桌面对话",
                "latest": last_action,
                "project_path": "",
                "last_active": st.st_mtime,
                "messages": len(blocks),
                "tool_calls": 0,
                "has_subagent": False,
                "last_action": clean_text(last_action, 50),
                "_waiting": False,
                "_error": False,
                "_in_progress": in_progress,
                "_had_tool": False,
            }

        item = self._cached_parse(cache_key, sig, build)
        return [item] if item else []

    def _doubao_roots(self):
        """本次扫描要覆盖的所有豆包会话根目录。

        load_config 会自动把首个候选根填进 doubao_sessions（供设置中心显示），
        因此不能「配置非空就只认它」——那样 CLI 根永远进不来。
        判定规则：配置值落在自动发现集合内 = 自动填充，此时扫描全部自动根；
        配置值不在集合内 = 用户手工指定，只认它。
        """
        auto = doubao_session_roots()
        configured = str(self.cfg["paths"].get("doubao_sessions") or "").strip()
        if configured:
            try:
                configured_key = str(Path(configured).resolve()).lower()
            except Exception:
                configured_key = configured.lower()
            auto_keys = set()
            for p in auto:
                try:
                    auto_keys.add(str(p.resolve()).lower())
                except Exception:
                    auto_keys.add(str(p).lower())
            if configured_key not in auto_keys:
                # 用户手工覆盖：只扫这一个
                p = Path(configured)
                if p.is_dir():
                    return [p]
        if auto:
            return auto
        p = Path(configured)
        return [p] if str(p) and p.is_dir() else []

    def _scan_doubao(self):
        out = self._scan_doubao_chat_ldb()
        seen_ids = set()
        for root in self._doubao_roots():
            try:
                sessions = sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
            except Exception:
                continue
            for sess in sessions[:40]:
                adir = sess / "agents"
                if not adir.is_dir():
                    continue
                try:
                    agents = list(adir.iterdir())
                except Exception:
                    continue
                for ag in agents:
                    if not ag.is_dir():
                        continue
                    try:
                        info = self._doubao_agent(sess.name, ag)
                    except Exception:
                        info = None
                    if not info:
                        continue
                    # 桌面版与 CLI 可能撞同名 session/agent，去重保留先到的一条
                    key = (info.get("id"), str(ag).lower())
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)
                    out.append(info)
        return out

    # ---------- 2. Claude Code 会话（带全量解析缓存） ----------
    @staticmethod
    def _msg_text(content):
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = ""
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text = part.get("text") or ""
                    break
        else:
            return ""
        text = text.strip()
        if text.startswith("<") or "system-reminder" in text[:200]:
            return ""
        return text

    @staticmethod
    def _msg_tool(content):
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    return str(part.get("name") or "tool")
        return ""

    def _claude_session(self, proj_dir, path, source="claude"):
        try:
            st = path.stat()
        except Exception:
            return None
        cache_key = f"{source}:{path}"
        sig = (st.st_size, st.st_mtime)

        def build():
            stats = self._jsonl_stats(path, marker=b'"tool_use"')
            if not stats:
                return None

            entries = []
            for raw in self._tail_lines(path, 131072)[-60:]:
                try:
                    entries.append(json.loads(raw.decode("utf-8", "ignore")))
                except Exception:
                    continue
            last = entries[-1] if entries else {}
            ts = parse_ts(last.get("timestamp"))
            last_active = max([t for t in (ts, st.st_mtime) if t] or [0])
            if not last_active:
                return None

            title, cwd = "", ""
            for raw in self._head_lines(path, 80):
                try:
                    obj = json.loads(raw.decode("utf-8", "ignore"))
                except Exception:
                    continue
                cwd = cwd or str(obj.get("cwd") or "")
                if not title and obj.get("type") == "user":
                    cand = clean_text(self._msg_text((obj.get("message") or {}).get("content")))
                    if cand and not cand.startswith(("Base directory for this skill", "Caveat:", "API Error")):
                        title = cand
                if title and cwd:
                    break

            last_msg = None
            for obj in reversed(entries):
                if obj.get("type") in ("user", "assistant"):
                    last_msg = obj
                    break

            waiting = False
            in_progress = False
            last_action = ""
            if last_msg:
                mtype = last_msg.get("type")
                content = (last_msg.get("message") or {}).get("content")
                tool = self._msg_tool(content)
                text = clean_text(self._msg_text(content), 44)
                if tool:
                    last_action = _friendly_tools([tool]) or ("调用 " + tool)
                    in_progress = True
                elif mtype == "user":
                    last_action = ("用户：" + text) if text else "工具返回，等待响应…"
                    in_progress = True
                elif text:
                    last_action = text
                    if text.endswith(("？", "?")):
                        waiting = True
                else:
                    last_action = "已完成回复"
            else:
                last_action = str(last.get("type") or "")

            session_id = str(last.get("sessionId") or path.stem)
            name = Path(cwd).name if cwd else proj_dir.name
            return {
                "id": f"{source}:{session_id}",
                "source": source,
                "session": session_id,
                "name": name or proj_dir.name,
                "title": title or name or proj_dir.name,
                "latest": "",
                "project_path": cwd,
                "last_active": last_active,
                "messages": stats.get("lines", 0),
                "tool_calls": stats.get("tool_calls", 0),
                "has_subagent": False,
                "last_action": last_action,
                "_waiting": waiting,
                "_error": False,
                "_in_progress": in_progress,
                "_had_tool": bool(stats.get("tool_calls")),
            }

        return self._cached_parse(cache_key, sig, build)

    def _scan_claude(self):
        return self._scan_claude_like(self.cfg["paths"].get("claude_projects"), source="claude")

    def _scan_codebuddy(self):
        return self._scan_claude_like(self.cfg["paths"].get("codebuddy_projects"), source="codebuddy")

    def _scan_claude_like(self, root_str, source="claude"):
        root = Path(root_str or "")
        out = []
        if not root.is_dir():
            return out
        candidates = []
        try:
            with os.scandir(root) as proj_it:
                for proj in proj_it:
                    if not proj.is_dir():
                        continue
                    try:
                        with os.scandir(proj.path) as f_it:
                            for f in f_it:
                                if f.is_file() and f.name.endswith(".jsonl"):
                                    try:
                                        candidates.append((f.stat().st_mtime, Path(proj.path), Path(f.path)))
                                    except OSError:
                                        continue
                    except OSError:
                        continue
        except Exception:
            return out
        candidates.sort(key=lambda x: x[0], reverse=True)
        for _, proj, f in candidates[:30]:
            try:
                info = self._claude_session(proj, f, source=source)
            except Exception:
                info = None
            if info:
                out.append(info)
        return out

    # ---------- 3. Codex 会话（~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl） ----------
    def _codex_session(self, path):
        try:
            st = path.stat()
        except Exception:
            return None
        cache_key = f"codex:{path}"
        sig = (st.st_size, st.st_mtime)

        def build():
            stats = self._jsonl_stats(path, marker=b'"function_call"')
            if not stats:
                return None

            session_id, cwd, title = "", "", ""
            for raw in self._head_lines(path, 50):
                try:
                    obj = json.loads(raw.decode("utf-8", "ignore"))
                except Exception:
                    continue
                otype = obj.get("type")
                payload = obj.get("payload") or {}
                if otype == "session_meta" and isinstance(payload, dict):
                    session_id = session_id or str(payload.get("id") or "")
                    cwd = cwd or str(payload.get("cwd") or "")
                elif otype == "response_item" and isinstance(payload, dict) and payload.get("type") == "message":
                    if payload.get("role") == "user" and not title:
                        parts = payload.get("content") or []
                        txt = ""
                        if isinstance(parts, list):
                            for pt in parts:
                                if isinstance(pt, dict) and pt.get("type") == "input_text":
                                    t = str(pt.get("text") or "").strip()
                                    if t and not t.startswith((
                                        "<environment_context>", "# AGENTS.md", "<user_instructions>",
                                        "<turn_aborted>", "<skill>", "<recommended_plugins>",
                                    )):
                                        txt = t
                                        break
                        if txt:
                            title = clean_text(txt)
                if session_id and cwd and title:
                    break

            tail_objs = []
            for raw in self._tail_lines(path, 98304)[-40:]:
                try:
                    tail_objs.append(json.loads(raw.decode("utf-8", "ignore")))
                except Exception:
                    continue

            last_ts = st.st_mtime
            last_action = ""
            waiting = False
            in_progress = False
            first_seen = False
            for obj in reversed(tail_objs):
                ts = parse_ts(obj.get("timestamp"))
                if ts and ts > last_ts:
                    last_ts = ts
                otype = obj.get("type")
                payload = obj.get("payload") or {}
                if otype == "response_item" and isinstance(payload, dict):
                    ptype = payload.get("type")
                    if ptype in ("function_call", "custom_tool_call"):
                        tname = str(payload.get("name") or "tool")
                        last_action = _friendly_tools([tname]) or ("调用 " + tname)
                        if not first_seen:
                            in_progress = True
                            first_seen = True
                        break
                    if ptype in ("function_call_output", "custom_tool_call_output"):
                        if not first_seen:
                            in_progress = True
                            first_seen = True
                        continue
                    if ptype == "message":
                        role = payload.get("role")
                        parts = payload.get("content") or []
                        txt = ""
                        if isinstance(parts, list):
                            for pt in parts:
                                if isinstance(pt, dict) and pt.get("type") in ("output_text", "input_text"):
                                    txt = clean_text(pt.get("text"), 44)
                                    if txt:
                                        break
                        if txt:
                            last_action = ("用户：" + txt) if role == "user" else txt
                            if not first_seen:
                                in_progress = (role == "user")
                                first_seen = True
                            if role == "assistant" and txt.endswith(("？", "?")):
                                waiting = True
                            break

            if not session_id:
                m = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27,})", path.stem)
                session_id = m.group(1) if m else path.stem
            name = Path(cwd).name if cwd else "Codex"
            return {
                "id": f"codex:{session_id}",
                "source": "codex",
                "session": session_id,
                "name": name,
                "title": title or name,
                "latest": "",
                "project_path": cwd,
                "last_active": last_ts,
                "messages": stats.get("lines", 0),
                "tool_calls": stats.get("tool_calls", 0),
                "has_subagent": False,
                "last_action": last_action,
                "_waiting": waiting,
                "_error": False,
                "_in_progress": in_progress,
                "_had_tool": bool(stats.get("tool_calls")),
            }

        return self._cached_parse(cache_key, sig, build)

    def _scan_codex(self):
        root = Path(self.cfg["paths"].get("codex_sessions") or "")
        if not root.is_dir():
            return []
        candidates = []
        try:
            # 按年/月/日倒序只看最新几个目录，避免全量递归
            years = sorted([p for p in root.iterdir() if p.is_dir()], reverse=True)[:2]
            for y in years:
                months = sorted([p for p in y.iterdir() if p.is_dir()], reverse=True)[:3]
                for mo in months:
                    days = sorted([p for p in mo.iterdir() if p.is_dir()], reverse=True)[:10]
                    for d in days:
                        for f in d.glob("rollout-*.jsonl"):
                            try:
                                candidates.append((f.stat().st_mtime, f))
                            except Exception:
                                continue
        except Exception:
            return []
        candidates.sort(key=lambda x: x[0], reverse=True)
        out = []
        seen_ids = set()
        for _, f in candidates[:20]:
            try:
                info = self._codex_session(f)
            except Exception:
                info = None
            if info and info["id"] not in seen_ids:
                seen_ids.add(info["id"])
                out.append(info)
        return out

    # ---------- 4. Antigravity 会话（~/.gemini/antigravity*/brain/<id>） ----------
    def _antigravity_session(self, conv_dir, surface):
        transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if not transcript.exists():
            return None
        try:
            st = transcript.stat()
        except Exception:
            return None
        conv_id = conv_dir.name
        cache_key = f"antigravity:{transcript}"
        sig = (st.st_size, st.st_mtime)

        def build():
            stats = self._jsonl_stats(transcript, marker=b'"tool_calls"')
            if not stats:
                return None

            title, cwd = "", ""
            full_tp = conv_dir / ".system_generated" / "logs" / "transcript_full.jsonl"
            for idx, raw in enumerate(self._head_lines(transcript, 40)):
                try:
                    obj = json.loads(raw.decode("utf-8", "ignore"))
                except Exception:
                    continue
                if obj.get("type") == "USER_INPUT" and obj.get("source") != "SYSTEM" and not title:
                    raw_c = obj.get("content") or obj.get("text") or ""
                    # Orca dispatched worker 的前置引导约 3KB，compact transcript.jsonl 会截断 content 导致看不到 === TASK ===；
                    # 仅在此场景下按同索引补读 transcript_full.jsonl 对应行提取真实任务标题。
                    trunc = obj.get("truncated_fields") or []
                    if ("content" in trunc and "You are working inside Orca" in str(raw_c)
                            and "=== TASK ===" not in str(raw_c) and full_tp.exists()):
                        try:
                            full_lines = self._head_lines(full_tp, idx + 1)
                            if len(full_lines) > idx:
                                full_obj = json.loads(full_lines[idx].decode("utf-8", "ignore"))
                                raw_c = full_obj.get("content") or full_obj.get("text") or raw_c
                        except Exception:
                            pass
                    cand = clean_text(_clean_ag_user_content(raw_c))
                    if cand:
                        title = cand
                if not cwd:
                    cwd = str(obj.get("cwd") or obj.get("workspace") or "")
                if title and cwd:
                    break

            tail_objs = []
            for raw in self._tail_lines(transcript, 98304)[-40:]:
                try:
                    tail_objs.append(json.loads(raw.decode("utf-8", "ignore")))
                except Exception:
                    continue

            last_ts = st.st_mtime
            last_action = ""
            waiting = False
            in_progress = False
            latest_obj = tail_objs[-1] if tail_objs else None
            if latest_obj is not None:
                ltype = str(latest_obj.get("type") or "")
                lcalls = latest_obj.get("tool_calls") or []
                lstatus = str(latest_obj.get("status") or "").upper()
                if ltype == "USER_INPUT":
                    in_progress = True
                elif ltype == "GENERIC":
                    # 工具刚刚返回结果，模型还在继续推理下一步
                    in_progress = True
                elif ltype == "SYSTEM_MESSAGE":
                    # Orca 编排通知 / 后台任务完成消息到达，模型正在准备响应
                    in_progress = True
                elif ltype in ("PLANNER_RESPONSE", "MODEL_RESPONSE", "ASSISTANT", "assistant"):
                    if isinstance(lcalls, list) and lcalls:
                        in_progress = True
                        names = [str((c.get("name") if isinstance(c, dict) else c) or "") for c in lcalls]
                        if any(n == "ask_question" for n in names):
                            waiting = True
                            in_progress = False
                    elif lstatus not in ("DONE", "COMPLETED", ""):
                        in_progress = True

            for obj in reversed(tail_objs):
                ts = parse_ts(obj.get("created_at") or obj.get("timestamp"))
                if ts and ts > last_ts:
                    last_ts = ts
                otype = str(obj.get("type") or "")
                # 跳过原始工具输出（GENERIC: "Created At: ..."）与系统模板消息，避免原始壳文本污染实时状态
                if otype == "GENERIC":
                    continue
                if otype == "SYSTEM_MESSAGE":
                    if obj is latest_obj and not last_action:
                        raw_sys = str(obj.get("content") or "")
                        if "Task id" in raw_sys or "finished with result" in raw_sys:
                            last_action = "后台任务完成，继续推理…"
                        elif "orca" in raw_sys.lower() or "orchestration" in raw_sys.lower():
                            last_action = "收到 Orca 编排消息，正在处理…"
                        else:
                            last_action = "收到系统消息，正在处理…"
                        break
                    continue
                calls = obj.get("tool_calls") or []
                if isinstance(calls, list) and calls:
                    names = [str((c.get("name") if isinstance(c, dict) else c) or "") for c in calls]
                    names = [n for n in names if n]
                    if names:
                        last_action = _friendly_tools(names) or ("调用 " + "、".join(names)[:36])
                        if any(n == "ask_question" for n in names) and obj is latest_obj:
                            waiting = True
                        break
                txt = clean_text(_clean_ag_user_content(obj.get("content") or obj.get("text") or ""), 44)
                if txt and txt != "NO_REPLY":
                    if otype == "USER_INPUT":
                        last_action = "新请求：" + txt
                    else:
                        last_action = txt
                        if otype in ("PLANNER_RESPONSE", "MODEL_RESPONSE", "ASSISTANT", "assistant") and txt.endswith(("？", "?")):
                            waiting = True
                    break

            name = f"AGY·{surface}" if surface else "Antigravity"
            return {
                "id": f"antigravity:{conv_id}",
                "source": "antigravity",
                "surface": surface,
                "session": conv_id,
                "name": Path(cwd).name if cwd else name,
                "title": title or conv_id[:16],
                "latest": "",
                "project_path": cwd,
                "last_active": last_ts,
                "messages": stats.get("lines", 0),
                "tool_calls": stats.get("tool_calls", 0),
                "has_subagent": False,
                "last_action": last_action,
                "_waiting": waiting,
                "_error": False,
                "_in_progress": in_progress,
                "_had_tool": bool(stats.get("tool_calls")),
            }

        return self._cached_parse(cache_key, sig, build)

    def _antigravity_candidates(self):
        """枚举多根目录下的 Antigravity 会话目录（带目录级 mtime 轻量缓存，仍对 transcript.jsonl 实测 mtime）。"""
        roots = antigravity_brain_roots(self.cfg)
        if not roots:
            return []
        orca_root = _orca_agy_sessions_root(self.cfg)
        dir_sig = [
            (str(orca_root), self._dir_mtime(orca_root)),
        ]
        for brain, surface in roots:
            dir_sig.append((str(brain), surface, self._dir_mtime(brain)))
        sig_key = tuple(dir_sig)

        if self._ag_dir_cache and self._ag_dir_cache.get("key") == sig_key:
            entries = self._ag_dir_cache["entries"]
        else:
            entries = []
            for brain, surface in roots:
                try:
                    with os.scandir(brain) as it:
                        for entry in it:
                            if not entry.is_dir() or entry.name == "tempmediaStorage":
                                continue
                            tp = os.path.join(entry.path, ".system_generated", "logs", "transcript.jsonl")
                            entries.append((tp, Path(entry.path), surface))
                except Exception:
                    continue
            self._ag_dir_cache = {"key": sig_key, "entries": entries}

        candidates = []
        for tp, conv_path, surface in entries:
            # Windows NTFS 修改深层 transcript.jsonl 不会更新顶层会话目录 mtime，
            # 必须直接按 transcript.jsonl 的 mtime 排序，否则续聊历史会话会被截断丢弃。
            try:
                mtime = os.stat(tp).st_mtime
            except OSError:
                continue
            candidates.append((mtime, conv_path, surface))
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates

    def _scan_antigravity(self):
        candidates = self._antigravity_candidates()
        out = []
        seen_ids = set()
        for _, d, surface in candidates[:20]:
            try:
                info = self._antigravity_session(d, surface)
            except Exception:
                info = None
            if info and info["id"] not in seen_ids:
                seen_ids.add(info["id"])
                out.append(info)
        return out

    # ---------- 5. DeepSeek Harness (DSH) 会话（~/.dsh/sessions/<ws>/session-*） ----------
    @staticmethod
    def _dsh_workspace_name(folder_name):
        s = folder_name.strip("-")
        if not s:
            return "DSH"
        parts = [p for p in s.split("-") if p]
        return parts[-1] if parts else s

    def _dsh_session(self, ws_dir, sess_dir):
        # 支持 session.v4.jsonl.zstd / .jsonl.zst / .jsonl.gz / .jsonl
        log_file = None
        for pat in ("*.jsonl", "*.jsonl.gz", "*.jsonl.zstd", "*.jsonl.zst"):
            found = list(sess_dir.glob(pat))
            if found:
                log_file = max(found, key=lambda p: p.stat().st_mtime)
                break
        if log_file is None:
            return None
        try:
            st = log_file.stat()
        except Exception:
            return None

        sess_id = sess_dir.name
        cache_key = f"deepseek:{log_file}"
        sig = (st.st_size, st.st_mtime)

        def build():
            cwd, title, last_action = "", "", ""
            lines_count, tool_calls = 0, 0
            last_ts = st.st_mtime
            waiting = False
            in_progress = False
            # 思考 vs 执行：DSH 的 step 生命周期是
            #   step/start -> (思考) -> assistant/message -> tool/call -> tool/result -> step/end
            # 从 step/start 到第一条 tool/call 之间算"思考中"，之后算"执行中"。
            # thinking=True 且 in_progress=True 时前端显示「思考中」。
            thinking = False
            had_tool_in_step = False
            settled = False
            # 仍在运行的后台任务 id 集合（job/registered 未配对的 job/settled）
            live_jobs = set()

            raw_lines = None
            lname = log_file.name.lower()
            if lname.endswith(".jsonl"):
                raw_lines = self._head_lines(log_file, 60) + self._tail_lines(log_file, 65536)[-40:]
            elif lname.endswith(".jsonl.gz"):
                try:
                    with gzip.open(log_file, "rb") as gf:
                        data = gf.read(262144)
                    raw_lines = [ln for ln in data.split(b"\n") if ln.strip()]
                except Exception:
                    raw_lines = None
            elif lname.endswith((".jsonl.zstd", ".jsonl.zst")):
                # 取"头部少量行 + 尾部大块"，确保能看到最新的 step/tool 事件；
                # 旧实现只解压开头 256KB，等于永远停在会话最初的状态。
                raw_lines, _ok = _zstd_tail_lines(log_file)
                if not raw_lines:
                    raw_lines = _open_zstd_lines(log_file, max_bytes=262144)

            if raw_lines:
                lines_count = len(raw_lines)
                for raw in raw_lines:
                    try:
                        obj = json.loads(raw.decode("utf-8", "ignore"))
                    except Exception:
                        continue
                    kind = str(obj.get("type") or "")
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                    ts = parse_ts(obj.get("time") or obj.get("time0") or obj.get("createdAt"))
                    if ts and ts > last_ts:
                        last_ts = ts
                    if kind == "session":
                        cwd = cwd or str(obj.get("cwd") or "")
                    elif kind == "session/title" and data.get("title"):
                        title = clean_text(data.get("title"))
                    elif kind == "step/start":
                        # 新一轮 step 开始：进入"思考中"
                        in_progress = True
                        thinking = True
                        had_tool_in_step = False
                        settled = False
                    elif kind == "step/end":
                        # 本轮 step 结束：真正回到待命
                        in_progress = False
                        thinking = False
                        had_tool_in_step = False
                        settled = True
                    elif kind in ("tool-call-chunks", "tool/call"):
                        tool_calls += 1
                        tname = str(data.get("name") or data.get("toolName") or "")
                        if tname:
                            last_action = _friendly_tools([tname]) or ("调用 " + tname)
                        in_progress = True
                        thinking = False          # 开始用工具，"思考"转入"执行"
                        had_tool_in_step = True
                        settled = False
                    elif kind == "job/registered":
                        # 后台任务提交（pwsh 长命令、get_video_generation_task 轮询等）。
                        # 任务跑完才写 job/settled，这期间日志完全静止——
                        # 正是"长时间跑工具"导致 age 爆涨被误判卡住的原因。
                        job_id = str(data.get("jobId") or "")
                        if job_id:
                            live_jobs.add(job_id)
                        in_progress = True
                        thinking = False
                        settled = False
                    elif kind == "job/settled":
                        job_id = str(data.get("jobId") or "")
                        if job_id:
                            live_jobs.discard(job_id)
                        # 任务收尾不代表这一轮结束：后面通常还有 tool/result 与 step/end，
                        # 由它们决定 in_progress，这里只清"长任务"标记。
                    elif kind == "turn/start":
                        # 新一轮对话开始（用户消息进入 agent 循环）
                        in_progress = True
                        thinking = True
                        had_tool_in_step = False
                        settled = False
                    elif kind == "user/message":
                        cand = clean_text(data.get("text") or data.get("content") or "")
                        if cand:
                            if not title:
                                title = cand
                            last_action = "新请求：" + cand[:38]
                        in_progress = True
                        thinking = True           # 收到请求，接着就要思考
                        had_tool_in_step = False
                        settled = False
                    elif kind == "assistant/message":
                        # 只是一段模型输出，不代表这一轮结束——
                        # 之后通常紧跟 tool/call 或 step/end，所以这里不落 in_progress。
                        cand = clean_text(data.get("text") or data.get("content") or "", 44)
                        if cand:
                            last_action = cand
                        if in_progress and not had_tool_in_step:
                            thinking = True
                    elif kind in ("turn/done", "turn/end", "session/idle"):
                        # turn/end 是真实日志里的一轮结束标记（比 turn/done 常见），
                        # 出现在用户消息处理完毕、agent 交回控制权时。
                        in_progress = False
                        thinking = False
                        had_tool_in_step = False
                        settled = True

            ws_label = Path(cwd).name if cwd else self._dsh_workspace_name(ws_dir.name)
            return {
                "id": f"deepseek:{sess_id}",
                "source": "deepseek",
                "session": sess_id,
                "name": ws_label,
                "title": title or f"{ws_label} ({sess_id[:16]})",
                "latest": "",
                "project_path": cwd,
                "last_active": last_ts,
                "messages": lines_count,
                "tool_calls": tool_calls,
                "has_subagent": False,
                "last_action": last_action or ("已发现压缩轨迹" if raw_lines is None else ""),
                "_waiting": waiting,
                "_error": False,
                "_in_progress": in_progress,
                "_thinking": bool(thinking and in_progress),
                "_settled": bool(settled and not in_progress),
                # 有未收尾的后台任务：说明在等长任务（不是卡死），
                # 状态判定要放宽 working 的 120 秒上限。
                "_long_task": bool(live_jobs and in_progress),
                "_had_tool": bool(tool_calls),
            }

        return self._cached_parse(cache_key, sig, build)

    def _scan_deepseek(self):
        root = Path(self.cfg["paths"].get("dsh_sessions") or "")
        if not root.is_dir():
            return []
        candidates = self._dsh_candidates(root)
        out = []
        seen_ids = set()
        for _, ws, sd in candidates[:20]:
            try:
                info = self._dsh_session(ws, sd)
            except Exception:
                info = None
            if info and info["id"] not in seen_ids:
                seen_ids.add(info["id"])
                out.append(info)
        return out

    def _dsh_candidates(self, root):
        """枚举 dsh 会话候选目录（按轨迹文件 mtime 倒序）。

        这是本采集器最大的 CPU 热点：实测 21 个 workspace / 411 个 session 目录，
        每轮全量 scandir + stat 要 74ms，按 agent_interval=3s 计算约 2.5% 单核，
        纯属重复劳动——目录几分钟都不会变。

        因此按「root 与各 workspace 目录的 mtime 组合」做缓存：
        顶层或任一 workspace 目录 mtime 没变，就直接复用上一轮的候选表。
        新增 session 必然改所属 workspace 目录的 mtime，所以不会漏。
        """
        sig = [("", self._dir_mtime(root))]
        try:
            with os.scandir(root) as ws_it:
                ws_entries = [w for w in ws_it if w.is_dir()]
        except Exception:
            return []
        for w in sorted(ws_entries, key=lambda x: x.name):
            sig.append((w.name, self._dir_mtime(w.path)))
        sig_key = tuple(sig)

        if self._dsh_cache and self._dsh_cache.get("key") == sig_key:
            return self._dsh_cache["data"]

        candidates = []
        for ws in ws_entries:
            try:
                with os.scandir(ws.path) as sd_it:
                    for sd in sd_it:
                        if not sd.is_dir() or not sd.name.startswith(("session-", "orchestrator-")):
                            continue
                        # 按会话目录内真实轨迹文件 mtime 排序，避免 NTFS 目录 mtime 不刷新漏掉续聊会话
                        best_mt = 0.0
                        try:
                            with os.scandir(sd.path) as f_it:
                                for f in f_it:
                                    if f.is_file() and f.name.endswith((".jsonl", ".jsonl.gz", ".jsonl.zstd", ".jsonl.zst")):
                                        mt = f.stat().st_mtime
                                        if mt > best_mt:
                                            best_mt = mt
                        except OSError:
                            continue
                        if best_mt > 0.0:
                            candidates.append((best_mt, Path(ws.path), Path(sd.path)))
            except OSError:
                continue
        candidates.sort(key=lambda x: x[0], reverse=True)
        self._dsh_cache = {"key": sig_key, "data": candidates}
        return candidates

    @staticmethod
    def _dir_mtime(path):
        try:
            return Path(path).stat().st_mtime
        except OSError:
            return 0.0

    # ---------- 5.5 自定义 Agent（ui_state.json.agents.custom 驱动） ----------
    @staticmethod
    def _dot_get(obj, dotted, default=None):
        """按点号路径取值：a.b.c。中途缺字段返回 default。"""
        cur = obj
        for part in str(dotted or "").split("."):
            if not part:
                continue
            if isinstance(cur, dict):
                cur = cur.get(part)
            elif isinstance(cur, list):
                try:
                    cur = cur[int(part)]
                except (IndexError, ValueError):
                    return default
            else:
                return default
            if cur is None:
                return default
        return cur if cur is not None else default

    def _generic_files(self, paths):
        """展开 ~ 与 glob，按 mtime 取最新 GENERIC_MAX_FILES 个文件。"""
        found = {}
        home = str(Path.home())
        for raw in (paths or [])[:8]:
            s = str(raw or "").strip()
            if not s:
                continue
            if s == "~" or s.startswith(("~/", "~\\")):
                s = home + s[1:]
            try:
                if any(ch in s for ch in "*?["):
                    for hit in globmod.iglob(s, recursive=True):
                        p = Path(hit)
                        try:
                            if p.is_file():
                                found[str(p)] = p
                        except OSError:
                            continue
                else:
                    p = Path(s)
                    if p.is_dir():
                        # 目录：只取一层文件，不做递归（避免误扫整个用户目录）
                        try:
                            with os.scandir(p) as it:
                                for e in it:
                                    try:
                                        if e.is_file():
                                            found[e.path] = Path(e.path)
                                    except OSError:
                                        continue
                        except OSError:
                            continue
                    elif p.is_file():
                        found[str(p)] = p
            except Exception:
                continue
        pairs = []
        for p in found.values():
            try:
                pairs.append((p.stat().st_mtime, p))
            except OSError:
                continue
        pairs.sort(key=lambda x: x[0], reverse=True)
        return [p for _, p in pairs[:GENERIC_MAX_FILES]]

    def _generic_session(self, adef, path):
        """解析单个文件为一条与内置扫描器同构的会话 dict。"""
        st = path.stat()
        kind = (adef.get("discover") or {}).get("kind") or "none"
        fields = (adef.get("discover") or {}).get("fields") or {}
        aid = adef["id"]
        cache_key = "generic:%s:%s" % (aid, path)
        sig = (st.st_size, st.st_mtime)

        def build():
            last_ts = st.st_mtime
            title = ""
            text = ""
            tool_calls = 0
            messages = 0
            if kind == "jsonl":
                # 只读尾部 64KB：轨迹文件动辄几十 MB，整读会拖垮整轮扫描
                best = None
                for raw in reversed(self._tail_lines(path, GENERIC_TAIL_BYTES)):
                    try:
                        obj = json.loads(raw.decode("utf-8", "ignore"))
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        best = obj
                        break
                if best is not None:
                    if fields.get("title"):
                        title = clean_text(self._dot_get(best, fields["title"], ""), 60)
                    if fields.get("text"):
                        text = clean_text(self._dot_get(best, fields["text"], ""), 60)
                    if fields.get("ts"):
                        ts = parse_ts(self._dot_get(best, fields["ts"]))
                        if ts:
                            last_ts = max(last_ts, ts)
                    messages = 1
            # kind == "mtime" 或 jsonl 解析不出内容：用 mtime + 文件名造一条
            name = path.stem
            return {
                "id": "%s:%s" % (aid, name),
                "source": aid,
                "session": name,
                "name": adef.get("label") or aid,
                "title": title or name,
                "latest": text,
                "project_path": str(path.parent),
                "last_active": last_ts,
                "messages": messages,
                "tool_calls": tool_calls,
                "has_subagent": False,
                "last_action": text or "",
                "_waiting": False,
                "_error": False,
                "_in_progress": (time.time() - last_ts) < 60.0,
                "_had_tool": False,
            }

        return self._cached_parse(cache_key, sig, build)

    def _scan_generic(self, adef, now):
        """按自定义定义扫描（契约 §4 末节）。

        任何异常都返回 []，且同一个 Agent 只记一次 WARN，避免日志刷屏。
        """
        aid = ""
        try:
            aid = str((adef or {}).get("id") or "")
            if not aid:
                return []
            paths = ((adef.get("discover") or {}).get("paths") or [])
            if not paths:
                return []
            out = []
            for path in self._generic_files(paths):
                try:
                    info = self._generic_session(adef, path)
                except Exception:
                    info = None
                if info:
                    out.append(info)
            return out
        except Exception as exc:
            if aid and aid not in self._generic_warned:
                self._generic_warned.add(aid)
                log("自定义 Agent `%s` 扫描失败（后续不再重复提示）：%s: %s"
                    % (aid, type(exc).__name__, str(exc)[:160]), "WARN")
            return []

    def _scan_custom_defs(self, now):
        """扫描 ui_state.json 里定义的全部自定义 Agent。"""
        store = Handler.ui_state
        if store is None:
            return []
        out = []
        try:
            defs = store.custom_agents()
        except Exception:
            return out
        for adef in defs:
            try:
                out.extend(self._scan_generic(adef, now))
            except Exception:
                continue
        return out

    # ---------- 6. 自定义上报（带过期清理与主动结束支持） ----------
    def report(self, payload):
        name = clean_text(payload.get("name"), 40)
        if not name:
            return None
        if payload.get("remove"):
            with self.lock:
                self._reports.pop(name, None)
            self.scan()
            return {"id": f"custom:{name}", "removed": True}

        ttl = to_float(payload.get("ttl"), 30) or 30
        status_hint = str(payload.get("status") or "working").strip().lower()
        item = {
            "id": f"custom:{name}",
            "source": "custom",
            "session": name,
            "name": name,
            "title": clean_text(payload.get("message"), 60) or "（无描述）",
            "latest": "",
            "project_path": str(payload.get("project") or ""),
            "last_active": time.time(),
            "messages": 0,
            "tool_calls": 0,
            "has_subagent": False,
            "last_action": clean_text(payload.get("message"), 40),
            "progress": to_float(payload.get("progress")),
            "status_hint": status_hint,
            "ttl": max(5.0, ttl),
        }
        with self.lock:
            self._reports[name] = item
        self.scan()  # 上报后立刻刷新，无需等 3 秒周期
        return item

    def _custom_agents(self):
        now = time.time()
        expire_after = float(self.th.get("ended_minutes", 30)) * 60.0 * 2.0
        out = []
        with self.lock:
            for k in [k for k, v in self._reports.items() if now - v["last_active"] > max(expire_after, v["ttl"] * 10)]:
                self._reports.pop(k, None)
            items = list(self._reports.values())
        for it in items:
            age = now - it["last_active"]
            done = it["status_hint"] in ("done", "ended")
            lost = (not done) and (age > it["ttl"])
            out.append({
                "id": it["id"],
                "source": "custom",
                "session": it["session"],
                "name": it["name"],
                "title": it["title"],
                "latest": "",
                "project_path": it.get("project_path", ""),
                "last_active": it["last_active"],
                "messages": 0,
                "tool_calls": 0,
                "has_subagent": False,
                "last_action": it["last_action"],
                "progress": it.get("progress"),
                "_waiting": it["status_hint"] == "waiting",
                "_error": it["status_hint"] == "error",
                "_lost": lost,
                "_done": done,
                "_in_progress": it["status_hint"] == "working",
                "_had_tool": True,
            })
        return out

    # ---------- 状态判定 ----------
    def _status(self, a, now):
        age = max(0.0, now - a["last_active"])
        work = self.th.get("working_seconds", 120)
        stuck = self.th.get("stuck_minutes", 10) * 60
        ended = self.th.get("ended_minutes", 30) * 60
        if a.get("_done"):
            return "ended"
        if a.get("_lost"):
            return "lost"
        if a.get("_error") and age < ended:
            return "error"
        if a.get("_waiting") and age < ended:
            return "waiting"
        # 仅当最后一条事件明确处于“执行中/等待工具返回”时，超时未更新才判为“卡住”；
        # 已经正常回复完毕并等待用户下一句的会话判为“待命(idle)”，不再误报卡住！
        if a.get("_in_progress"):
            # 两类"慢但正常"要放宽 working 的 120 秒上限，否则会误报卡住：
            #   _thinking  —— 模型推理 2~10 分钟很正常
            #   _long_task —— 后台任务（job/registered 未 settled）还在跑，
            #                 日志期间完全静止，age 必然暴涨
            # 放宽只覆盖 working 区间；一旦超过 stuck 上限，仍是"卡住"。
            long_task = bool(a.get("_long_task"))
            if long_task:
                # 长任务在 stuck 上限内一律算"运行中"（它在推进，只是没新日志）；
                # 超过上限仍报"卡住"，避免任务真的挂了却一直显示正常。
                if age < stuck:
                    return "working"
                return "stuck" if age < ended else "ended"
            if age < work:
                return "thinking" if a.get("_thinking") else "working"
            # 思考中：超过 working 但未到 stuck，仍算在想（别报卡住）
            if a.get("_thinking") and age < stuck:
                return "thinking"
            if age < stuck:
                return "stuck"
            if age < ended:
                return "idle"
            return "ended"
        # _settled：采集器明确读到了收尾事件（DSH 的 step/end、turn/end）。
        # 这种情况已经是"答完了在等你"，不该再套下面的 15 秒"刚写完=运行中"兜底，
        # 否则每轮结束都会虚报十几秒运行中。未设该标记的采集源保持原行为。
        if a.get("_settled"):
            return "idle" if age < ended else "ended"
        if age < 15:
            return "working"
        if age < ended:
            return "idle"
        return "ended"

    def scan(self):
        now = time.time()
        self._seen_cache_keys = set()
        agents = (
            self._scan_claude()
            + self._scan_codebuddy()
            + self._scan_antigravity()
            + self._scan_codex()
            + self._scan_deepseek()
            + self._scan_doubao()
            + self._scan_custom_defs(now)
            + self._custom_agents()
        )

        # 回收已不存在于当前扫描集合的解析缓存，避免内存长期增长
        if len(self._parsed_cache) > 500:
            for k in [k for k in self._parsed_cache if k not in self._seen_cache_keys]:
                self._parsed_cache.pop(k, None)
        if len(self._file_cache) > 500:
            self._file_cache.clear()

        for a in agents:
            a["status"] = self._status(a, now)
            a["age_sec"] = max(0, int(now - a["last_active"]))
            for k in ("_waiting", "_error", "_lost", "_done", "_had_tool", "_in_progress"):
                a.pop(k, None)

        agents.sort(key=lambda a: (STATUS_ORDER.index(a["status"]), -a["last_active"]))

        counts = {s: 0 for s in STATUS_ORDER}
        for a in agents:
            counts[a["status"]] = counts.get(a["status"], 0) + 1

        with self.lock:
            prev = self._prev_status
            review_at = self._review_at
            for a in agents:
                aid = a["id"]
                st = a["status"]
                old = prev.get(aid)
                if old and old != st:
                    self._events.append({
                        "ts": round(now, 3),
                        "id": aid,
                        "source": a["source"],
                        "name": a["name"],
                        "title": a["title"],
                        "from": old,
                        "to": st,
                    })
                    if old in ("working", "stuck", "waiting") and st == "idle":
                        review_at[aid] = now
                    elif st in ("working", "ended", "error", "lost"):
                        review_at.pop(aid, None)
                elif st in ("working", "ended", "error", "lost"):
                    review_at.pop(aid, None)
                prev[aid] = st

                fin_ts = review_at.get(aid)
                if fin_ts and (now - fin_ts) > 900:
                    review_at.pop(aid, None)
                    fin_ts = None
                a["just_finished"] = bool(fin_ts and st == "idle")
                a["finished_at"] = round(fin_ts, 1) if a["just_finished"] else None

            known = {a["id"] for a in agents}
            for gone in [k for k in prev if k not in known]:
                prev.pop(gone, None)
            for gone in [k for k in review_at if k not in known]:
                review_at.pop(gone, None)
            self._events = self._events[-50:]
            events = list(reversed(self._events))

        # 待验收排在 idle 之前，紧贴 working/waiting/stuck，一眼能看到刚跑完的任务
        agents.sort(key=lambda a: (
            STATUS_ORDER.index(a["status"]),
            0 if a.get("just_finished") else 1,
            -a["last_active"],
        ))
        counts["review"] = sum(1 for a in agents if a.get("just_finished"))

        snap = {
            "generated": round(now, 3),
            "counts": counts,
            "total": len(agents),
            "agents": agents,
            "events": events,
        }

        # 实质性变化指纹（忽略仅因时间流逝导致的 age_sec 微小递增），同时每 30s 强制推一次保持时间显示新鲜
        sig = tuple(
            (a["id"], a["status"], bool(a.get("just_finished")), a["last_action"], a["messages"], a["tool_calls"], a.get("progress"))
            for a in agents[:30]
        ) + (len(agents), len(events))
        encoded = json.dumps(snap, ensure_ascii=False).encode("utf-8")

        with self.lock:
            self.snapshot = snap
            self._snapshot_bytes = encoded
            if sig != self._last_sig or (now - self._last_push_ts) >= 30.0:
                self._last_sig = sig
                self._last_push_ts = now
                self.version += 1
                self.cond.notify_all()
        return snap

    def ack_review(self, agent_id=None):
        with self.lock:
            if agent_id:
                self._review_at.pop(str(agent_id), None)
            else:
                self._review_at.clear()
        self.scan()
        return {"ok": True}

    def get(self):
        with self.lock:
            return self.snapshot

    def get_bytes(self):
        with self.lock:
            return self.version, self._snapshot_bytes


# ============================================================
# 竖屏中控增强：本地天气缓存 + 剪贴板历史 + 常用 Prompt
# ============================================================

_DEFAULT_PROMPTS = [
    {
        "id": "p_compact",
        "title": "精简上下文",
        "tag": "/compact",
        "text": "/compact 保留核心目标、关键结论与未完成待办，丢弃冗长日志与试错过程。",
    },
    {
        "id": "p_review",
        "title": "代码审查",
        "tag": "Review",
        "text": "请审查当前改动，重点检查边界条件、异常处理、并发安全与性能隐患，直接给出具体修改建议。",
    },
    {
        "id": "p_rootcause",
        "title": "根因定位",
        "tag": "Debug",
        "text": "先不要急着改代码，请基于日志和调用链定位根因，列出最可能的 2~3 个原因并给出验证步骤。",
    },
    {
        "id": "p_compare",
        "title": "方案对比",
        "tag": "Design",
        "text": "请对比 2~3 种实现方案的优缺点、改动范围和长期维护成本，并给出你的推荐方案。",
    },
    {
        "id": "p_minfix",
        "title": "最小改动修复",
        "tag": "Fix",
        "text": "请做最小范围改动修复这个问题，不要重构无关代码，改完后执行验证。",
    },
    {
        "id": "p_summary",
        "title": "改动总结",
        "tag": "Summary",
        "text": "用简洁要点总结本轮修改的文件、核心改动、验证结果以及仍需注意的风险点。",
    },
]

_WMO_ZH = {
    0: ("晴", "sun"),
    1: ("晴间少云", "sun"),
    2: ("多云", "cloud-sun"),
    3: ("阴", "cloud"),
    45: ("雾", "fog"),
    48: ("冻雾", "fog"),
    51: ("毛毛雨", "rain"),
    53: ("小雨", "rain"),
    55: ("中雨", "rain"),
    56: ("冻雨", "rain"),
    57: ("强冻雨", "rain"),
    61: ("小雨", "rain"),
    63: ("中雨", "rain"),
    65: ("大雨", "rain"),
    66: ("冻雨", "rain"),
    67: ("强冻雨", "rain"),
    71: ("小雪", "snow"),
    73: ("中雪", "snow"),
    75: ("大雪", "snow"),
    77: ("雪粒", "snow"),
    80: ("阵雨", "rain"),
    81: ("强阵雨", "rain"),
    82: ("暴雨", "rain"),
    85: ("阵雪", "snow"),
    86: ("强阵雪", "snow"),
    95: ("雷阵雨", "storm"),
    96: ("雷暴冰雹", "storm"),
    99: ("强雷暴", "storm"),
}


class PortraitStore:
    """管理竖屏中控墙数据：本地天气缓存、Windows 剪贴板历史、常用 Prompt（纯本地持久化）。"""

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    CLIP_KEEP = 10          # 剪贴板历史保留条数

    def __init__(self, base_dir):
        self.data_path = Path(base_dir) / "portrait_data.json"
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._weather_wake = threading.Event()

        self._city_override = ""
        self._prompts = [dict(p) for p in _DEFAULT_PROMPTS]
        self._notes = {
            "todos": [],
            "cards": [
                {"id": "n_init_1", "title": "随手便签", "text": "", "color": "amber", "updated": round(time.time(), 1)},
            ],
        }
        self._clipboard = []
        self._last_clip_seq = None
        self._weather = {"ok": False, "status": "loading", "city": "", "desc": "获取天气中…"}
        self._weather_ts = 0.0
        self._weather_fail = 0          # 连续失败次数（驱动指数退避与 stale 标记）
        self._weather_next = 0.0        # 下次重试的绝对时间戳
        self._weather_thread = None
        self._geo_cache = None
        self._geo_ts = 0.0
        # city_override 的地理编码结果与 IP 定位结果分别落盘/缓存，避免每次刷新都重解析
        self._geo_by_city = {}   # "<city>" -> {"geo": {...}, "ts": ...}
        self._geo_ip = None      # {"geo": {...}, "ts": ...}
        self._geo_dirty = False

        self._load_file()
        self._init_win32_clip()
        threading.Thread(target=self._clip_loop, daemon=True).start()
        threading.Thread(target=self._weather_loop, daemon=True).start()

    def close(self):
        self._stop.set()
        self._weather_wake.set()

    def _load_file(self):
        if not self.data_path.exists():
            self._save_file()
            return
        try:
            raw = json.loads(self.data_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._city_override = str(raw.get("weather_city") or "").strip()
                # 恢复地理编码缓存（重启后无需重新解析城市坐标）
                gc = raw.get("geo_cache")
                if isinstance(gc, dict):
                    by_city = gc.get("by_city")
                    if isinstance(by_city, dict):
                        now_ts = time.time()
                        for k, v in by_city.items():
                            if not isinstance(v, dict) or not isinstance(v.get("geo"), dict):
                                continue
                            ts = to_float(v.get("ts"), 0) or 0
                            if now_ts - ts >= 86400:
                                continue
                            try:
                                geo = {
                                    "city": str(v["geo"].get("city") or ""),
                                    "lat": float(v["geo"]["lat"]),
                                    "lon": float(v["geo"]["lon"]),
                                }
                            except (KeyError, TypeError, ValueError):
                                continue
                            if geo["city"]:
                                self._geo_by_city[str(k)] = {"geo": geo, "ts": ts}
                    ip = gc.get("ip")
                    if isinstance(ip, dict) and isinstance(ip.get("geo"), dict):
                        ts = to_float(ip.get("ts"), 0) or 0
                        if time.time() - ts < 21600:
                            try:
                                geo = {
                                    "city": str(ip["geo"].get("city") or ""),
                                    "lat": float(ip["geo"]["lat"]),
                                    "lon": float(ip["geo"]["lon"]),
                                }
                                self._geo_ip = {"geo": geo, "ts": ts}
                                self._geo_cache = dict(geo)
                                self._geo_ts = ts
                            except (KeyError, TypeError, ValueError):
                                pass
                if isinstance(raw.get("prompts"), list) and raw["prompts"]:
                    self._prompts = [
                        {
                            "id": str(p.get("id") or f"p_{i}"),
                            "title": clean_text(p.get("title"), 24) or "未命名",
                            "tag": clean_text(p.get("tag"), 14),
                            "text": str(p.get("text") or "").strip()[:2000],
                        }
                        for i, p in enumerate(raw["prompts"])
                        if isinstance(p, dict) and str(p.get("text") or "").strip()
                    ]
                if isinstance(raw.get("notes"), dict):
                    nt = raw["notes"]
                    todos = []
                    for i, td in enumerate(nt.get("todos") or []):
                        if isinstance(td, dict) and str(td.get("text") or "").strip():
                            todos.append({
                                "id": str(td.get("id") or f"t_{i}"),
                                "text": str(td.get("text") or "").strip()[:200],
                                "done": bool(td.get("done")),
                                "ts": to_float(td.get("ts"), time.time()) or time.time(),
                            })
                    cards = []
                    valid_colors = ("amber", "blue", "mint", "purple", "rose")
                    for i, cd in enumerate(nt.get("cards") or []):
                        if isinstance(cd, dict):
                            col = str(cd.get("color") or "amber")
                            if col not in valid_colors:
                                col = "amber"
                            cards.append({
                                "id": str(cd.get("id") or f"n_{i}"),
                                "title": clean_text(cd.get("title"), 30),
                                "text": str(cd.get("text") or "")[:6000],
                                "color": col,
                                "updated": to_float(cd.get("updated"), time.time()) or time.time(),
                            })
                    # 兼容旧版单文本框数据迁移到第一张便签卡
                    old_text = str(nt.get("text") or "").strip()
                    if not cards and old_text:
                        cards.append({
                            "id": f"n_{int(time.time() * 1000)}",
                            "title": "随手便签",
                            "text": old_text[:6000],
                            "color": "amber",
                            "updated": round(time.time(), 1),
                        })
                    # 只有当文件里确实存在有效便签数据时才覆盖默认值。
                    # 否则空文件（{"todos":[],"cards":[]}）会把内存里的默认初始便签
                    # 也清成空列表，再被 _save_file 写回磁盘，形成"便签莫名丢失"。
                    if todos or cards:
                        self._notes = {
                            "todos": todos[:60],
                            "cards": cards[:40],
                        }
                # 恢复剪贴板历史（旧版本未落盘，读到 None 时保持空列表即可）
                if isinstance(raw.get("clipboard"), list):
                    clips = []
                    for c in raw["clipboard"]:
                        if not isinstance(c, dict):
                            continue
                        txt = str(c.get("text") or "").strip()
                        if len(txt) < 2:
                            continue
                        clips.append({
                            "id": str(c.get("id") or f"c_{int(time.time() * 1000)}_{len(clips)}"),
                            "text": txt[:4000],
                            "preview": str(c.get("preview") or re.sub(r"\s+", " ", txt)[:90]),
                            "chars": int(c.get("chars") or len(txt)),
                            "ts": to_float(c.get("ts"), time.time()) or time.time(),
                        })
                    self._clipboard = clips[:self.CLIP_KEEP]
        except Exception:
            pass

    def _save_file(self):
        try:
            payload = {
                "weather_city": self._city_override,
                "geo_cache": {
                    "by_city": self._geo_by_city,
                    "ip": self._geo_ip,
                },
                "prompts": self._prompts,
                "notes": self._notes,
                # 剪贴板历史此前未落盘，导致每次重启都清空；这里一并持久化。
                "clipboard": self._clipboard,
            }
            tmp = self.data_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.data_path)
        except Exception:
            pass

    # ---------- Windows 剪贴板读写 ----------
    def _init_win32_clip(self):
        self._u32 = None
        self._k32 = None
        if os.name != "nt":
            return
        try:
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            u32.GetClipboardSequenceNumber.restype = wintypes.DWORD
            u32.OpenClipboard.argtypes = [wintypes.HWND]
            u32.OpenClipboard.restype = wintypes.BOOL
            u32.CloseClipboard.restype = wintypes.BOOL
            u32.EmptyClipboard.restype = wintypes.BOOL
            u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
            u32.IsClipboardFormatAvailable.restype = wintypes.BOOL
            u32.GetClipboardData.argtypes = [wintypes.UINT]
            u32.GetClipboardData.restype = wintypes.HANDLE
            u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
            u32.SetClipboardData.restype = wintypes.HANDLE
            k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            k32.GlobalUnlock.restype = wintypes.BOOL
            k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
            k32.GlobalAlloc.restype = wintypes.HGLOBAL
            k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
            self._u32 = u32
            self._k32 = k32
        except Exception:
            self._u32 = None
            self._k32 = None

    def _read_win_clipboard(self):
        if not self._u32 or not self._k32:
            return None
        if not self._u32.IsClipboardFormatAvailable(self.CF_UNICODETEXT):
            return None
        if not self._u32.OpenClipboard(None):
            return None
        try:
            h = self._u32.GetClipboardData(self.CF_UNICODETEXT)
            if not h:
                return None
            ptr = self._k32.GlobalLock(h)
            if not ptr:
                return None
            try:
                return ctypes.wstring_at(ptr)
            finally:
                self._k32.GlobalUnlock(h)
        finally:
            self._u32.CloseClipboard()

    def set_clipboard(self, text):
        s = str(text or "")
        if not s:
            return {"ok": False, "error": "内容为空"}
        if not self._u32 or not self._k32:
            return {"ok": False, "error": "当前系统不支持剪贴板写入"}
        raw = s.encode("utf-16-le") + b"\x00\x00"
        for _ in range(4):
            if self._u32.OpenClipboard(None):
                try:
                    self._u32.EmptyClipboard()
                    hmem = self._k32.GlobalAlloc(self.GMEM_MOVEABLE, len(raw))
                    if not hmem:
                        return {"ok": False, "error": "分配内存失败"}
                    ptr = self._k32.GlobalLock(hmem)
                    if not ptr:
                        self._k32.GlobalFree(hmem)
                        return {"ok": False, "error": "锁定内存失败"}
                    ctypes.memmove(ptr, raw, len(raw))
                    self._k32.GlobalUnlock(hmem)
                    if not self._u32.SetClipboardData(self.CF_UNICODETEXT, hmem):
                        self._k32.GlobalFree(hmem)
                        return {"ok": False, "error": "写入剪贴板失败"}
                finally:
                    self._u32.CloseClipboard()
                with self.lock:
                    self._last_clip_seq = int(self._u32.GetClipboardSequenceNumber())
                self._record_clip(s)
                return {"ok": True}
            time.sleep(0.05)
        return {"ok": False, "error": "剪贴板正被占用"}

    def _record_clip(self, text):
        clean = str(text or "").strip()
        if len(clean) < 2:
            return
        stored = clean[:4000]
        preview = re.sub(r"\s+", " ", stored)[:90]
        now = time.time()
        with self.lock:
            # 已存在则不再重复写入磁盘（去重后内容未变时省一次 IO）
            if self._clipboard and self._clipboard[0]["text"] == stored:
                return
            self._clipboard = [c for c in self._clipboard if c["text"] != stored]
            self._clipboard.insert(0, {
                "id": f"c_{int(now * 1000)}",
                "text": stored,
                "preview": preview,
                "chars": len(clean),
                "ts": round(now, 1),
            })
            self._clipboard = self._clipboard[:self.CLIP_KEEP]
            # 落盘，避免重启后历史清空
            self._save_file()

    def _clip_loop(self):
        while not self._stop.is_set():
            try:
                if self._u32:
                    seq = int(self._u32.GetClipboardSequenceNumber())
                    if seq != self._last_clip_seq:
                        self._last_clip_seq = seq
                        txt = self._read_win_clipboard()
                        if txt:
                            self._record_clip(txt)
            except Exception:
                pass
            self._stop.wait(1.2)

    def get_clipboard(self):
        with self.lock:
            return {"items": list(self._clipboard)}

    def clear_clipboard_history(self):
        with self.lock:
            self._clipboard = []
            self._save_file()
        return {"ok": True}

    # ---------- 常用 Prompt 管理 ----------
    def get_prompts(self):
        with self.lock:
            return {"prompts": list(self._prompts)}

    def mutate_prompt(self, payload):
        action = str(payload.get("action") or "add").strip().lower()
        with self.lock:
            if action == "delete":
                pid = str(payload.get("id") or "")
                self._prompts = [p for p in self._prompts if p["id"] != pid]
                self._save_file()
                return {"ok": True, "prompts": list(self._prompts)}
            if action == "add":
                title = clean_text(payload.get("title"), 24)
                text = str(payload.get("text") or "").strip()[:2000]
                tag = clean_text(payload.get("tag"), 14)
                if not text:
                    return {"ok": False, "error": "Prompt 内容不能为空"}
                if not title:
                    title = clean_text(text, 16)
                item = {
                    "id": f"p_{int(time.time() * 1000)}",
                    "title": title,
                    "tag": tag or "自定义",
                    "text": text,
                }
                self._prompts.insert(0, item)
                self._prompts = self._prompts[:24]
                self._save_file()
                return {"ok": True, "item": item, "prompts": list(self._prompts)}
        return {"ok": False, "error": "不支持的操作"}

    # ---------- 桌面便签（快捷清单 + 多卡片便签） ----------
    _CARD_COLORS = ("amber", "blue", "mint", "purple", "rose")

    def get_notes(self):
        with self.lock:
            return self.get_notes_unlocked()

    def mutate_notes(self, payload):
        action = str(payload.get("action") or "").strip().lower()
        with self.lock:
            cards = self._notes.setdefault("cards", [])
            if action == "add_card":
                col = str(payload.get("color") or "")
                if col not in self._CARD_COLORS:
                    col = self._CARD_COLORS[len(cards) % len(self._CARD_COLORS)]
                item = {
                    "id": f"n_{int(time.time() * 1000)}_{len(cards)}",
                    "title": clean_text(payload.get("title"), 30),
                    "text": str(payload.get("text") or "")[:6000],
                    "color": col,
                    "updated": round(time.time(), 1),
                }
                cards.insert(0, item)
                self._notes["cards"] = cards[:40]
                self._save_file()
                return {"ok": True, "card": dict(item), "notes": self.get_notes_unlocked()}
            if action == "update_card":
                cid = str(payload.get("id") or "")
                for c in cards:
                    if c["id"] == cid:
                        if "title" in payload:
                            c["title"] = clean_text(payload.get("title"), 30)
                        if "text" in payload:
                            c["text"] = str(payload.get("text") or "")[:6000]
                        if "color" in payload and payload["color"] in self._CARD_COLORS:
                            c["color"] = payload["color"]
                        c["updated"] = round(time.time(), 1)
                        self._save_file()
                        return {"ok": True, "card": dict(c), "notes": self.get_notes_unlocked()}
                return {"ok": False, "error": "未找到该便签卡片"}
            if action == "delete_card":
                cid = str(payload.get("id") or "")
                self._notes["cards"] = [c for c in cards if c["id"] != cid]
                self._save_file()
                return {"ok": True, "notes": self.get_notes_unlocked()}
            if action == "add_todo":
                txt = str(payload.get("text") or "").strip()[:200]
                if not txt:
                    return {"ok": False, "error": "便签内容不能为空"}
                item = {"id": f"t_{int(time.time() * 1000)}", "text": txt, "done": False, "ts": round(time.time(), 1)}
                self._notes.setdefault("todos", []).insert(0, item)
                self._notes["todos"] = self._notes["todos"][:60]
                self._save_file()
                return {"ok": True, "notes": self.get_notes_unlocked()}
            if action == "toggle_todo":
                tid = str(payload.get("id") or "")
                for t in self._notes.get("todos", []):
                    if t["id"] == tid:
                        t["done"] = not t["done"]
                        break
                self._save_file()
                return {"ok": True, "notes": self.get_notes_unlocked()}
            if action == "delete_todo":
                tid = str(payload.get("id") or "")
                self._notes["todos"] = [t for t in self._notes.get("todos", []) if t["id"] != tid]
                self._save_file()
                return {"ok": True, "notes": self.get_notes_unlocked()}
            if action == "clear_done":
                self._notes["todos"] = [t for t in self._notes.get("todos", []) if not t.get("done")]
                self._save_file()
                return {"ok": True, "notes": self.get_notes_unlocked()}
        return {"ok": False, "error": "不支持的操作"}

    def get_notes_unlocked(self):
        return {
            "todos": [dict(t) for t in self._notes.get("todos", [])],
            "cards": [dict(c) for c in self._notes.get("cards", [])],
        }

    # ---------- 本地天气缓存（Open-Meteo，免 Key，离线安全回退） ----------
    # 天气 API 全是公网直连服务，走本机 HTTP 代理（如 127.0.0.1:7890）实测反而更慢：
    # 实测 forecast 直连 1.6~3.0s vs 走代理 1.7~3.6s，geocoding 最差 5.4s。
    # 这里固定用空 ProxyHandler 的 opener 直连，不受 HTTP(S)_PROXY 影响。
    _WEATHER_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def _http_json(cls, url, timeout=4.5):
        req = urllib.request.Request(url, headers={"User-Agent": "DesktopDashboard/2.0"})
        with cls._WEATHER_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))

    def _resolve_geo(self, city_override):
        now = time.time()
        if city_override:
            # 城市级地理编码结果长期稳定，落盘缓存 24 小时，避免每次刷新都多花一次 2s+ 的往返
            cache_key = city_override.strip().lower()
            hit = self._geo_by_city.get(cache_key)
            if hit and (now - hit.get("ts", 0)) < 86400:
                return dict(hit["geo"])
            u = f"https://geocoding-api.open-meteo.com/v1/search?name={quote(city_override)}&count=1&language=zh&format=json"
            data = self._http_json(u, timeout=4.5)
            res = (data.get("results") or [])
            if res:
                r0 = res[0]
                geo = {
                    "city": r0.get("name") or city_override,
                    "lat": float(r0["latitude"]),
                    "lon": float(r0["longitude"]),
                }
                self._geo_by_city[cache_key] = {"geo": dict(geo), "ts": now}
                self._geo_dirty = True
                return geo
            return None
        if self._geo_ip and (now - self._geo_ip.get("ts", 0)) < 21600:
            return dict(self._geo_ip["geo"])
        if self._geo_cache and (now - self._geo_ts) < 21600:
            return self._geo_cache
        for url, parser in (
            ("http://ip-api.com/json/?lang=zh-CN", lambda d: (
                {"city": d.get("city") or d.get("regionName") or "本地", "lat": float(d["lat"]), "lon": float(d["lon"])}
                if d.get("status") == "success" and d.get("lat") is not None else None
            )),
            ("https://ipwho.is/?lang=zh-CN", lambda d: (
                {"city": d.get("city") or d.get("region") or "本地", "lat": float(d["latitude"]), "lon": float(d["longitude"])}
                if d.get("success") and d.get("latitude") is not None else None
            )),
        ):
            try:
                g = parser(self._http_json(url, timeout=4.0))
                if g:
                    self._geo_cache = g
                    self._geo_ts = now
                    self._geo_ip = {"geo": dict(g), "ts": now}
                    self._geo_dirty = True
                    return g
            except Exception:
                continue
        return None

    def _fetch_weather(self):
        with self.lock:
            city_override = self._city_override
        geo = self._resolve_geo(city_override)
        if not geo:
            return None
        # _geo_by_city 在 _resolve_geo 里写过，这里再锁一下保证 _save_file 读到的是一致快照
        with self.lock:
            geo_pairs = {k: dict(v) for k, v in self._geo_by_city.items()}
        u = (
            f"https://api.open-meteo.com/v1/forecast?latitude={geo['lat']:.4f}&longitude={geo['lon']:.4f}"
            "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
            "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
            "&timezone=auto&forecast_days=1"
        )
        data = self._http_json(u, timeout=4.5)
        w = self._build_weather(data, geo, city_override)
        # 首次解析出的新城市坐标需要尽快落盘，重启后才不用重解析。
        # 这里必须在锁内完成，避免与 HTTP 线程的 _save_file 交错写出半截数据。
        if geo_pairs != self._geo_by_city:
            with self.lock:
                if self._geo_dirty:
                    self._geo_dirty = False
                    self._save_file()
        return w

    @staticmethod
    def _build_weather(data, geo, city_override):
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        code = int(cur.get("weather_code") or 0)
        desc, icon = _WMO_ZH.get(code, ("多云", "cloud"))
        hi_list = daily.get("temperature_2m_max") or []
        lo_list = daily.get("temperature_2m_min") or []
        rain_list = daily.get("precipitation_probability_max") or []
        return {
            "ok": True,
            "status": "live",
            "city": geo["city"],
            "custom_city": city_override,
            "temp": round(float(cur.get("temperature_2m")), 1) if cur.get("temperature_2m") is not None else None,
            "feels": round(float(cur.get("apparent_temperature")), 1) if cur.get("apparent_temperature") is not None else None,
            "humidity": int(round(float(cur.get("relative_humidity_2m")))) if cur.get("relative_humidity_2m") is not None else None,
            "wind_kmh": round(float(cur.get("wind_speed_10m")), 1) if cur.get("wind_speed_10m") is not None else None,
            "hi": round(float(hi_list[0]), 0) if hi_list and hi_list[0] is not None else None,
            "lo": round(float(lo_list[0]), 0) if lo_list and lo_list[0] is not None else None,
            "rain_prob": int(rain_list[0]) if rain_list and rain_list[0] is not None else None,
            "code": code,
            "desc": desc,
            "icon": icon,
            "updated": round(time.time(), 1),
        }

    def _weather_loop(self):
        """/api/weather 的刷新循环。

        公网天气 API 在本机长期 handshake 超时（server.log 每 180 秒一条 URLError）。
        改为指数退避：180s → 5min → 15min → 30min 封顶，成功一次立刻回到 180s；
        失败只记一次 WARN 后进入静默，不再刷屏。接口侧始终拿缓存 + stale 标记。
        """
        fail_streak = 0
        while not self._stop.is_set():
            self._weather_wake.clear()
            wait = WEATHER_BASE_SEC
            try:
                w = self._fetch_weather()
                if w:
                    fail_streak = 0
                    with self.lock:
                        self._weather = w
                        self._weather_ts = time.time()
                        self._weather_fail = 0
                        self._weather_next = 0.0
                else:
                    # 拿不到地理坐标（IP 定位与地理编码都失败）
                    fail_streak += 1
                    wait = self._weather_backoff(fail_streak)
                    if fail_streak <= 3:  # 连续失败超过 3 次后不再写日志
                        log("天气定位失败（连续 %d 次），%d 秒后重试" % (fail_streak, int(wait)), "WARN")
                    with self.lock:
                        self._weather_fail = fail_streak
                        self._weather_next = time.time() + wait
                        if not self._weather.get("ok"):
                            self._weather = {
                                "ok": False,
                                "status": "offline",
                                "city": self._city_override or "未定位",
                                "custom_city": self._city_override,
                                "desc": "点击设城市或重试",
                            }
            except Exception as exc:
                fail_streak += 1
                wait = self._weather_backoff(fail_streak)
                if fail_streak <= 3:
                    log("天气抓取异常（连续 %d 次）：%s: %s，%d 秒后重试"
                        % (fail_streak, type(exc).__name__, str(exc)[:120], int(wait)), "WARN")
                with self.lock:
                    self._weather_fail = fail_streak
                    self._weather_next = time.time() + wait
                    if not self._weather.get("ok"):
                        self._weather = {
                            "ok": False,
                            "status": "offline",
                            "city": self._city_override or "离线",
                            "custom_city": self._city_override,
                            "desc": "网络暂不可达",
                        }
            self._weather_wake.wait(wait)

    @staticmethod
    def _weather_backoff(streak):
        """180s → 300s → 900s → 1800s 封顶。"""
        table = (WEATHER_BASE_SEC, 300.0, 900.0, 1800.0)
        return table[min(max(streak, 0), len(table) - 1)]

    def refresh_weather_async(self):
        """后台触发一次天气刷新，绝不阻塞调用方（HTTP 线程）。"""
        if self._weather_thread is not None and self._weather_thread.is_alive():
            self._weather_wake.set()
            return
        def _run():
            try:
                w = self._fetch_weather()
                with self.lock:
                    if w:
                        self._weather = w
                        self._weather_ts = time.time()
                        self._weather_fail = 0
                        self._weather_next = 0.0
                    else:
                        self._weather_fail += 1
                        self._weather_next = time.time() + self._weather_backoff(self._weather_fail)
            except Exception as exc:
                with self.lock:
                    self._weather_fail += 1
                    self._weather_next = time.time() + self._weather_backoff(self._weather_fail)
                log("天气后台刷新失败：%s: %s" % (type(exc).__name__, str(exc)[:120]), "WARN")
        self._weather_thread = threading.Thread(target=_run, daemon=True)
        self._weather_thread.start()

    def get_weather(self):
        """返回天气缓存。附 stale / next_retry_sec 供设置中心与首屏提示用。

        只新增字段，原有 ok/status/city/desc/temp… 全部保持兼容。
        """
        with self.lock:
            out = dict(self._weather)
            out["stale"] = bool(self._weather_fail > 0)
            next_retry = 0.0
            if self._weather_fail > 0 and self._weather_next > 0:
                next_retry = max(0.0, self._weather_next - time.time())
            out["next_retry_sec"] = int(next_retry)
            return out

    def set_weather_city(self, city):
        c = clean_text(city, 30)
        with self.lock:
            self._city_override = c
            self._geo_cache = None
            self._geo_ts = 0.0
            # 切城市只应让"该城市"重新解析，IP 定位缓存与其它城市的解析结果继续复用
            # 立刻把界面切到"获取中"，避免用户改完城市还盯着旧城市的数值
            prev = self._weather or {}
            self._weather = {
                "ok": False,
                "status": "loading",
                "city": c or prev.get("city") or "定位中",
                "custom_city": c,
                "desc": "获取天气中…",
                "temp": prev.get("temp"),
                "feels": prev.get("feels"),
                "humidity": prev.get("humidity"),
                "wind_kmh": prev.get("wind_kmh"),
                "hi": prev.get("hi"),
                "lo": prev.get("lo"),
                "rain_prob": prev.get("rain_prob"),
                "code": prev.get("code"),
                "icon": prev.get("icon"),
            }
            self._save_file()
        # 关键改动：不再同步阻塞等待 geocoding + forecast（实测 3.3s）。
        # 改为唤醒后台天气线程异步刷新，接口立即返回 loading 态，
        # 前端随后用 /api/weather 轮询到结果即可。
        self._weather_wake.set()
        return self.get_weather()


# ============================================================
# 多 Agent 协作语音包：sounds/ 目录热发现
# ============================================================

SOUND_CLIENTS = ("antigravity", "claude", "codex", "deepseek", "codebuddy", "doubao")
SOUND_ACTIONS = ("dispatch", "receive", "complete", "alert")
SOUND_EXTS = (".mp3", ".ogg", ".wav", ".m4a")
SOUND_CTYPES = {
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
}
# 素材常见叫法 -> 仪表事件名（素材原始文件是 done_N，落盘时已改成 complete_N）
SOUND_ALIAS = {"done": "complete", "finished": "complete", "waiting": "alert"}

_SOUND_README = """桌面仪表 · 多 Agent 协作语音包
================================================

目录结构
  sounds/<客户端>/<语言>/<动作>_<变体>.音频

客户端（6 个）
  antigravity / claude / codex / deepseek / codebuddy / doubao

语言（可省略这一层，直接放 sounds/<客户端>/ 下也认）
  zh 中文 / ja 日语

动作（只在这 4 个时机发声）
  dispatch  发出跨 Agent 派单    由 from_client 播报
  receive   收到任务开始执行     由 to_client 播报
  complete  任务完成进入待验收   由对应 Agent 播报（done_ 视为同义）
  alert     进入 waiting / error / stuck

格式：.mp3 .ogg .wav .m4a（推荐 mp3）

命名
  动作_变体.扩展名，例：complete_1.mp3 / alert-a.ogg
  前缀匹配即可，同一动作放多条会随机轮播。
  某个动作没放文件就是静默，不影响其它动作。

生效
  /api/sounds 每次实时扫描目录，放完文件刷新页面即可，
  不需要重启 server.py。
"""

_sound_cache = {"key": "", "data": None}
_sound_lock = threading.RLock()


def _sounds_ensure_dir():
    """确保 sounds/ 与 6 个客户端子目录存在；不存在时自动创建并写入 README。"""
    try:
        SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
        for c in SOUND_CLIENTS:
            (SOUNDS_DIR / c).mkdir(parents=True, exist_ok=True)
        readme = SOUNDS_DIR / "README.txt"
        if not readme.exists():
            readme.write_text(_SOUND_README, encoding="utf-8")
        return True
    except Exception as exc:
        log("创建 sounds 目录失败：%s" % exc, "WARN")
        return False


def _sound_action_of(stem):
    """按前缀判定文件属于哪个动作；返回动作名或 None。"""
    s = stem.strip().lower()
    for act in SOUND_ACTIONS:
        if s == act or s.startswith(act + "_") or s.startswith(act + "-"):
            return act
    for alias, act in SOUND_ALIAS.items():
        if s == alias or s.startswith(alias + "_") or s.startswith(alias + "-"):
            return act
    return None


def sound_scan():
    """扫描 sounds/，返回 {client: {lang: {action: [url, ...]}}} 及汇总信息。

    结果按目录 mtime 做轻量缓存，避免多个页面同时打开时反复读盘。
    """
    _sounds_ensure_dir()
    try:
        stamp = SOUNDS_DIR.stat().st_mtime if SOUNDS_DIR.is_dir() else 0.0
    except Exception:
        stamp = 0.0
    # prefs.json 的 mtime 也进缓存键：只改偏好不改音频文件时，前端要能立刻拿到新值
    try:
        pstamp = SOUNDS_PREFS_PATH.stat().st_mtime if SOUNDS_PREFS_PATH.exists() else 0.0
    except Exception:
        pstamp = 0.0
    key = "%.3f|%.3f" % (stamp, pstamp)
    with _sound_lock:
        if _sound_cache["data"] is not None and _sound_cache["key"] == key:
            return _sound_cache["data"]

    clients = {}
    total = 0
    langs_seen = set()
    if SOUNDS_DIR.is_dir():
        for client in SOUND_CLIENTS:
            cdir = SOUNDS_DIR / client
            if not cdir.is_dir():
                clients[client] = {}
                continue
            bucket = {}
            try:
                entries = list(cdir.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                try:
                    if entry.is_dir():
                        lang = entry.name.strip().lower()
                        if not re.match(r"^[a-z][a-z0-9_-]{0,7}$", lang):
                            continue
                        files = [f for f in entry.iterdir() if f.is_file()]
                        target_lang = lang
                    elif entry.is_file():
                        files = [entry]
                        target_lang = "*"   # 直接放在客户端目录下，视为不限语言
                    else:
                        continue
                except OSError:
                    continue
                for f in files:
                    ext = f.suffix.lower()
                    if ext not in SOUND_EXTS:
                        continue
                    act = _sound_action_of(f.stem)
                    if not act:
                        continue
                    sub = "" if target_lang == "*" else target_lang + "/"
                    url = "/sounds/%s/%s%s" % (client, sub, f.name)
                    slot = bucket.setdefault(target_lang, {})
                    slot.setdefault(act, []).append(url)
                    langs_seen.add(target_lang)
                    total += 1
            # 排序保证随机轮播的顺序稳定、便于调试
            for lang, actions in bucket.items():
                for act in actions:
                    actions[act].sort()
            clients[client] = bucket

    data = {
        "ok": True,
        "dir": str(SOUNDS_DIR),
        "actions": list(SOUND_ACTIONS),
        "langs": sorted(langs_seen - {"*"}),
        "clients": clients,
        "total": total,
        # 契约 §5：前端 VoiceAgents 优先按 [client][lang][action] 取指定文件，
        # 没有偏好才回落到随机轮播。这里把 prefs 一并带回，省一次请求。
        "prefs": _sounds_prefs_load(),
    }
    with _sound_lock:
        _sound_cache["key"] = key
        _sound_cache["data"] = data
    return data


# ============================================================
# 设置中心 / Agent 目录 / 立绘语音：公共校验与读写辅助
# ============================================================

def _err(msg, code=400):
    """契约 §1：失败统一 {ok:false, error:<中文可读原因>} + 4xx。"""
    return {"ok": False, "error": str(msg)}, code


def _safe_child_of(root, *parts):
    """把 parts 拼到 root 下并做目录越界校验。

    返回 (Path, None) 或 (None, 中文错误)。resolve() 之后必须仍在 root 内，
    这样 `../`、绝对路径、盘符拼接都绕不出去。
    """
    try:
        root_p = Path(root).resolve()
        target = root_p.joinpath(*[str(p) for p in parts]).resolve()
        if target != root_p and root_p not in target.parents:
            return None, "路径越界：目标不在 %s 内" % root_p.name
        return target, None
    except Exception as exc:
        return None, "路径校验失败：%s" % exc


def _decode_upload_b64(data_b64):
    """base64 -> bytes。返回 (bytes, 错误)。接受标准与 URL-safe 两种字母表。"""
    if not isinstance(data_b64, str) or not data_b64.strip():
        return None, "data_b64 不能为空"
    s = data_b64.strip()
    if s.startswith("data:") and "," in s:   # 容错 data URI 前缀
        s = s.split(",", 1)[1]
    s = "".join(s.split())
    try:
        raw = base64.b64decode(s, validate=False)
    except Exception:
        return None, "data_b64 不是合法的 base64"
    if not raw:
        return None, "解码后内容为空"
    if len(raw) > UPLOAD_MAX_BYTES:
        return None, "文件超过 %.0f MB 上限" % (UPLOAD_MAX_BYTES / 1048576)
    return raw, None


def _dir_total_bytes(folder, cap=None):
    """目录总字节数。超过 cap 时提前返回（大目录不必全量累加）。"""
    total = 0
    try:
        root = Path(folder)
        if not root.is_dir():
            return 0
        for entry in root.rglob("*"):
            try:
                if entry.is_file():
                    total += entry.stat().st_size
                    if cap is not None and total > cap:
                        return total
            except OSError:
                continue
    except Exception:
        pass
    return total


def _load_avatar_manifest():
    try:
        raw = json.loads(AVATAR_MANIFEST_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and isinstance(raw.get("characters"), dict):
            return raw
    except Exception as exc:
        if AVATAR_MANIFEST_PATH.exists():
            log("avatars/manifest.json 读取失败：%s" % exc, "WARN")
    return {"version": 1, "characters": {}}


def _save_avatar_manifest(data):
    return _save_json_atomic(AVATAR_MANIFEST_PATH, data)


# ============================================================
# Agent 目录（契约 §4）
# ============================================================

# 前端 portrait.html 的品牌表（BRAND @2377 一带）里已有的图标与配色，
# 内置项直接沿用，保证 /api/agents/catalog 出来的东西前端拿来即可渲染。
_AGENT_BRAND_HINTS = {
    "claude":      ("Claude",    "#e88c5a", "claude.png"),
    "antigravity": ("AGY",       "#5cb8ff", "antigravity.png"),
    "codex":       ("Codex",     "#50c896", "codex.png"),
    "deepseek":    ("DSH",       "#8b92ff", "deepseek.png"),
    "doubao":      ("豆包",       "#45c7d4", "doubao.png"),
    "codebuddy":   ("CB",        "#60a5fa", "codebuddy.png"),
    "custom":      ("脚本",       "#f2a644", ""),
    "cursor":      ("Cursor",    "#7cc4fa", "cursor.png"),
    "trae":        ("TRAE",      "#5eead4", "trae.png"),
    "trae_cn":     ("TRAE CN",   "#2dd4bf", "trae.png"),
    "workbuddy":   ("WB",        "#f472b6", "workbuddy.png"),
    "zcode":       ("ZCode",     "#a78bfa", "zcode.png"),
    "qoder":       ("Qoder",     "#38bdf8", "qoder-dark.png"),
    "qoder_cn":    ("Qoder CN",  "#38bdf8", "qoder-dark.png"),
    "kimi":        ("Kimi",      "#60a5fa", "kimi.png"),
    "pi":          ("Pi",        "#fb923c", "pi.png"),
    "opencode":    ("OC",        "#34d399", "opencode-dark.png"),
    "copilot":     ("Copilot",   "#7cc4fa", "copilot.png"),
    "cline":       ("Cline",     "#5eead4", "cline.png"),
    "droid":       ("Droid",     "#909cab", ""),
    "goose":       ("Goose",     "#909cab", ""),
    "hermes":      ("Hermes",    "#909cab", ""),
    "devin":       ("Devin",     "#909cab", ""),
    "qwen":        ("Qwen",      "#8b92ff", "qwen.png"),
    "openclaw":    ("Claw",      "#e65f55", "openclaw.png"),
}

# Agent 目录上限（含内置），超出时 POST 拒绝
AGENT_CATALOG_LIMIT = 50


def _agent_sound_ready(aid):
    """sounds/<id>/ 下至少有一个音频文件（含一层语言子目录）。"""
    try:
        root = SOUNDS_DIR / aid
        if not root.is_dir():
            return False
        for entry in root.iterdir():
            if entry.is_file() and entry.suffix.lower() in SOUND_EXTS:
                return True
            if entry.is_dir():
                for f in entry.iterdir():
                    if f.is_file() and f.suffix.lower() in SOUND_EXTS:
                        return True
    except Exception:
        return False
    return False


def _agent_available_builtin(aid, spec):
    """内置项可用性判定：复用 McpManager._is_available() 并补全扩展客户端探测。

    单个客户端的探测异常只让该项 available=false，绝不整体 500。
    """
    if aid == "custom":
        return False
    try:
        mgr = Handler.mcp_mgr
        if mgr is not None:
            mspec = mgr._find_spec(aid)
            if mspec is not None:
                return bool(mgr._is_available(mspec))
        return bool(detect_extra_client_available(aid))
    except Exception:
        return False


def _agent_mcp_installed(aid):
    """检查指定客户端是否已接入 desktop-dashboard MCP。"""
    try:
        mgr = Handler.mcp_mgr
        if mgr is None:
            return False
        mspec = mgr._find_spec(aid)
        if mspec is None:
            return False
        return bool(mgr._is_installed(mspec))
    except Exception:
        return False


def _agent_discover_files(paths):
    """自定义项可用性判定：discover.paths 至少匹配到一个文件（只做 stat）。"""
    for raw in (paths or [])[:8]:
        s = str(raw or "").strip()
        if not s:
            continue
        if s == "~" or s.startswith(("~/", "~\\")):
            s = str(Path.home()) + s[1:]
        try:
            if any(ch in s for ch in "*?["):
                for hit in globmod.iglob(s, recursive=True):
                    if Path(hit).is_file():
                        return True
            else:
                p = Path(s)
                if p.is_file():
                    return True
                if p.is_dir():
                    with os.scandir(p) as it:
                        for e in it:
                            try:
                                if e.is_file():
                                    return True
                            except OSError:
                                continue
        except Exception:
            continue
    return False


def _agent_cli_dispatch_builtin(aid, ch):
    """内置 Agent 的 CLI 派单能力：以后端 CliRunnerAdapter 支持且本机可探测到 CLI 为真相源。"""
    try:
        from agent_bus import CliRunnerAdapter, _find_cli_exe
        if aid in CliRunnerAdapter.SUPPORTED:
            return bool(_find_cli_exe(aid))
        return False
    except Exception:
        return bool(ch.get("cli_dispatch", False))


def build_agent_catalog():
    """合并内置 14 项 + ui_state.json.agents.custom，返回契约 §4 的目录结构。

    单项探测异常必须隔离：该项 available=false，其余照常返回。
    """
    from agent_bus import CLIENT_SPECS as _SPECS

    store = Handler.ui_state
    ag_snap = {}
    try:
        ag_snap = Handler.agents.get() or {}
    except Exception:
        ag_snap = {}
    sessions = ag_snap.get("agents") or []

    # session_count：当前快照里 source == id 的条数（一次遍历，避免 O(n²)）
    counts = {}
    for s in sessions:
        src = s.get("source")
        if src:
            counts[src] = counts.get(src, 0) + 1

    manifest = _load_avatar_manifest()
    chars = manifest.get("characters") or {}

    custom_defs = []
    try:
        custom_defs = store.custom_agents() if store is not None else []
    except Exception:
        custom_defs = []

    visible_map = {}
    try:
        visible_map = store.visible_agents() if store is not None else {}
    except Exception:
        visible_map = {}

    orbit_map = {}
    try:
        orbit_map = store.orbit_agents() if store is not None else {}
    except Exception:
        orbit_map = {}

    out = []
    seen = set()
    for aid, spec in _SPECS.items():
        if aid in seen:
            continue
        seen.add(aid)
        try:
            short, color, icon = _AGENT_BRAND_HINTS.get(
                aid, (str(spec.get("short") or aid)[:8], "#909cab", "")
            )
            ch = chars.get(aid) if isinstance(chars.get(aid), dict) else {}
            _avail = _agent_available_builtin(aid, spec)
            _mcp_inst = _agent_mcp_installed(aid)
            _cnt = counts.get(aid, 0)
            out.append({
                "id": aid,
                "label": str(spec.get("label") or aid),
                "short": str(spec.get("short") or short),
                "color": color,
                "icon": icon,
                "tier": str(spec.get("tier") or "reserved"),
                "origin": "builtin",
                "available": _avail,
                "mcp_installed": _mcp_inst,
                "session_count": _cnt,
                # 看板显示开关：显式设置优先，否则按「装了 / 有会话」默认显示
                "visible": bool(visible_map[aid]) if aid in visible_map else bool(_avail or _cnt),
                # 星轨显示开关：显式设置优先，否则默认显示已安装/已接 MCP/有会话（排除闲置 custom）
                "orbit_visible": bool(orbit_map[aid]) if aid in orbit_map else (
                    bool(_cnt) if aid == "custom" else bool(_avail or _mcp_inst or _cnt)
                ),
                "avatar": str(ch.get("avatar") or ""),
                "voice_ready": _agent_sound_ready(aid),
                "cli_dispatch": _agent_cli_dispatch_builtin(aid, ch),
                "discover": None,
            })
        except Exception as exc:
            log("Agent 目录项 %s 探测失败（已隔离）：%s" % (aid, exc), "WARN")
            out.append({
                "id": aid, "label": aid, "short": aid[:8], "color": "#909cab",
                "icon": "", "tier": "reserved", "origin": "builtin",
                "available": False, "mcp_installed": False, "session_count": 0,
                "visible": bool(visible_map.get(aid, False)),
                "orbit_visible": bool(orbit_map.get(aid, False)),
                "avatar": "",
                "voice_ready": False, "cli_dispatch": False, "discover": None,
            })

    for adef in custom_defs:
        aid = str(adef.get("id") or "")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        try:
            ch = chars.get(aid) if isinstance(chars.get(aid), dict) else {}
            disc = adef.get("discover") or {}
            _avail2 = bool(_agent_discover_files(disc.get("paths")))
            _cnt2 = counts.get(aid, 0)
            out.append({
                "id": aid,
                "label": str(adef.get("label") or aid),
                "short": str(adef.get("short") or aid[:6]),
                "color": str(adef.get("color") or "#7cc4fa"),
                "icon": str(adef.get("icon") or ""),
                "tier": "custom",
                "origin": "custom",
                "available": _avail2,
                "mcp_installed": False,
                "session_count": _cnt2,
                # 自定义 Agent 默认显示（用户主动加的，就是要看）
                "visible": bool(visible_map[aid]) if aid in visible_map else True,
                "orbit_visible": bool(orbit_map[aid]) if aid in orbit_map else True,
                "avatar": str(ch.get("avatar") or adef.get("avatar") or ""),
                "voice_ready": _agent_sound_ready(aid),
                "cli_dispatch": bool(adef.get("cli_dispatch", False)),
                "discover": {
                    "kind": disc.get("kind", "none"),
                    "paths": list(disc.get("paths") or []),
                    "fields": dict(disc.get("fields") or {}),
                },
            })
        except Exception as exc:
            log("自定义 Agent %s 探测失败（已隔离）：%s" % (aid, exc), "WARN")
            out.append({
                "id": aid, "label": aid, "short": aid[:6], "color": "#7cc4fa",
                "icon": "", "tier": "custom", "origin": "custom",
                "available": False, "mcp_installed": False, "session_count": 0,
                "visible": bool(visible_map.get(aid, True)),
                "orbit_visible": bool(orbit_map.get(aid, True)),
                "avatar": "",
                "voice_ready": False, "cli_dispatch": False,
                "discover": adef.get("discover") or {},
            })

    return {
        "ok": True,
        "scanned_at": round(time.time(), 3),
        "agents": out[:AGENT_CATALOG_LIMIT],
    }


def scan_agent_candidates():
    """扫本机尚未在 CLIENT_SPECS 与 custom_agents 中的常见第三方 AI 工具。

    只做路径 stat / which / 扩展目录枚举，不读大文件，避免重复扫已内置的客户端。
    """
    from agent_bus import CLIENT_SPECS as _SPECS
    from mcp_manager import _dir_has_files, _find_cli, _has_vscode_extension

    known = set(_SPECS)
    try:
        store = Handler.ui_state
        if store is not None:
            known.update(a.get("id") for a in store.custom_agents())
    except Exception:
        pass

    home = Path.home()
    appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
    localappdata = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    home_str = str(home)

    def _pretty(p):
        s = str(p)
        return ("~" + s[len(home_str):]) if s.lower().startswith(home_str.lower()) else s

    third_party = [
        {
            "id": "windsurf",
            "label": "Windsurf",
            "dirs": [home / ".codeium" / "windsurf"],
            "files": [localappdata / "Programs" / "Windsurf" / "Windsurf.exe"],
            "cli": "windsurf",
        },
        {
            "id": "aider",
            "label": "Aider",
            "dirs": [],
            "files": [home / ".aider.conf.yml"],
            "cli": "aider",
        },
        {
            "id": "continue",
            "label": "Continue",
            "dirs": [home / ".continue"],
            "files": [],
            "ext": "continue.continue",
        },
        {
            "id": "roo_code",
            "label": "Roo Code",
            "dirs": [],
            "files": [],
            "ext": "rooveterinaryinc.roo-cline",
        },
        {
            "id": "zed",
            "label": "Zed",
            "dirs": [appdata / "Zed"],
            "files": [],
            "cli": "zed",
        },
        {
            "id": "augment",
            "label": "Augment",
            "dirs": [home / ".augment"],
            "files": [],
            "ext": "augment.vscode-augment",
        },
    ]

    candidates = []
    for item in third_party:
        cid = item["id"]
        if cid in known:
            continue
        hits = []
        reasons = []
        try:
            for d in item.get("dirs") or []:
                if _dir_has_files(d):
                    ps = _pretty(d)
                    hits.append(ps)
                    if not reasons:
                        reasons.append("发现目录 %s" % ps)
            for f in item.get("files") or []:
                if Path(f).is_file():
                    ps = _pretty(f)
                    hits.append(ps)
                    if not reasons:
                        reasons.append("发现程序/配置 %s" % ps)
            cli = item.get("cli")
            if cli:
                found = _find_cli(cli)
                if found:
                    ps = _pretty(found)
                    hits.append(ps)
                    if not reasons:
                        reasons.append("发现 CLI %s" % cli)
            ext = item.get("ext")
            if ext and _has_vscode_extension(ext):
                ext_dir = _pretty(home / ".vscode" / "extensions")
                hits.append(ext_dir)
                if not reasons:
                    reasons.append("发现编辑器扩展 %s" % ext)
        except OSError:
            continue
        if hits:
            candidates.append({
                "id": cid,
                "label": item["label"],
                "reason": reasons[0] if reasons else ("发现 " + hits[0]),
                "paths": hits[:8],
            })
    return {"ok": True, "candidates": candidates}


# ============================================================
# HTTP 服务
# ============================================================

# ============================================================
# 设置中心：GET /api/settings 载荷（契约 §2）
# ============================================================

def settings_runtime(cfg, idle_before=None):
    """运行时信息块。只读，不产生任何副作用。

    idle_before：调用方在登记本次请求【之前】测到的空闲秒数。
    不传时现测（供内部复用），HTTP 路径必须传，否则永远是 0。
    """
    idle = Handler.idle_state
    if idle_before is None:
        idle_sec = idle.idle_seconds() if idle is not None else 0.0
    else:
        idle_sec = idle_before
    return {
        "pid": os.getpid(),
        "port": int(Handler.boot_port or cfg.get("port") or 0),
        "started_at": round(Handler.started_at or 0.0, 1),
        "uptime_sec": int(max(0.0, time.time() - (Handler.started_at or time.time()))),
        "python": platform.python_version(),
        "base_dir": str(BASE_DIR),
        "config_path": str(CONFIG_PATH),
        "log_path": str(LOG_PATH),
        "data_path": str(DATA_PATH),
        "ui_state_path": str(UI_STATE_PATH),
        "host_state_path": str(HOST_STATE_PATH),
        "idle_seconds": round(idle_sec, 1),
        "idle_mode": bool(idle_sec > IDLE_AFTER_SEC) if idle is not None and idle.enabled() else False,
    }


def settings_payload(cfg, idle_before=None):
    """GET /api/settings 的完整返回（配置 + 运行时）。"""
    return {
        "ok": True,
        "config": {
            "host": cfg.get("host"),
            "port": cfg.get("port"),
            "open_browser": bool(cfg.get("open_browser")),
            "hw_interval": cfg.get("hw_interval"),
            "agent_interval": cfg.get("agent_interval"),
            "proc_interval": cfg.get("proc_interval"),
            "sensor_interval": cfg.get("sensor_interval"),
            "disk_interval": cfg.get("disk_interval"),
            "top_processes": cfg.get("top_processes"),
            "thresholds": dict(cfg.get("thresholds") or {}),
            "paths": dict(cfg.get("paths") or {}),
            "messaging": dict(Handler.bus.mcfg) if Handler.bus is not None else dict(cfg.get("messaging") or {}),
            "cards": list(cfg.get("cards") or []),
        },
        "runtime": settings_runtime(cfg, idle_before),
        "needs_restart": [],
    }


def apply_settings_patch(cfg, payload):
    """POST /api/settings：白名单 + 夹取 + 原子落盘 + 热生效。"""
    patch = payload.get("patch")
    if not isinstance(patch, dict):
        return _err("缺少 patch 对象")

    applied, needs_restart, rejected = save_config_patch(cfg, patch)

    # 契约 §2 第 1 条：未知键进 rejected 数组并整体返回 400
    if rejected:
        body = {
            "ok": False,
            "error": "存在不被接受的配置项：%s" % ", ".join(rejected[:8]),
            "applied": applied,
            "needs_restart": needs_restart,
            "rejected": rejected,
        }
        if applied:
            body["config"] = settings_payload(cfg)["config"]
        return body, 400

    # ---------- 热生效 ----------
    idle = Handler.idle_state
    # 契约 §2 第 4 条：hw_interval 变更后立刻唤醒 SSE 等待线程。
    # 采集循环每轮重读 cfg（loop_hw/loop_agents/_proc_loop），无需重启。
    if "hw_interval" in applied:
        try:
            with Handler.hw.lock:
                Handler.hw.cond.notify_all()
        except Exception:
            pass
    if idle is not None:
        idle.touch(activity=False)   # 让下一轮采集立刻按新间隔跑一次
    # messaging 变更要让 AgentBus 重新合并一次配置，否则要等重启才认
    if Handler.bus is not None and any(a.startswith("messaging") for a in applied):
        try:
            Handler.bus.mcfg = Handler.bus._load_mcfg(cfg)
            Handler.bus.adapters = build_adapter_registry(Handler.bus.base_dir, Handler.bus.mcfg)
        except Exception as exc:
            log("messaging 配置热生效失败：%s" % exc, "WARN")
        if Handler.orca_observer is not None:
            try:
                Handler.orca_observer.update_config(cfg)
            except Exception as exc:
                log("orca_observer 配置热生效失败：%s" % exc, "WARN")

    return {
        "ok": True,
        "applied": applied,
        "needs_restart": needs_restart,
        "rejected": [],
        "config": settings_payload(cfg)["config"],
    }, 200


# ============================================================
# Agent 定义增删改（契约 §4 POST /api/agents/defs）
# ============================================================

def _validate_agent_def(raw):
    """校验 add/update 的 def。返回 (规范化的 def, 错误)。"""
    from agent_bus import CLIENT_SPECS as _SPECS

    if not isinstance(raw, dict):
        return None, "缺少 def 对象"
    # 用原始值校验再小写：否则 "BAD_ID" 会被 lower() 洗成合法 id 悄悄入库
    aid_raw = str(raw.get("id") or "").strip()
    if not CLIENT_ID_RE.match(aid_raw):
        return None, "id 需匹配 ^[a-z][a-z0-9_-]{1,23}$（2~24 位，小写字母开头）"
    aid = aid_raw
    if aid in _SPECS:
        return None, "id `%s` 与内置 Agent 冲突，请换一个名字" % aid

    disc = raw.get("discover")
    if disc is not None and not isinstance(disc, dict):
        return None, "discover 必须是对象"
    disc = disc or {}
    kind = str(disc.get("kind") or "none").strip().lower()
    if kind not in ("jsonl", "mtime", "none"):
        return None, "discover.kind 只接受 jsonl / mtime / none"
    paths = disc.get("paths") or []
    if not isinstance(paths, list):
        return None, "discover.paths 必须是数组"
    clean_paths = []
    for p in paths[:8]:
        s = str(p or "").strip()
        if s:
            clean_paths.append(s[:512])
    if len(paths) > 8:
        return None, "discover.paths 最多 8 条"
    fields = disc.get("fields") or {}
    if not isinstance(fields, dict):
        return None, "discover.fields 必须是对象"

    color = str(raw.get("color") or "#7cc4fa").strip()
    if not HEX_COLOR_RE.match(color):
        return None, "color 必须是 #rrggbb"

    item = _norm_agent_def({
        "id": aid,
        "label": raw.get("label") or aid,
        "short": raw.get("short") or aid[:6],
        "color": color,
        "icon": raw.get("icon") or "",
        "cli_dispatch": bool(raw.get("cli_dispatch")),
        "avatar": raw.get("avatar") or "",
        "voice_dir": raw.get("voice_dir") or "",
        "discover": {"kind": kind, "paths": clean_paths, "fields": fields},
    })
    return item, None


def apply_agent_defs(payload):
    """add / update / remove。返回 (body, status)。"""
    from agent_bus import CLIENT_SPECS as _SPECS

    store = Handler.ui_state
    if store is None:
        return _err("布局存储未初始化", 500)

    action = str(payload.get("action") or "").strip().lower()
    if action not in ("add", "update", "remove"):
        return _err("action 只接受 add / update / remove")

    cur = store.custom_agents()
    by_id = {a["id"]: i for i, a in enumerate(cur)}

    if action == "remove":
        aid = str(payload.get("id") or "").strip().lower()
        if aid in _SPECS:
            return _err("内置 Agent 不可删除")
        if aid not in by_id:
            return _err("未找到自定义 Agent：%s" % aid, 404)
        cur.pop(by_id[aid])
        rev, saved = store.set_custom_agents(cur)
        if rev is None:
            return _err("ui_state.json 写入失败", 500)
        # 契约 §4：素材不自动删除，只在响应里提示
        notes = []
        if (SOUNDS_DIR / aid).is_dir():
            notes.append("sounds/%s/ 仍保留" % aid)
        if aid in (_load_avatar_manifest().get("characters") or {}):
            notes.append("avatars/manifest.json 里该条目仍保留")
        body = {"ok": True, "revision": rev, "catalog": build_agent_catalog()}
        if notes:
            body["note"] = "未自动删除用户素材：" + "；".join(notes)
        return body, 200

    item, err = _validate_agent_def(payload.get("def"))
    if err:
        return _err(err)

    if action == "add":
        if item["id"] in by_id:
            return _err("自定义 Agent `%s` 已存在，请改用 update" % item["id"])
        if len(cur) + len(_SPECS) >= AGENT_CATALOG_LIMIT:
            return _err("Agent 目录已达上限 %d 个" % AGENT_CATALOG_LIMIT)
        cur.append(item)
    else:  # update
        if item["id"] not in by_id:
            return _err("未找到自定义 Agent：%s" % item["id"], 404)
        cur[by_id[item["id"]]] = item

    rev, saved = store.set_custom_agents(cur)
    if rev is None:
        return _err("ui_state.json 写入失败", 500)

    # 定义变了要立刻重扫一次，前端拿 catalog 时 session_count 才是新的
    try:
        Handler.agents.scan()
    except Exception:
        pass
    return {"ok": True, "revision": rev, "catalog": build_agent_catalog()}, 200


# ============================================================
# 立绘（avatars）与语音（sounds）—— 契约 §5
# ============================================================

AVATAR_BUBBLE_KEYS = ("working", "thinking", "waiting", "review", "stuck", "error", "idle")
_AVATAR_EDITABLE = ("name", "role", "accent", "pos", "zoom", "cli_dispatch",
                    "is_primary", "bubbles")


def _is_custom_agent_id(aid):
    """判断 id 是否来自自定义 Agent（决定 manifest 能否为它新建条目）。"""
    try:
        store = Handler.ui_state
        if store is None:
            return False
        return any(a.get("id") == aid for a in store.custom_agents())
    except Exception:
        return False


def apply_avatar_manifest(payload):
    """POST /api/avatars/manifest：只改白名单字段，其余保持原值。"""
    aid = str(payload.get("id") or "").strip()
    if not aid:
        return _err("缺少 id")
    fields = payload.get("fields")
    if not isinstance(fields, dict) or not fields:
        return _err("缺少 fields 对象")

    unknown = [k for k in fields if k not in _AVATAR_EDITABLE]
    if unknown:
        return _err("不支持修改的字段：%s" % ", ".join(unknown[:6]))

    manifest = _load_avatar_manifest()
    chars = manifest.setdefault("characters", {})
    existing = chars.get(aid)

    if not isinstance(existing, dict):
        # 契约 §5：不在 manifest 里 → 自定义 Agent 新建条目，否则 400
        if not _is_custom_agent_id(aid):
            return _err("manifest 中不存在角色 `%s`，且它不是自定义 Agent" % aid, 400)
        existing = {
            "id": aid,
            "name": aid,
            "role": "",
            "accent": "#7cc4fa",
            "avatar": "",
            "pos": "50% 10%",
            "zoom": 1.25,
            "cli_dispatch": False,
            "bubbles": {k: "" for k in AVATAR_BUBBLE_KEYS},
        }

    char = dict(existing)

    if "name" in fields:
        char["name"] = clean_text(fields.get("name"), 40) or char.get("name") or aid
    if "role" in fields:
        char["role"] = clean_text(fields.get("role"), 40)
    if "accent" in fields:
        accent = str(fields.get("accent") or "").strip()
        if not HEX_COLOR_RE.match(accent):
            return _err("accent 必须是 #rrggbb")
        char["accent"] = accent.lower()
    if "pos" in fields:
        pos = str(fields.get("pos") or "").strip()
        # 只接受 "x% y%" 形式：直接拼进 inline style，必须挡住任意 CSS 注入
        if pos and not re.match(r"^\d{1,3}%\s+\d{1,3}%$", pos):
            return _err("pos 需形如 '50% 6%'")
        char["pos"] = pos
    if "zoom" in fields:
        z = _clamp(fields.get("zoom"), 0.5, 3.0)
        if z is None:
            return _err("zoom 必须是数字")
        char["zoom"] = round(z, 2)
    if "cli_dispatch" in fields:
        char["cli_dispatch"] = bool(fields.get("cli_dispatch"))
    if "is_primary" in fields:
        # 主控全局唯一：设为 True 时把其他角色的标记清掉，避免出现两个"主控"
        primary = bool(fields.get("is_primary"))
        char["is_primary"] = primary
        if primary:
            for other_id, other in chars.items():
                if other_id != aid and isinstance(other, dict) and other.get("is_primary"):
                    other["is_primary"] = False
    if "bubbles" in fields:
        bub = fields.get("bubbles")
        if not isinstance(bub, dict):
            return _err("bubbles 必须是对象")
        merged = dict(char.get("bubbles") or {})
        for k, v in bub.items():
            if k not in AVATAR_BUBBLE_KEYS:
                return _err("bubbles 只接受 %s" % "/".join(AVATAR_BUBBLE_KEYS))
            merged[k] = clean_text(v, 60)
        char["bubbles"] = merged

    char["id"] = aid
    chars[aid] = char
    if not _save_avatar_manifest(manifest):
        return _err("manifest.json 写入失败", 500)

    store = Handler.ui_state
    if store is not None:
        store.bump("avatars")
    return {"ok": True, "character": dict(char)}, 200


def _new_character_entry(aid):
    """为一个还没有 manifest 条目的 Agent 造默认角色条目。

    内置与自定义 Agent 都适用：取内置品牌提示 / 自定义定义里的
    label 与 color，缺失时退回 id 与默认蓝。气泡文案留空，
    由前端用 neutral 兜底。
    """
    label = aid
    color = "#7cc4fa"
    short = aid[:8]

    try:
        from agent_bus import CLIENT_SPECS as _SPECS
        spec = _SPECS.get(aid)
        if isinstance(spec, dict):
            label = str(spec.get("label") or aid)
            short = str(spec.get("short") or aid)[:8]
            hint = _AGENT_BRAND_HINTS.get(aid)
            if isinstance(hint, (tuple, list)) and len(hint) >= 2 and hint[1]:
                color = str(hint[1])
    except Exception:
        pass

    # 自定义 Agent 用用户填的 label / color
    try:
        store = Handler.ui_state
        if store is not None:
            for a in store.custom_agents():
                if a.get("id") == aid:
                    label = str(a.get("label") or label)
                    short = str(a.get("short") or short)[:8]
                    color = str(a.get("color") or color)
                    break
    except Exception:
        pass

    return {
        "id": aid,
        "name": label,
        "role": "",
        "accent": color,
        "avatar": "",
        "pos": "50% 10%",
        "zoom": 1.25,
        "cli_dispatch": False,
        "bubbles": {k: "" for k in AVATAR_BUBBLE_KEYS},
    }


def apply_avatar_upload(payload):
    """POST /api/avatars/upload：base64 JSON 上传（不引入 multipart）。"""
    aid = str(payload.get("id") or "").strip()
    if not aid:
        return _err("缺少 id")
    fname = str(payload.get("filename") or "").strip()
    if not AVATAR_NAME_RE.match(fname):
        return _err("filename 需匹配 ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    ext = Path(fname).suffix.lower()
    if ext not in AVATAR_EXTS:
        return _err("扩展名只接受 %s" % " / ".join(AVATAR_EXTS))

    raw, derr = _decode_upload_b64(payload.get("data_b64"))
    if derr:
        return _err(derr)

    # 累计用量检查：超过 200 MB 直接拒绝并提示清理
    try:
        AVATARS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return _err("avatars 目录不可写：%s" % exc, 500)
    total = _dir_total_bytes(AVATARS_DIR, cap=AVATARS_MAX_TOTAL_BYTES)
    if total > AVATARS_MAX_TOTAL_BYTES:
        return _err("avatars/ 已占用 %.0f MB，超过 %d MB 上限，请先清理不用的立绘"
                    % (total / 1048576, AVATARS_MAX_TOTAL_BYTES // 1048576))

    target, terr = _safe_child_of(AVATARS_DIR, fname)
    if terr:
        return _err(terr)
    if target.name in ("manifest.json",):
        return _err("不能覆盖 manifest.json")

    tmp = target.with_name(target.name + ".upload")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, target)
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        return _err("写入失败：%s" % exc, 500)

    # 写入后自动把 manifest.characters[id].avatar 指向该文件
    manifest = _load_avatar_manifest()
    chars = manifest.setdefault("characters", {})
    ch = chars.get(aid) if isinstance(chars.get(aid), dict) else None
    if ch is None:
        # 条目缺失时按该 Agent 的默认设定新建一条。
        # 内置 Agent 同样要建 —— 早期只有自定义 Agent 才建，导致 12 个内置项
        # （cursor / trae / qoder / pi / copilot 等）上传后文件写进了 avatars/
        # 但 manifest 从不更新，界面读不到，表现为「上传没反应」。
        ch = _new_character_entry(aid)
    if ch is not None:
        ch["avatar"] = fname
        chars[aid] = ch
        _save_avatar_manifest(manifest)

    store = Handler.ui_state
    if store is not None:
        store.bump("avatars")
    return {"ok": True, "avatar": fname, "url": "/avatars/" + fname,
            "size": len(raw), "used_bytes": total + len(raw)}, 200


def _sounds_prefs_load():
    try:
        if SOUNDS_PREFS_PATH.exists():
            raw = json.loads(SOUNDS_PREFS_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                return raw
    except Exception as exc:
        log("sounds/prefs.json 读取失败（使用空偏好）：%s" % exc, "WARN")
    return {}


def _sounds_prefs_save(prefs):
    return _save_json_atomic(SOUNDS_PREFS_PATH, prefs)


def apply_sound_upload(payload):
    """POST /api/sounds/upload：落 sounds/<client>/<lang>/<filename>。"""
    # 先拿原始值做正则校验，再小写归一：否则 "BAD" 会被 lower() 洗成合法 id，
    # 让大小写不合规的输入悄悄写进 sounds/ 目录。
    client_raw = str(payload.get("client") or "").strip()
    lang_raw = str(payload.get("lang") or "").strip()
    client = client_raw.lower()
    lang = lang_raw.lower()
    action = str(payload.get("action") or "").strip().lower()
    fname = str(payload.get("filename") or "").strip()

    if not CLIENT_ID_RE.match(client_raw):
        return _err("client 需匹配 ^[a-z][a-z0-9_-]{1,23}$（小写字母开头，2~24 位）")
    if not LANG_ID_RE.match(lang_raw):
        return _err("lang 需匹配 ^[a-z][a-z0-9_-]{0,7}$（小写字母开头，1~8 位）")
    if action not in SOUND_ACTIONS:
        return _err("action 只接受 %s" % " / ".join(SOUND_ACTIONS))
    if not AVATAR_NAME_RE.match(fname):
        return _err("filename 需匹配 ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    ext = Path(fname).suffix.lower()
    if ext not in SOUND_EXTS:
        return _err("扩展名只接受 %s" % " / ".join(SOUND_EXTS))
    if _sound_action_of(Path(fname).stem) != action:
        return _err("文件名需以 action 开头（如 %s_1%s）" % (action, ext))

    raw, derr = _decode_upload_b64(payload.get("data_b64"))
    if derr:
        return _err(derr)

    target, terr = _safe_child_of(SOUNDS_DIR, client, lang, fname)
    if terr:
        return _err(terr)

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".upload")
        tmp.write_bytes(raw)
        os.replace(tmp, target)
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        return _err("写入失败：%s" % exc, 500)

    _sound_cache["key"] = ""     # 让 sound_scan 下次重扫
    _sound_cache["data"] = None
    data = sound_scan()
    store = Handler.ui_state
    if store is not None:
        store.bump("sounds")
    return {"ok": True, "url": "/sounds/%s/%s/%s" % (client, lang, fname),
            "total": int(data.get("total") or 0)}, 200


def apply_sound_prefs(payload):
    """POST /api/sounds/prefs：设置或清除某个槽位的首选文件。"""
    client_raw = str(payload.get("client") or "").strip()
    lang_raw = str(payload.get("lang") or "").strip()
    client = client_raw.lower()
    lang = lang_raw.lower()
    action = str(payload.get("action") or "").strip().lower()
    fname = str(payload.get("filename") or "").strip()

    if not CLIENT_ID_RE.match(client_raw):
        return _err("client 需匹配 ^[a-z][a-z0-9_-]{1,23}$（小写字母开头，2~24 位）")
    if not LANG_ID_RE.match(lang_raw):
        return _err("lang 需匹配 ^[a-z][a-z0-9_-]{0,7}$（小写字母开头，1~8 位）")
    if action not in SOUND_ACTIONS:
        return _err("action 只接受 %s" % " / ".join(SOUND_ACTIONS))

    prefs = _sounds_prefs_load()
    slot = prefs.setdefault(client, {}).setdefault(lang, {})

    if not fname:
        # 空字符串 → 清除该槽位偏好（回到随机轮播）
        slot.pop(action, None)
        if not slot:
            prefs.get(client, {}).pop(lang, None)
        if not prefs.get(client):
            prefs.pop(client, None)
    else:
        if not AVATAR_NAME_RE.match(fname):
            return _err("filename 需匹配 ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
        target, terr = _safe_child_of(SOUNDS_DIR, client, lang, fname)
        if terr:
            return _err(terr)
        if not target.is_file():
            return _err("文件不存在：sounds/%s/%s/%s" % (client, lang, fname), 404)
        slot[action] = fname

    if not _sounds_prefs_save(prefs):
        return _err("prefs.json 写入失败", 500)
    store = Handler.ui_state
    if store is not None:
        store.bump("sounds")
    return {"ok": True, "prefs": prefs}, 200


def apply_sound_delete(payload):
    """POST /api/sounds/delete：删除 sounds/ 下的单个文件并清理偏好引用。"""
    raw_path = str(payload.get("path") or "").strip()
    if not raw_path.startswith("/sounds/"):
        return _err("path 必须以 /sounds/ 开头")

    rel = raw_path[len("/sounds/"):]
    parts = [p for p in rel.split("/") if p]
    # 合法形态是 <client>/<lang>/<file> 三段；少于 2 段或超过 3 段都拒绝
    if not parts or len(parts) > 3 or len(parts) < 2:
        return _err("path 需形如 /sounds/<client>/<lang>/<file>")
    if any(p in (".", "..") for p in parts):
        return _err("path 非法")
    # 只允许删音频文件，避免用 delete 接口把 manifest / 任意文件带走
    if Path(parts[-1]).suffix.lower() not in SOUND_EXTS:
        return _err("只允许删除 %s 音频文件" % " / ".join(SOUND_EXTS))

    target, terr = _safe_child_of(SOUNDS_DIR, *parts)
    if terr:
        return _err(terr)
    if target.name in ("prefs.json", "README.txt"):
        return _err("不允许删除 %s" % target.name)
    if not target.is_file():
        return _err("文件不存在", 404)

    try:
        target.unlink()
    except Exception as exc:
        return _err("删除失败：%s" % exc, 500)

    # 删除后清理 prefs 里对该文件的引用
    prefs = _sounds_prefs_load()
    changed = False
    client = parts[0] if len(parts) > 1 else ""
    lang = parts[-2] if len(parts) > 2 else ""
    fname = target.name
    for c, langs in list(prefs.items()):
        if not isinstance(langs, dict):
            continue
        for lg, acts in list(langs.items()):
            if not isinstance(acts, dict):
                continue
            for act, ref in list(acts.items()):
                if ref == fname and c == client and lg == lang:
                    acts.pop(act, None)
                    changed = True
            if not acts:
                langs.pop(lg, None)
        if not langs:
            prefs.pop(c, None)
    if changed:
        _sounds_prefs_save(prefs)

    _sound_cache["key"] = ""
    _sound_cache["data"] = None
    store = Handler.ui_state
    if store is not None:
        store.bump("sounds")
    return {"ok": True, "deleted": fname, "prefs": prefs}, 200

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DesktopDashboard/2.0"

    hw = None
    agents = None
    bus = None
    mcp_mgr = None
    orca_observer = None
    portrait = None
    cfg = None
    ui_state = None       # UIStateStore：布局 + 自定义 Agent 定义 + perf
    idle_state = None     # IdleState：空转降频
    started_at = 0.0
    boot_port = 0

    def log_message(self, *args):
        pass

    def _touch_activity(self):
        """把「有客户端在看」这件事登记到 IdleState（空转降频依据）。

        页面/接口请求都会走到这里；服务自身的采集线程不登记，
        否则 idle 永远为假、降频永不生效。页面被遮挡后（前端可见性暂停）
        轮询停止 → idle_seconds 超过 30s → 采集循环自动放宽间隔。

        返回本次请求【登记之前】的空闲秒数：/api/settings 要报 idle_seconds，
        如果先登记再读，测到的永远是 0，等于自己把自己清零。
        """
        st = self.idle_state
        if st is None:
            return 0.0
        try:
            before = st.idle_seconds()
            st.touch(activity=True)
            return before
        except Exception:
            return 0.0

    def _send(self, body, ctype="application/json; charset=utf-8", code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, ensure_ascii=False), code=code)

    def _read_json_body(self, max_len=131072):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return None, ("body 大小不合法", 400)
        if length > max_len:
            # 超限时也要把 body 读完再回错误。直接返回会让客户端在
            # 上传中途收到 RST，浏览器只看到 Failed to fetch，
            # 反而拿不到这条可读的提示。读不完就作罢，不能让一个
            # 超大请求把连接吊住。
            try:
                remaining = min(length, max_len + 8 * 1024 * 1024)
                while remaining > 0:
                    step = self.rfile.read(min(65536, remaining))
                    if not step:
                        break
                    remaining -= len(step)
            except Exception:
                pass
            return None, ("请求体 %.1f MB，超过 %d KB 上限（大图请先压缩）"
                          % (length / 1048576, max_len // 1024), 413)
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8", "ignore"))
        except Exception:
            return None, ("JSON 解析失败", 400)
        if not isinstance(payload, dict):
            return None, ("需要 JSON 对象", 400)
        return payload, None

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        # 空转降频：任意页面/接口/SSE 请求都登记一次活跃（静态资源不走这里，见 _send）
        idle_before = self._touch_activity()

        if path in ("/", "/index.html", "/dashboard.html"):
            if not DASHBOARD_PATH.exists():
                return self._json({"error": "dashboard.html 不存在"}, 404)
            return self._send(DASHBOARD_PATH.read_bytes(), "text/html; charset=utf-8")
        if path == "/widget.html":
            widget = BASE_DIR / "widget.html"
            if not widget.exists():
                return self._json({"error": "widget.html 不存在"}, 404)
            return self._send(widget.read_bytes(), "text/html; charset=utf-8")
        if path == "/portrait.html":
            page = BASE_DIR / "portrait.html"
            if not page.exists():
                return self._json({"error": "portrait.html 不存在"}, 404)
            return self._send(page.read_bytes(), "text/html; charset=utf-8")
        if path == "/mcp.html":
            page = BASE_DIR / "mcp.html"
            if not page.exists():
                return self._json({"error": "mcp.html 不存在"}, 404)
            return self._send(page.read_bytes(), "text/html; charset=utf-8")
        if path == "/settings.html":
            page = BASE_DIR / "settings.html"
            if not page.exists():
                return self._json({"error": "settings.html 不存在"}, 404)
            return self._send(page.read_bytes(), "text/html; charset=utf-8")
        if path.startswith("/avatars/"):
            fname = Path(path[len("/avatars/"):]).name
            if not fname or fname != path[len("/avatars/"):] or not re.match(r"^[a-zA-Z0-9._-]+$", fname):
                return self._json({"error": "invalid avatar"}, 400)
            av_file = BASE_DIR / "avatars" / fname
            if not av_file.is_file():
                return self._json({"error": "not found"}, 404)
            ext = av_file.suffix.lower()
            ctype_map = {
                ".png": "image/png",
                ".webp": "image/webp",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".svg": "image/svg+xml",
                ".json": "application/json; charset=utf-8",
            }
            ctype = ctype_map.get(ext, "application/octet-stream")
            data = av_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache" if ext == ".json" else "public, max-age=3600")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if path.startswith("/icons/"):
            fname = Path(path[len("/icons/"):]).name
            if not fname or fname != path[len("/icons/"):] or not re.match(r"^[a-zA-Z0-9._-]+$", fname):
                return self._json({"error": "invalid icon"}, 400)
            icon_file = BASE_DIR / "icons" / fname
            if not icon_file.is_file():
                return self._json({"error": "not found"}, 404)
            ext = icon_file.suffix.lower()
            ctype = "image/png" if ext == ".png" else ("image/svg+xml" if ext == ".svg" else "image/x-icon")
            data = icon_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if path.startswith("/sounds/"):
            # /sounds/<client>/<filename> 或 /sounds/<client>/<lang>/<filename>
            parts = path[len("/sounds/"):].split("/")
            safe = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
            if len(parts) == 2:
                client, fname = parts
                lang = "*"
            elif len(parts) == 3:
                client, lang, fname = parts
            else:
                return self._json({"error": "invalid sound path"}, 400)
            if (client not in SOUND_CLIENTS
                    or not safe.match(client)
                    or not safe.match(fname)
                    or ".." in fname
                    or (lang != "*" and (lang not in SOUND_CLIENTS and not safe.match(lang)))):
                return self._json({"error": "invalid sound path"}, 400)
            ext = Path(fname).suffix.lower()
            if ext not in SOUND_EXTS or _sound_action_of(Path(fname).stem) is None:
                return self._json({"error": "invalid sound file"}, 400)
            base = SOUNDS_DIR / client / ("" if lang == "*" else lang)
            snd_file = base / fname
            # 兜底：解析后的真实路径必须落在 sounds/ 之内，彻底挡住目录穿越
            try:
                root = SOUNDS_DIR.resolve()
                if root not in snd_file.resolve().parents:
                    return self._json({"error": "invalid sound path"}, 403)
            except Exception:
                return self._json({"error": "invalid sound path"}, 403)
            if not snd_file.is_file():
                return self._json({"error": "not found"}, 404)
            try:
                data = snd_file.read_bytes()
            except OSError:
                return self._json({"error": "read failed"}, 500)
            self.send_response(200)
            self.send_header("Content-Type", SOUND_CTYPES.get(ext, "application/octet-stream"))
            self.send_header("Content-Length", str(len(data)))
            # 文件名带变体编号、内容不变，长缓存可显著降低重复播放开销
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Accept-Ranges", "none")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if path == "/api/sounds":
            try:
                return self._json(sound_scan())
            except Exception as exc:
                log("/api/sounds 扫描失败：%s" % exc, "WARN")
                return self._json({
                    "ok": False, "actions": list(SOUND_ACTIONS),
                    "langs": [], "clients": {}, "total": 0, "error": str(exc),
                })
        if path == "/api/hw":
            _, raw = self.hw.get_bytes()
            return self._send(raw)
        if path == "/api/hw/history":
            return self._json({"points": self.hw.get_history()})
        if path == "/api/weather":
            return self._json(self.portrait.get_weather())
        if path == "/api/clipboard":
            return self._json(self.portrait.get_clipboard())
        if path == "/api/prompts":
            return self._json(self.portrait.get_prompts())
        if path == "/api/notes":
            return self._json(self.portrait.get_notes())
        if path == "/api/agents":
            _, raw = self.agents.get_bytes()
            return self._send(raw)
        if path == "/api/summary":
            return self._json({
                "hw": self.hw.get(),
                "agents": self.agents.get(),
                "messages": self.bus.snapshot(limit=MSG_SNAPSHOT_LIMIT),
            })
        if path == "/api/config":
            return self._json({
                "thresholds": self.cfg["thresholds"],
                "cards": self.cfg.get("cards", []),
                "hw_interval": self.cfg.get("hw_interval", 1.0),
                "top_processes": self.cfg.get("top_processes", 8),
                "messaging": self.bus.mcfg,
            })
        if path == "/api/settings":
            return self._json(settings_payload(self.cfg, idle_before))
        if path == "/api/ui/state":
            store = self.ui_state
            if store is None:
                return self._json({"ok": False, "error": "布局存储未初始化"}, 500)
            data = store.get()
            data["ok"] = True
            data["revision"] = store.revision
            return self._json(data)
        if path == "/api/agents/catalog":
            try:
                return self._json(build_agent_catalog())
            except Exception as exc:
                log("/api/agents/catalog 失败：%s" % exc, "ERROR")
                return self._json({"ok": False, "error": "Agent 目录读取失败：%s" % exc,
                                   "scanned_at": time.time(), "agents": []}, 500)
        if path == "/api/sounds/prefs":
            return self._json({"ok": True, "prefs": _sounds_prefs_load()})
        if path == "/api/clients":
            return self._json({"clients": self.bus.list_clients()})
        if path == "/api/mcp/status":
            st = self.mcp_mgr.status()
            if self.orca_observer is not None:
                st["orca_observer"] = self.orca_observer.get_status()
            return self._json(st)
        if path == "/api/msg/sessions":
            caller = q1("caller") or None
            active_only = q1("active_only") in ("1", "true", "yes")
            return self._json(self.bus.list_sessions(caller_id=caller, active_only=active_only))
        if path == "/api/msg/inbox":
            recipient = q1("recipient") or q1("to")
            peek = q1("peek") in ("1", "true", "yes")
            wait_sec = to_float(q1("wait"), 0.0) or 0.0
            return self._json(self.bus.check_inbox(recipient, peek=peek, wait_sec=wait_sec))
        if path == "/api/msg/sent":
            caller = q1("caller") or None
            limit = int(to_float(q1("limit"), 20) or 20)
            since = to_float(q1("since"))
            return self._json(self.bus.list_sent(caller, limit=limit, since=since))
        if path == "/api/msg/history":
            limit = int(to_float(q1("limit"), MSG_SNAPSHOT_LIMIT) or MSG_SNAPSHOT_LIMIT)
            limit = max(1, min(limit, 100))
            return self._json(self.bus.snapshot(limit=limit))
        if path == "/api/stream":
            return self._sse()
        if path == "/favicon.ico":
            return self._send(b"", "image/x-icon", 204)
        return self._json({"error": "not found"}, 404)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        # 上传接口带 base64 图片，body 会远超普通配置补丁，单独放宽上限
        if path in UPLOAD_PATHS:
            payload, err = self._read_json_body(max_len=UPLOAD_BODY_MAX_BYTES)
        else:
            payload, err = self._read_json_body()
        if err:
            return self._json({"error": err[0]}, err[1])

        self._touch_activity()

        # 新增写接口一律包一层兜底：任何未预期异常都要变成 500 JSON，
        # 绝不能让它冒到 socketserver 里把连接直接掐断（前端只能看到连接被重置）。
        try:
            return self._post_route(path, payload)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            log("POST %s 处理异常：%s: %s" % (path, type(exc).__name__, exc), "ERROR")
            import traceback as _tb
            log("".join(_tb.format_exception(type(exc), exc, exc.__traceback__)), "ERROR")
            try:
                return self._json({"ok": False, "error": "服务端处理失败：%s" % exc}, 500)
            except Exception:
                return

    def _post_route(self, path, payload):
        """do_POST 的实际路由表（异常由调用方统一兜底）。"""
        # ---------- 设置中心（契约 §2） ----------
        if path == "/api/settings":
            body, code = apply_settings_patch(self.cfg, payload)
            return self._json(body, code)

        # ---------- 布局（契约 §3） ----------
        if path == "/api/ui/state":
            store = self.ui_state
            if store is None:
                return self._json({"ok": False, "error": "布局存储未初始化"}, 500)
            rev, e = store.update(payload)
            if e:
                return self._json({"ok": False, "error": e}, 400)
            # perf.idle_throttle 改了要立刻同步到 IdleState，否则要重启才生效
            if isinstance(payload.get("perf"), dict) and "idle_throttle" in payload["perf"]:
                st = self.idle_state
                if st is not None:
                    st.set_enabled(store.idle_throttle_enabled())
            return self._json({"ok": True, "revision": rev, "version": store.get().get("version", 1)})

        if path == "/api/ui/reset":
            store = self.ui_state
            if store is None:
                return self._json({"ok": False, "error": "布局存储未初始化"}, 500)
            rev, e = store.reset(payload.get("mode"))
            if e:
                return self._json({"ok": False, "error": e}, 400)
            return self._json({"ok": True, "revision": rev})

        # ---------- Agent 目录（契约 §4） ----------
        if path == "/api/agents/scan":
            try:
                return self._json(scan_agent_candidates())
            except Exception as exc:
                log("/api/agents/scan 失败：%s" % exc, "ERROR")
                return self._json({"ok": True, "candidates": []})

        if path == "/api/agents/defs":
            body, code = apply_agent_defs(payload)
            return self._json(body, code)

        # ---------- 立绘与语音（契约 §5） ----------
        if path == "/api/avatars/manifest":
            body, code = apply_avatar_manifest(payload)
            return self._json(body, code)

        if path == "/api/avatars/upload":
            body, code = apply_avatar_upload(payload)
            return self._json(body, code)

        if path == "/api/sounds/upload":
            body, code = apply_sound_upload(payload)
            return self._json(body, code)

        if path == "/api/sounds/prefs":
            body, code = apply_sound_prefs(payload)
            return self._json(body, code)

        if path == "/api/sounds/delete":
            body, code = apply_sound_delete(payload)
            return self._json(body, code)

        if path == "/api/report":
            item = self.agents.report(payload)
            if not item:
                return self._json({"error": "缺少 name 字段"}, 400)
            return self._json({"ok": True, "id": item["id"]})

        if path == "/api/agents/ack":
            return self._json(self.agents.ack_review(payload.get("id")))

        if path == "/api/weather/city":
            res = self.portrait.set_weather_city(payload.get("city") or "")
            return self._json(res)

        if path == "/api/clipboard/copy":
            res = self.portrait.set_clipboard(payload.get("text") or "")
            return self._json(res, 200 if res.get("ok") else 400)

        if path == "/api/clipboard/clear":
            return self._json(self.portrait.clear_clipboard_history())

        if path == "/api/prompts":
            res = self.portrait.mutate_prompt(payload)
            return self._json(res, 200 if res.get("ok") else 400)

        if path == "/api/notes":
            res = self.portrait.mutate_notes(payload)
            return self._json(res, 200 if res.get("ok") else 400)

        if path == "/api/msg/send":
            res = self.bus.send_message(
                payload,
                caller_id=payload.get("caller"),
                caller_client=payload.get("caller_client"),
                is_user=bool(payload.get("is_user")),
            )
            return self._json(res, 200 if res.get("delivered") else 400)

        if path == "/api/msg/ack":
            if payload.get("all"):
                res = self.bus.ack_all_queued(
                    reason=str(payload.get("reason") or "用户一键签收"),
                    silent=bool(payload.get("silent", True)),
                )
            else:
                res = self.bus.ack_message(
                    payload.get("id"),
                    state=str(payload.get("state") or "delivered"),
                    reason=str(payload.get("reason") or ""),
                    silent=bool(payload.get("silent", False)),
                )
            return self._json(res, 200 if res.get("ok") else 400)

        if path == "/api/msg/register":
            entry = self.bus.register_session(payload)
            if not entry:
                return self._json({"error": "缺少 session_id"}, 400)
            return self._json({"ok": True, "session": entry})

        if path == "/api/msg/start":
            res = self.bus.start_session(
                payload,
                caller_id=payload.get("caller"),
                caller_client=payload.get("caller_client"),
                is_user=bool(payload.get("is_user")),
            )
            return self._json(res, 200 if res.get("delivered") else 400)

        if path == "/api/mcp/install":
            res = self.mcp_mgr.install(str(payload.get("client") or "").strip())
            return self._json(res, 200 if res.get("ok") else 400)

        if path == "/api/mcp/uninstall":
            res = self.mcp_mgr.uninstall(str(payload.get("client") or "").strip())
            return self._json(res, 200 if res.get("ok") else 400)

        if path == "/api/mcp/claude_hook":
            res = self.mcp_mgr.set_claude_hook(bool(payload.get("enable")))
            return self._json(res, 200 if res.get("ok") else 400)

        if path == "/api/sensors/enable":
            # 若内置传感器已在 8766 运行，直接唤醒采集循环即可
            if self.hw._probe_embedded_http(8766) is not None:
                self.hw.wake_sensors(5.0)
                return self._json({"ok": True, "already_running": True, "message": "内置传感器服务已在运行，正在刷新数据"})
            ps1 = BASE_DIR / "sensors" / "install-sensor-task.ps1"
            if not ps1.exists():
                return self._json({"ok": False, "error": "未找到 sensors\\install-sensor-task.ps1"}, 404)
            try:
                params = f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{ps1}" -Silent'
                rc = int(ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", "powershell.exe", params, str(BASE_DIR), 0
                ))
                if rc <= 32:
                    msg = "已取消管理员授权" if rc in (5, 1223) else f"提权启动失败（错误码 {rc}），请手动双击 开启内置传感器.bat"
                    return self._json({"ok": False, "error": msg, "code": rc}, 400)
                self.hw.wake_sensors(30.0)
                return self._json({"ok": True, "message": "已弹出管理员授权提示，点击「是」后 2~3 秒内自动接入 CPU 温度与风扇"})
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)}, 500)

        return self._json({"error": "not found"}, 404)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        last_hw_ver = -1
        last_ag_ver = -1
        last_msg_ver = -1
        last_ui_ver = -1
        # SSE 连接本身就代表"有人在看"：先登记一次活跃，避免首屏刚打开就被降频
        idle = self.idle_state
        if idle is not None:
            idle.touch(activity=True)
        try:
            while True:
                wrote = False
                hw_ver, hw_raw = self.hw.get_bytes()
                if hw_ver != last_hw_ver:
                    last_hw_ver = hw_ver
                    self.wfile.write(b"event: hw\ndata: " + hw_raw + b"\n\n")
                    wrote = True

                ag_ver, ag_raw = self.agents.get_bytes()
                if ag_ver != last_ag_ver:
                    last_ag_ver = ag_ver
                    self.wfile.write(b"event: agents\ndata: " + ag_raw + b"\n\n")
                    wrote = True

                msg_ver, msg_raw = bus_bytes(self.bus, MSG_SNAPSHOT_LIMIT)
                if msg_ver != last_msg_ver:
                    last_msg_ver = msg_ver
                    self.wfile.write(b"event: messages\ndata: " + msg_raw + b"\n\n")
                    wrote = True

                # ui：独立的 version 变量对比，与上面三条互不影响。
                # 只推 {revision, kind}，前端收到后按 kind 重拉对应接口。
                store = self.ui_state
                if store is not None:
                    ui_ver = store.revision
                    if ui_ver != last_ui_ver:
                        last_ui_ver = ui_ver
                        payload = json.dumps(
                            {"revision": ui_ver, "kind": store.kind}, ensure_ascii=False
                        ).encode("utf-8")
                        self.wfile.write(b"event: ui\ndata: " + payload + b"\n\n")
                        wrote = True

                if wrote:
                    self.wfile.flush()

                # 等待下一次硬件更新或最多 interval 秒（避免空转与相位漂移）
                with self.hw.lock:
                    if self.hw.version == last_hw_ver:
                        self.hw.cond.wait(timeout=self.hw.sse_wait())
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def _write_pid(port):
    try:
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    # 实际监听端口单独落一份：端口冲突时会自动换端口，前端与宿主需要知道真实值
    try:
        PORT_PATH.write_text(str(port), encoding="utf-8")
    except Exception:
        pass


def _remove_pid():
    try:
        if PID_PATH.exists() and PID_PATH.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_PATH.unlink()
    except Exception:
        pass
    try:
        if PORT_PATH.exists():
            PORT_PATH.unlink()
    except Exception:
        pass


def _acquire_single_instance():
    """单实例保护。

    此前重复启动的第二个实例会先走到 bind 才失败退出，而 stderr 在无窗口
    运行时不可见 —— 托盘点两次就等于"服务无故消失"。这里用命名互斥体在
    【任何采集线程启动之前】就判定，第二个实例直接安静退出并记一行日志。

    互斥体名可用环境变量 DD_SERVER_MUTEX 覆盖，用于同一台机器上并行跑
    多份实例（便携版解压目录不同、或调试第二份）而不互相顶掉。
    """
    if os.name != "nt":
        return True
    try:
        import ctypes
        name = os.environ.get("DD_SERVER_MUTEX") or "Local\\DesktopDashboardServer"
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, 0, name)
        if not handle:
            return True  # 拿不到就放行，不能让保护逻辑把正常启动也挡了
        ERROR_ALREADY_EXISTS = 183
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            return False
        _SERVER_MUTEX.append(handle)
        return True
    except Exception as exc:
        log(f"单实例检查失败（忽略并继续）：{exc}", "WARN")
        return True


def _candidate_ports(host, preferred):
    """优先用配置端口；被占用时按邻近端口回退（前端会自动跟随 server.port）。"""
    yield preferred
    for delta in range(1, 21):
        yield preferred + delta


def _create_server(host, preferred):
    last_exc = None
    for port in _candidate_ports(host, preferred):
        try:
            httpd = ThreadingHTTPServer((host, port), Handler)
            httpd.daemon_threads = True
            if port != preferred:
                log(f"端口 {preferred} 不可用，已自动改用 {port}", "WARN")
            return httpd, port
        except OSError as exc:
            last_exc = exc
            log(f"绑定 {host}:{port} 失败：{exc}", "WARN")
        except Exception as exc:
            last_exc = exc
            log(f"绑定 {host}:{port} 异常：{exc}", "WARN")
    raise last_exc if last_exc else OSError("无法绑定任何端口")


def main():
    ap = argparse.ArgumentParser(description="桌面仪表服务")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-pidfile", action="store_true", help="调试/临时实例不写入或删除 server.pid / server.port")
    args = ap.parse_args()

    log(f"启动 server.py pid={os.getpid()} argv={sys.argv[1:]}")

    if not _acquire_single_instance():
        log("已有实例在运行（互斥体已存在），本次启动退出", "WARN")
        return 0

    cfg = load_config()
    if args.port:
        cfg["port"] = args.port
    if args.host:
        cfg["host"] = args.host

    hw = HardwareCollector(cfg)
    atexit.register(hw.close)
    agents = AgentCollector(cfg)
    bus = AgentBus(BASE_DIR, cfg, agent_collector=agents)
    mcp_mgr = McpManager(BASE_DIR)
    orca_obs = OrcaCoopObserver(cfg, bus=bus, agent_collector=agents, log_fn=log)
    portrait = PortraitStore(BASE_DIR)
    atexit.register(portrait.close)

    ui_store = UIStateStore()
    # perf.idle_throttle（默认 true）可关闭空转降频
    idle = IdleState(enabled=ui_store.idle_throttle_enabled())
    hw.idle_state = idle
    # UIStateStore 的 revision 变更统一从 Handler.ui_state 读，这里先挂上
    Handler.ui_state = ui_store
    Handler.idle_state = idle

    stop_evt = threading.Event()

    def loop_hw():
        # 每轮重读 interval：设置中心改 hw_interval 立刻热生效；
        # 空闲时自动放宽到 IDLE_INTERVALS["hw"]，有请求立刻恢复并强制刷一帧。
        first = True
        while not stop_evt.is_set():
            interval = hw.current_interval()
            stop_evt.wait(0.05 if first else interval)
            if stop_evt.is_set():
                break
            first = False
            try:
                hw.update()
            except Exception as exc:
                log(f"硬件采集出错：{exc}", "ERROR")

    def loop_agents():
        while not stop_evt.is_set():
            try:
                agents.scan()
            except Exception as exc:
                log(f"agent 扫描出错：{exc}", "ERROR")
            interval = max(1.0, float(cfg.get("agent_interval", 3.0) or 3.0))
            if idle.enabled() and idle.idle():
                interval = max(interval, IDLE_INTERVALS["agent"])
            stop_evt.wait(interval)

    def loop_orca():
        orca_obs.set_running(True)
        try:
            while not stop_evt.is_set():
                try:
                    orca_obs.poll_once()
                except Exception as exc:
                    log(f"Orca 协同观测出错：{exc}", "WARN")
                interval = max(0.5, float(orca_obs.poll_interval() or 2.0))
                if idle.enabled() and idle.idle():
                    interval = max(interval, 5.0)
                stop_evt.wait(interval)
        finally:
            orca_obs.set_running(False)

    threading.Thread(target=loop_hw, daemon=True).start()
    threading.Thread(target=loop_agents, daemon=True).start()
    threading.Thread(target=loop_orca, daemon=True).start()

    Handler.hw = hw
    Handler.agents = agents
    Handler.bus = bus
    Handler.mcp_mgr = mcp_mgr
    Handler.orca_observer = orca_obs
    Handler.portrait = portrait
    Handler.cfg = cfg
    Handler.started_at = time.time()

    try:
        httpd, port = _create_server(cfg["host"], cfg["port"])
    except Exception as exc:
        log(f"服务启动失败，无法监听任何端口：{exc}", "ERROR")
        import traceback as _tb
        log("".join(_tb.format_exception(type(exc), exc, exc.__traceback__)), "ERROR")
        stop_evt.set()
        portrait.close()
        hw.close()
        return 1

    if not args.no_pidfile:
        _write_pid(port)
        atexit.register(_remove_pid)
    Handler.boot_port = port   # /api/settings 的 runtime.port 用实际监听端口（可能回退过）

    url = f"http://{cfg['host']}:{port}/"
    log(f"桌面仪表已启动：{url}")
    if cfg.get("open_browser") and not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("已停止（Ctrl+C）")
    except Exception as exc:
        log(f"serve_forever 异常退出：{exc}", "ERROR")
    finally:
        stop_evt.set()
        portrait.close()
        hw.close()
        if not args.no_pidfile:
            _remove_pid()
        log(f"进程退出 pid={os.getpid()}")
    return 0


if __name__ == "__main__":
    main()
