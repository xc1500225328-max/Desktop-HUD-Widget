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
import collections
import ctypes
import ctypes.wintypes as wintypes
import gzip
import io
import json
import os
import platform
import re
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

from agent_bus import AgentBus, DEFAULT_MESSAGING_CONFIG
from mcp_manager import McpManager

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
DASHBOARD_PATH = BASE_DIR / "dashboard.html"
PID_PATH = BASE_DIR / "server.pid"
LOG_PATH = BASE_DIR / "server.log"
PORT_PATH = BASE_DIR / "server.port"
SOUNDS_DIR = BASE_DIR / "sounds"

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
    "port": 8765,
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
        paths["doubao_sessions"] = str(
            Path(local) / "Doubao" / "User Data" / "Default" / ".doubao"
            / "agent_mode" / "workspace" / ".sessions"
        )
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
    """提取 Antigravity `<USER_REQUEST>` 内的用户原文，去除附加元数据标签。"""
    s = str(raw or "")
    if "<USER_REQUEST>" in s and "</USER_REQUEST>" in s:
        inner = s.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
        return inner.strip()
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
    return s.strip()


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
    """读取 Windows GPU 进程专用显存（PDH 优先，NVML 兜底），零子进程开销。"""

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
            if pdh.PdhAddEnglishCounterW(q, r"\GPU Process Memory(*)\Dedicated Usage", 0, ctypes.byref(c)) != 0:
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
        self._history = collections.deque(maxlen=120)
        self._boot = psutil.boot_time()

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
        seen = set()
        fresh = set()
        for p in psutil.process_iter(["pid", "name"]):
            pid = p.info["pid"]
            if pid == 0:
                continue
            seen.add(pid)
            if pid not in self._procs:
                self._procs[pid] = p
                fresh.add(pid)
                try:
                    p.cpu_percent(None)
                except Exception:
                    pass
        for pid in list(self._procs):
            if pid not in seen:
                self._procs.pop(pid, None)

        rows = []
        for pid, p in list(self._procs.items()):
            if pid in fresh:
                continue
            try:
                cpu = p.cpu_percent(None) / self._ncpu
            except Exception:
                self._procs.pop(pid, None)
                continue
            rows.append((cpu, pid, p))
        rows.sort(key=lambda r: r[0], reverse=True)

        out = []
        for cpu, pid, p in rows[:n]:
            try:
                mem = p.memory_info().rss
                name = p.name()
            except Exception:
                continue
            out.append({
                "pid": pid,
                "name": name,
                "cpu": round(cpu, 1),
                "mem_mb": round(mem / 1048576, 1),
            })
        return out

    def _proc_loop(self):
        interval = float(self.cfg.get("proc_interval", 5.0) or 5.0)
        first = True
        while not self._stop.is_set():
            try:
                top = self._scan_top(int(self.cfg.get("top_processes", 8)))
                gprocs = self._vram_mon.scan(limit=8)
                with self.lock:
                    self._top = top
                    self._gpu_procs = gprocs
            except Exception:
                pass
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
        """挑出物理网卡名。识别不了时返回空列表，由调用方回退到 psutil 合计。"""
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
            f = psutil.cpu_freq()
            if f:
                freq = {"current": round(f.current, 0), "max": round(f.max, 0)}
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
            net = psutil.net_io_counters()
            per_nic = psutil.net_io_counters(pernic=True)
            real_nic = self._physical_nics(per_nic)
            if real_nic:
                sent = sum(per_nic[k].bytes_sent for k in real_nic)
                recv = sum(per_nic[k].bytes_recv for k in real_nic)
            else:
                sent = net.bytes_sent if net else 0
                recv = net.bytes_recv if net else 0
            if self._last_net_nics and dt > 0:
                prev = self._last_net_nics
                # 网卡上下线时用 max(0, ...) 防负数尖峰
                up_bps = max(0, int((sent - prev[0]) / dt))
                down_bps = max(0, int((recv - prev[1]) / dt))
            self._last_net_nics = (sent, recv)
            self._last_net = net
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


# ============================================================
# Agent 采集（支持多客户端 + 全量解析缓存）
# ============================================================

STATUS_ORDER = ["working", "waiting", "stuck", "error", "lost", "idle", "ended"]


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
        lines = 0
        tool_calls = 0
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1048576), b""):
                    lines += chunk.count(b"\n")
                    tool_calls += chunk.count(marker)
        except Exception:
            return None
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

    def _scan_doubao(self):
        out = self._scan_doubao_chat_ldb()
        root = Path(self.cfg["paths"].get("doubao_sessions") or "")
        if not root.is_dir():
            return out
        try:
            sessions = sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        except Exception:
            return out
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
                if info:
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
            for raw in self._head_lines(transcript, 40):
                try:
                    obj = json.loads(raw.decode("utf-8", "ignore"))
                except Exception:
                    continue
                if obj.get("type") == "USER_INPUT" and obj.get("source") != "SYSTEM" and not title:
                    cand = clean_text(_clean_ag_user_content(obj.get("content") or obj.get("text") or ""))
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
                # 跳过原始工具输出（GENERIC: "Created At: ..."），避免把终端日志当成实时状态
                if otype == "GENERIC":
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
                if txt:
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

    def _scan_antigravity(self):
        gem_home = Path(self.cfg["paths"].get("antigravity_home") or "")
        if not gem_home.is_dir():
            return []
        candidates = []
        for sub, surface in (
            ("antigravity", "Desktop"),
            ("antigravity-ide", "IDE"),
            ("antigravity-cli", "CLI"),
        ):
            brain = gem_home / sub / "brain"
            if not brain.is_dir():
                continue
            try:
                with os.scandir(brain) as it:
                    for entry in it:
                        if not entry.is_dir() or entry.name == "tempmediaStorage":
                            continue
                        # Windows NTFS 修改深层 transcript.jsonl 不会更新顶层会话目录 mtime，
                        # 必须直接按 transcript.jsonl 的 mtime 排序，否则续聊历史会话会被截断丢弃。
                        tp = os.path.join(entry.path, ".system_generated", "logs", "transcript.jsonl")
                        try:
                            mtime = os.stat(tp).st_mtime
                        except OSError:
                            continue
                        candidates.append((mtime, Path(entry.path), surface))
            except Exception:
                continue
        candidates.sort(key=lambda x: x[0], reverse=True)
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
                    elif kind in ("tool-call-chunks", "tool/call"):
                        tool_calls += 1
                        tname = str(data.get("name") or data.get("toolName") or "")
                        if tname:
                            last_action = _friendly_tools([tname]) or ("调用 " + tname)
                        in_progress = True
                    elif kind == "user/message":
                        cand = clean_text(data.get("text") or data.get("content") or "")
                        if cand:
                            if not title:
                                title = cand
                            last_action = "新请求：" + cand[:38]
                        in_progress = True
                    elif kind in ("assistant/message", "turn/done", "session/idle"):
                        in_progress = False
                        cand = clean_text(data.get("text") or data.get("content") or "", 44)
                        if cand:
                            last_action = cand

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
                "_had_tool": bool(tool_calls),
            }

        return self._cached_parse(cache_key, sig, build)

    def _scan_deepseek(self):
        root = Path(self.cfg["paths"].get("dsh_sessions") or "")
        if not root.is_dir():
            return []
        candidates = []
        try:
            with os.scandir(root) as ws_it:
                for ws in ws_it:
                    if not ws.is_dir():
                        continue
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
        except Exception:
            return []
        candidates.sort(key=lambda x: x[0], reverse=True)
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
            if age < work:
                return "working"
            if age < stuck:
                return "stuck"
            if age < ended:
                return "idle"
            return "ended"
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
        fail_streak = 0
        while not self._stop.is_set():
            self._weather_wake.clear()
            wait = 1200.0
            try:
                w = self._fetch_weather()
                if w:
                    fail_streak = 0
                    with self.lock:
                        self._weather = w
                        self._weather_ts = time.time()
                else:
                    # 拿不到地理坐标（IP 定位与地理编码都失败）：指数退避，避免每 3 分钟撞一次墙
                    fail_streak += 1
                    wait = min(180.0 * fail_streak, 600.0)
                    log("天气定位失败（连续 %d 次），%d 秒后重试" % (fail_streak, int(wait)), "WARN")
                    with self.lock:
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
                wait = min(180.0 * fail_streak, 600.0)
                log("天气抓取异常（连续 %d 次）：%s: %s，%d 秒后重试"
                    % (fail_streak, type(exc).__name__, str(exc)[:120], int(wait)), "WARN")
                with self.lock:
                    if not self._weather.get("ok"):
                        self._weather = {
                            "ok": False,
                            "status": "offline",
                            "city": self._city_override or "离线",
                            "custom_city": self._city_override,
                            "desc": "网络暂不可达",
                        }
            self._weather_wake.wait(wait)

    def get_weather(self):
        with self.lock:
            return dict(self._weather)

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
    key = "%.3f" % stamp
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
    }
    with _sound_lock:
        _sound_cache["key"] = key
        _sound_cache["data"] = data
    return data


# ============================================================
# HTTP 服务
# ============================================================

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DesktopDashboard/2.0"

    hw = None
    agents = None
    bus = None
    mcp_mgr = None
    portrait = None
    cfg = None

    def log_message(self, *args):
        pass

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
        if length <= 0 or length > max_len:
            return None, ("body 大小不合法", 400)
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
        if path == "/api/clients":
            return self._json({"clients": self.bus.list_clients()})
        if path == "/api/mcp/status":
            return self._json(self.mcp_mgr.status())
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
        payload, err = self._read_json_body()
        if err:
            return self._json({"error": err[0]}, err[1])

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
            res = self.bus.ack_message(
                payload.get("id"),
                state=str(payload.get("state") or "delivered"),
                reason=str(payload.get("reason") or ""),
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

        interval = max(0.3, float(self.cfg.get("hw_interval", 1.0) or 1.0))
        last_hw_ver = -1
        last_ag_ver = -1
        last_msg_ver = -1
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

                msg_ver = self.bus.version
                if msg_ver != last_msg_ver:
                    last_msg_ver = msg_ver
                    msg_raw = json.dumps(self.bus.snapshot(limit=MSG_SNAPSHOT_LIMIT), ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"event: messages\ndata: " + msg_raw + b"\n\n")
                    wrote = True

                if wrote:
                    self.wfile.flush()

                # 等待下一次硬件更新或最多 interval 秒（避免空转与相位漂移）
                with self.hw.lock:
                    if self.hw.version == last_hw_ver:
                        self.hw.cond.wait(timeout=interval)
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
    portrait = PortraitStore(BASE_DIR)
    atexit.register(portrait.close)

    stop_evt = threading.Event()

    def loop_hw():
        interval = max(0.3, float(cfg.get("hw_interval", 1.0) or 1.0))
        while not stop_evt.is_set():
            stop_evt.wait(interval)
            if stop_evt.is_set():
                break
            try:
                hw.update()
            except Exception as exc:
                log(f"硬件采集出错：{exc}", "ERROR")

    def loop_agents():
        interval = max(1.0, float(cfg.get("agent_interval", 3.0) or 3.0))
        while not stop_evt.is_set():
            try:
                agents.scan()
            except Exception as exc:
                log(f"agent 扫描出错：{exc}", "ERROR")
            stop_evt.wait(interval)

    threading.Thread(target=loop_hw, daemon=True).start()
    threading.Thread(target=loop_agents, daemon=True).start()

    Handler.hw = hw
    Handler.agents = agents
    Handler.bus = bus
    Handler.mcp_mgr = mcp_mgr
    Handler.portrait = portrait
    Handler.cfg = cfg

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

    _write_pid(port)
    atexit.register(_remove_pid)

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
        _remove_pid()
        log(f"进程退出 pid={os.getpid()}")
    return 0


if __name__ == "__main__":
    main()
