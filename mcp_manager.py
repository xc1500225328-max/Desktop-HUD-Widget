#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
桌面仪表 · Agent MCP 一键接入管理器（参考 Agent HUD 的 hud_tools 设计）

能力：
- 自动检测本机已安装的 Agent 客户端（Claude Code / Antigravity / Codex / DeepSeek Harness /
  Cursor / WorkBuddy / TRAE / TRAE CN / Kimi Code / ZCode / Qoder / Pi / OpenCode）
- 读取各客户端当前是否已接入 `desktop-dashboard` MCP 服务
- 一键添加 / 一键移除：写入前自动备份 .bak 并采用原子替换，绝不破坏用户原有其他 MCP 配置
- 支持一键开关 Claude Code 可选的 Stop Hook 自动领信续跑
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SERVER_NAME = "desktop-dashboard"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

DSH_START = "# >>> desktop-dashboard (added by Desktop Dashboard; remove in Dashboard MCP Manager)"
DSH_END = "# <<< desktop-dashboard"

CODEX_START = "# >>> desktop-dashboard"
CODEX_END = "# <<< desktop-dashboard"


def _home():
    return Path(os.environ.get("USERPROFILE") or str(Path.home()))


def _appdata():
    v = os.environ.get("APPDATA", "").strip()
    return Path(v) if v else (_home() / "AppData" / "Roaming")


def _localappdata():
    v = os.environ.get("LOCALAPPDATA", "").strip()
    return Path(v) if v else (_home() / "AppData" / "Local")


def _expand_dsh_home():
    raw = os.environ.get("DSH_HOME", "").strip()
    if not raw:
        return _home() / ".dsh"
    if raw == "~":
        return _home()
    if raw.startswith(("~/", "~\\")):
        return _home() / raw[2:]
    return Path(raw)


def _claude_dir():
    c = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(c) if c else (_home() / ".claude")


def _codex_dir():
    c = os.environ.get("CODEX_HOME", "").strip()
    return Path(c) if c else (_home() / ".codex")


def _xdg_config():
    c = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(c) if c else (_home() / ".config")


def _resolve_python_exe():
    """
    MCP stdio 桥接必须使用带标准输入/输出通道的 python.exe，
    不能把后台运行 server.py 的 pythonw.exe 写入客户端配置。
    """
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def _find_codex_bundled_exe():
    """从 ~/.codex/config.toml 的 CODEX_CLI_PATH 或常见路径查找 Codex Desktop 内置 codex.exe。"""
    if os.name != "nt":
        return None
    txt = _read_text(_codex_dir() / "config.toml") or ""
    m = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+codex\.exe)['\"]", txt, re.I)
    if m:
        cand = Path(m.group(1))
        if cand.exists():
            return str(cand)
    return None


_WIN_UNINSTALL_CACHE = {"ts": 0.0, "entries": []}
_WIN_UNINSTALL_TTL = 20.0


def _dir_has_files(path):
    """判断目录是否存在且至少含有一个文件或子条目（防止卸载残留空目录误报）。"""
    try:
        p = Path(path)
        if not p.is_dir():
            return False
        with os.scandir(p) as it:
            for _ in it:
                return True
        return False
    except OSError:
        return False


def _extract_exe_from_cmd(raw):
    """从 DisplayIcon / UninstallString 提取真实 .exe 路径。"""
    s = str(raw or "").strip()
    if not s:
        return None
    if s.startswith('"'):
        end = s.find('"', 1)
        if end > 1:
            cand = s[1:end].strip()
            if cand.lower().endswith(".exe"):
                return cand
    m = re.search(r'([A-Za-z]:\\[^",]+?\.exe)', s, re.I)
    if m:
        return m.group(1).strip()
    # 去掉 DisplayIcon 尾部 ",0"
    if "," in s:
        left = s.split(",", 1)[0].strip().strip('"')
        if left.lower().endswith(".exe"):
            return left
    if s.lower().endswith(".exe"):
        return s.strip('"')
    return None


def _scan_windows_uninstall_entries():
    """扫描 Windows 卸载注册表，只保留安装目录/exe 仍真实存在的条目（缓存 20 秒）。"""
    if os.name != "nt":
        return []
    now = time.time()
    if now - _WIN_UNINSTALL_CACHE["ts"] < _WIN_UNINSTALL_TTL:
        return _WIN_UNINSTALL_CACHE["entries"]
    entries = []
    try:
        import winreg
    except ImportError:
        _WIN_UNINSTALL_CACHE["ts"] = now
        _WIN_UNINSTALL_CACHE["entries"] = entries
        return entries

    roots = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, subkey in roots:
        try:
            with winreg.OpenKey(hive, subkey) as root_key:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(root_key, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        with winreg.OpenKey(root_key, name) as item:
                            def _q(val_name):
                                try:
                                    v, _ = winreg.QueryValueEx(item, val_name)
                                    return str(v or "").strip()
                                except OSError:
                                    return ""
                            disp = _q("DisplayName")
                            if not disp:
                                continue
                            inst_loc = _q("InstallLocation").strip('"')
                            disp_icon = _q("DisplayIcon")
                            uninst = _q("UninstallString")
                            entries.append((disp, inst_loc, disp_icon, uninst))
                    except OSError:
                        continue
        except OSError:
            continue

    _WIN_UNINSTALL_CACHE["ts"] = now
    _WIN_UNINSTALL_CACHE["entries"] = entries
    return entries


def _uninstall_entry_exists(inst_loc, disp_icon, uninst):
    """验证注册表卸载项对应的安装目录或可执行文件是否真实存在。"""
    exe_icon = _extract_exe_from_cmd(disp_icon)
    if exe_icon:
        try:
            if Path(exe_icon).is_file():
                return True
        except OSError:
            pass
    exe_uninst = _extract_exe_from_cmd(uninst)
    if exe_uninst:
        try:
            if Path(exe_uninst).is_file():
                return True
        except OSError:
            pass
    if inst_loc:
        try:
            if _dir_has_files(inst_loc):
                return True
        except OSError:
            pass
    # 若完全没有路径字段，保守认为无效
    return False


def _has_installed_windows_app(exe_candidates=(), exe_dirs=(), reg_includes=(), reg_excludes=()):
    """通过真实 exe 路径与有效注册表卸载项判断 Windows 桌面应用是否已安装。"""
    if os.name != "nt":
        return False
    for raw in exe_candidates or ():
        try:
            p = Path(os.path.expandvars(str(raw)))
            if p.is_file():
                return True
        except OSError:
            continue
    for raw_dir in exe_dirs or ():
        try:
            d = Path(os.path.expandvars(str(raw_dir)))
            if d.is_dir():
                for child in d.iterdir():
                    if child.is_file() and child.suffix.lower() == ".exe":
                        return True
        except OSError:
            continue
    inc = [s.lower() for s in (reg_includes or ()) if s]
    exc = [s.lower() for s in (reg_excludes or ()) if s]
    if inc:
        for disp, inst_loc, disp_icon, uninst in _scan_windows_uninstall_entries():
            dl = disp.lower()
            if not any(k in dl for k in inc):
                continue
            if any(k in dl for k in exc):
                continue
            if _uninstall_entry_exists(inst_loc, disp_icon, uninst):
                return True
    return False


def _find_cli(name, exclude_substrs=()):
    exc = [s.lower() for s in (exclude_substrs or ()) if s]

    def _ok_path(p):
        if not p:
            return False
        pl = str(p).lower()
        return not any(x in pl for x in exc)

    found = shutil.which(name)
    if found and _ok_path(found):
        return found
    if os.name == "nt":
        extra_dirs = [
            _appdata() / "npm",
            _home() / ".local" / "bin",
            _home() / ".cargo" / "bin",
        ]
        for d in extra_dirs:
            for ext in (".cmd", ".exe", ".bat"):
                cand = d / f"{name}{ext}"
                if cand.exists() and _ok_path(cand):
                    return str(cand)
        if name == "codex":
            bundled = _find_codex_bundled_exe()
            if bundled and _ok_path(bundled):
                return bundled
        if name == "doubao":
            env_bin = os.environ.get("DOUBAO_EXE", "").strip().strip('"')
            if env_bin and Path(env_bin).is_file() and _ok_path(env_bin):
                return env_bin
            native = _localappdata() / "doubao_cli" / "app" / "current" / "doubao.exe"
            if native.is_file() and _ok_path(native):
                return str(native)
    return None


def _has_vscode_extension(prefix):
    """检测 VS Code / Cursor 扩展目录中是否存在指定前缀的扩展。"""
    home = _home()
    roots = [
        home / ".vscode" / "extensions",
        home / ".vscode-insiders" / "extensions",
        home / ".cursor" / "extensions",
    ]
    pref_low = prefix.lower()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            with os.scandir(root) as it:
                for entry in it:
                    if entry.is_dir() and entry.name.lower().startswith(pref_low):
                        return True
        except OSError:
            continue
    return False


def detect_extra_client_available(client_id):
    """探测 CLIENT_SPECS 中不在 McpManager._specs() 内的扩展客户端是否已安装。"""
    cid = str(client_id or "").strip().lower()
    home = _home()
    if cid == "qwen":
        return bool(_find_cli("qwen") or _dir_has_files(home / ".qwen"))
    if cid == "copilot":
        return bool(_find_cli("copilot") or _dir_has_files(home / ".copilot"))
    if cid == "cline":
        return _has_vscode_extension("saoudrizwan.claude-dev")
    if cid == "openclaw":
        return bool(_find_cli("openclaw") or _dir_has_files(home / ".openclaw"))
    if cid == "goose":
        return bool(_find_cli("goose") or _dir_has_files(_xdg_config() / "goose"))
    if cid == "droid":
        return bool(_find_cli("droid") or _dir_has_files(home / ".factory"))
    if cid == "hermes":
        return bool(_find_cli("hermes") or _dir_has_files(home / ".hermes"))
    if cid == "devin":
        if os.environ.get("DEVIN_PROJECT_DIR", "").strip():
            return True
        return bool(_find_cli("devin"))
    return False


def _atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            bak = path.with_name(path.name + ".desktop-dashboard.bak")
            shutil.copy2(path, bak)
        except Exception:
            pass
    tmp = path.with_name(path.name + ".desktop-dashboard.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_text(path):
    p = Path(path)
    if not p.exists():
        return None
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _read_json(path):
    txt = _read_text(path)
    if txt is None or not txt.strip():
        return {}
    data = json.loads(txt)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 顶层不是 JSON 对象")
    return data


def _yaml_quote(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _toml_quote(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


class McpManager:
    def __init__(self, base_dir):
        self.base_dir = Path(base_dir).resolve()
        self.bridge_path = self.base_dir / "mcp_bridge.py"
        self.claude_hook_path = self.base_dir / "claude_inbox_hook.py"
        self.python_exe = _resolve_python_exe()

    def _entry_cmd_args(self, client_id):
        return self.python_exe, [str(self.bridge_path), "--client", client_id]

    def _specs(self):
        home = _home()
        appdata = _appdata()
        localappdata = _localappdata()
        prog_files = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
        prog_files_x86 = Path(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)")
        claude_dir = _claude_dir()
        codebuddy_dir = Path(os.environ.get("CODEBUDDY_CONFIG_DIR") or (home / ".codebuddy"))
        codex_dir = _codex_dir()
        dsh_dir = _expand_dsh_home()
        qoder_dir = Path(os.environ.get("QODER_CONFIG_DIR") or (home / ".qoder"))
        qoder_cn_dir = Path(os.environ.get("QODER_CN_CONFIG_DIR") or (home / ".qoder-cn"))
        pi_dir = Path(os.environ.get("PI_CODING_AGENT_DIR") or (home / ".pi" / "agent"))
        opencode_dir = _xdg_config() / "opencode"

        return [
            {
                "id": "claude",
                "name": "Claude Code",
                "tier": "primary",
                "kind": "claude_cli_or_json",
                "cli": "claude",
                "config_path": home / ".claude.json",
                "detect_dirs": [claude_dir],
                "notes": "优先调用 claude mcp add/remove（user 作用域），不可用时安全编辑 ~/.claude.json。",
            },
            {
                "id": "antigravity",
                "name": "Antigravity",
                "tier": "primary",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "config_path": home / ".gemini" / "config" / "mcp_config.json",
                "detect_dirs": [home / ".gemini" / "antigravity", home / ".gemini" / "config"],
                "notes": "直接读写 ~/.gemini/config/mcp_config.json（桌面端与 CLI 共用）。",
            },
            {
                "id": "codex",
                "name": "Codex",
                "tier": "primary",
                "kind": "codex_cli_or_toml",
                "cli": "codex",
                "config_path": codex_dir / "config.toml",
                "detect_dirs": [codex_dir],
                "notes": "优先调用 codex mcp add/remove，不可用时在 ~/.codex/config.toml 安全写入标记块。",
            },
            {
                "id": "deepseek",
                "name": "DeepSeek Harness (DSH)",
                "tier": "primary",
                "kind": "dsh_patch_yml",
                "cli": "dsh",
                "config_path": dsh_dir / "cordis.patch.yml",
                "detect_dirs": [dsh_dir],
                "notes": "在 ~/.dsh/cordis.patch.yml 中安全维护标记块，不改动其他插件配置。",
            },
            {
                "id": "codebuddy",
                "name": "CodeBuddy Code",
                "tier": "primary",
                "kind": "codebuddy_cli_or_json",
                "cli": "codebuddy",
                "config_path": codebuddy_dir / ".mcp.json",
                "detect_dirs": [codebuddy_dir],
                "notes": "优先调用 codebuddy mcp add/remove（user 作用域），写入 ~/.codebuddy/.mcp.json。",
            },
            {
                "id": "doubao",
                "name": "豆包 CLI (ACP)",
                "tier": "primary",
                "kind": "doubao_acp",
                "cli": "doubao",
                "config_path": self.base_dir / "config.json",
                "detect_dirs": [localappdata / "doubao_cli"],
                "notes": "通过 doubao acp serve 动态注入 desktop-dashboard MCP 实现全双工互通；交互 TUI 也可在 /mcp 手动添加下方桥接命令。",
            },
            {
                "id": "cursor",
                "name": "Cursor",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "cli": "cursor",
                "strict_app_detect": True,
                "exe_candidates": [
                    localappdata / "Programs" / "cursor" / "Cursor.exe",
                    localappdata / "Programs" / "Cursor" / "Cursor.exe",
                    prog_files / "Cursor" / "Cursor.exe",
                ],
                "reg_includes": ["cursor"],
                "reg_excludes": ["mouse", "pointer"],
                "config_path": home / ".cursor" / "mcp.json",
                "detect_dirs": [home / ".cursor"],
                "notes": "读写 ~/.cursor/mcp.json。",
            },
            {
                "id": "workbuddy",
                "name": "WorkBuddy",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "exe_candidates": [
                    localappdata / "Programs" / "WorkBuddy" / "WorkBuddy.exe",
                    prog_files / "WorkBuddy" / "WorkBuddy.exe",
                ],
                "reg_includes": ["workbuddy"],
                "config_path": home / ".workbuddy" / "mcp.json",
                "detect_dirs": [home / ".workbuddy"],
                "notes": "读写 ~/.workbuddy/mcp.json（首次使用需在 WorkBuddy 连接器里点一次信任）。",
            },
            {
                "id": "trae",
                "name": "TRAE",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "cli": "trae",
                "cli_excludes": ["trae cn", "trae-cn", "trae_cn", "traecn"],
                "strict_app_detect": True,
                "exe_candidates": [
                    localappdata / "Programs" / "Trae" / "Trae.exe",
                    prog_files / "Trae" / "Trae.exe",
                    localappdata / "Trae" / "Trae.exe",
                ],
                "reg_includes": ["trae"],
                "reg_excludes": ["trae cn", "trae-cn", "trae_cn", "traecn"],
                "config_path": appdata / "Trae" / "User" / "mcp.json",
                "detect_dirs": [home / ".trae", appdata / "Trae"],
                "notes": "读写 %APPDATA%\\Trae\\User\\mcp.json。",
            },
            {
                "id": "trae_cn",
                "name": "TRAE CN",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "strict_app_detect": True,
                "exe_candidates": [
                    localappdata / "Programs" / "Trae CN" / "Trae CN.exe",
                    localappdata / "Programs" / "Trae CN" / "Trae.exe",
                    prog_files / "Trae CN" / "Trae CN.exe",
                    prog_files / "Trae CN" / "Trae.exe",
                    prog_files_x86 / "Trae CN" / "Trae CN.exe",
                    localappdata / "Trae CN" / "Trae CN.exe",
                ],
                "exe_dirs": [
                    localappdata / "Programs" / "Trae CN",
                    prog_files / "Trae CN",
                    localappdata / "Trae CN",
                ],
                "reg_includes": ["trae cn", "trae-cn", "traecn"],
                "reg_excludes": [],
                "config_path": appdata / "Trae CN" / "User" / "mcp.json",
                "detect_dirs": [home / ".trae-cn", appdata / "Trae CN"],
                "notes": "读写 %APPDATA%\\Trae CN\\User\\mcp.json。",
            },
            {
                "id": "kimi",
                "name": "Kimi Code",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "cli": "kimi",
                "config_path": home / ".kimi-code" / "mcp.json",
                "detect_dirs": [home / ".kimi-code", home / ".kimi"],
                "notes": "读写 ~/.kimi-code/mcp.json。",
            },
            {
                "id": "zcode",
                "name": "ZCode",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "config_path": home / ".zcode" / "cli" / "config.json",
                "detect_dirs": [home / ".zcode"],
                "notes": "读写 ~/.zcode/cli/config.json。",
            },
            {
                "id": "qoder",
                "name": "Qoder",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "cli": "qoder",
                "cli_excludes": ["qoder cn", "qoder-cn", "qoder_cn", "qodercn"],
                "strict_app_detect": True,
                "exe_candidates": [
                    localappdata / "Programs" / "Qoder" / "Qoder.exe",
                    prog_files / "Qoder" / "Qoder.exe",
                ],
                "reg_includes": ["qoder"],
                "reg_excludes": ["qoder cn", "qoder-cn", "qoder_cn", "qodercn"],
                "config_path": qoder_dir / "settings.json",
                "detect_dirs": [qoder_dir],
                "notes": "读写 ~/.qoder/settings.json。",
            },
            {
                "id": "qoder_cn",
                "name": "Qoder CN",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "strict_app_detect": True,
                "exe_candidates": [
                    localappdata / "Programs" / "Qoder CN" / "Qoder CN.exe",
                    localappdata / "Programs" / "Qoder CN" / "Qoder.exe",
                    prog_files / "Qoder CN" / "Qoder CN.exe",
                    prog_files / "Qoder CN" / "Qoder.exe",
                    localappdata / "Qoder CN" / "Qoder CN.exe",
                ],
                "exe_dirs": [
                    localappdata / "Programs" / "Qoder CN",
                    prog_files / "Qoder CN",
                ],
                "reg_includes": ["qoder cn", "qoder-cn", "qodercn"],
                "reg_excludes": [],
                "config_path": qoder_cn_dir / "settings.json",
                "detect_dirs": [qoder_cn_dir],
                "notes": "读写 ~/.qoder-cn/settings.json。",
            },
            {
                "id": "pi",
                "name": "Pi",
                "tier": "extended",
                "kind": "mcp_json",
                "root_key": "mcpServers",
                "cli": "pi",
                "config_path": pi_dir / "mcp.json",
                "detect_dirs": [pi_dir],
                "notes": "读写 ~/.pi/agent/mcp.json。",
            },
            {
                "id": "opencode",
                "name": "OpenCode",
                "tier": "extended",
                "kind": "opencode_json",
                "root_key": "mcp",
                "cli": "opencode",
                "config_path": opencode_dir / "opencode.json",
                "detect_dirs": [opencode_dir],
                "notes": "读写 ~/.config/opencode/opencode.json 的 mcp 节点。",
            },
        ]

    def _find_spec(self, client_id):
        for s in self._specs():
            if s["id"] == client_id:
                return s
        return None

    # ---------- 检测客户端是否已安装 & 是否已写入 MCP ----------
    def _is_available(self, spec):
        if os.name == "nt" and (
            spec.get("exe_candidates") or spec.get("exe_dirs") or spec.get("reg_includes")
        ):
            if _has_installed_windows_app(
                exe_candidates=spec.get("exe_candidates"),
                exe_dirs=spec.get("exe_dirs"),
                reg_includes=spec.get("reg_includes"),
                reg_excludes=spec.get("reg_excludes"),
            ):
                return True
        if spec.get("cli") and _find_cli(spec["cli"], exclude_substrs=spec.get("cli_excludes") or ()):
            return True
        if os.name == "nt" and spec.get("strict_app_detect"):
            return False
        for d in spec.get("detect_dirs") or []:
            if _dir_has_files(d):
                return True
        try:
            return Path(spec["config_path"]).is_file()
        except OSError:
            return False

    def _is_installed(self, spec):
        kind = spec["kind"]
        cfg = Path(spec["config_path"])
        if kind in ("mcp_json", "claude_cli_or_json", "codebuddy_cli_or_json"):
            cands = (
                [cfg, _home() / ".codebuddy" / ".mcp.json", _home() / ".codebuddy" / "mcp.json", _home() / ".codebuddy.json"]
                if kind == "codebuddy_cli_or_json"
                else [cfg]
            )
            for cand in cands:
                try:
                    data = _read_json(cand)
                    root = data.get(spec.get("root_key", "mcpServers"))
                    if isinstance(root, dict) and SERVER_NAME in root:
                        return True
                except Exception:
                    pass
            return False
        if kind == "opencode_json":
            try:
                data = _read_json(cfg)
                root = data.get("mcp")
                return isinstance(root, dict) and SERVER_NAME in root
            except Exception:
                return False
        if kind == "codex_cli_or_toml":
            txt = _read_text(cfg) or ""
            return bool(re.search(r"^\s*\[mcp_servers\.(?:\"desktop-dashboard\"|desktop-dashboard)\]", txt, re.M))
        if kind == "dsh_patch_yml":
            txt = _read_text(cfg) or ""
            return (DSH_START in txt) or (f"serverName: {SERVER_NAME}" in txt)
        if kind == "doubao_acp":
            if not self._is_available(spec):
                return False
            try:
                data = _read_json(cfg)
                tr = str(((data.get("messaging") or {}).get("cli_runner") or {}).get("doubao_transport") or "acp").strip().lower()
                return tr != "cli"
            except Exception:
                return True
        return False

    # ---------- 各类配置文件安全写入/移除 ----------
    def _edit_mcp_json(self, path, root_key, client_id, install, opencode=False):
        data = _read_json(path)
        if install:
            cmd, args = self._entry_cmd_args(client_id)
            root = data.get(root_key)
            if not isinstance(root, dict):
                root = {}
                data[root_key] = root
            if opencode:
                root[SERVER_NAME] = {"type": "local", "command": [cmd] + args}
            else:
                root[SERVER_NAME] = {"command": cmd, "args": args}
            _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return f"已写入 {path}"
        else:
            root = data.get(root_key)
            if isinstance(root, dict) and SERVER_NAME in root:
                root.pop(SERVER_NAME, None)
                _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                return f"已从 {path} 移除 {SERVER_NAME}"
            return f"{path} 中未找到 {SERVER_NAME}，无需移除"

    def _edit_doubao_acp(self, path, install):
        data = _read_json(path)
        msg_cfg = data.get("messaging")
        if not isinstance(msg_cfg, dict):
            msg_cfg = {}
            data["messaging"] = msg_cfg
        runner = msg_cfg.get("cli_runner")
        if not isinstance(runner, dict):
            runner = {}
            msg_cfg["cli_runner"] = runner
        clients = msg_cfg.get("clients")
        if not isinstance(clients, dict):
            clients = {}
            msg_cfg["clients"] = clients
        if install:
            runner["doubao_transport"] = "acp"
            clients["doubao"] = {"enabled": True}
            _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return "已开启豆包 CLI ACP 自动注入 MCP（dispatch_task 唤醒时自动挂载 desktop-dashboard）"
        runner["doubao_transport"] = "cli"
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return "已关闭豆包 CLI ACP 自动注入 MCP（降级为纯 -p 命令行派单）"

    def _edit_dsh_patch(self, path, install):
        txt = _read_text(path) or ""
        pattern = re.compile(re.escape(DSH_START) + r".*?" + re.escape(DSH_END) + r"\r?\n?", re.S)
        cleaned = pattern.sub("", txt).rstrip()

        if not install:
            if not cleaned:
                if Path(path).exists():
                    Path(path).unlink()
                return f"已移除 {path} 中的 {SERVER_NAME} 配置块"
            _atomic_write(path, cleaned + "\n")
            return f"已从 {path} 移除 {SERVER_NAME} 配置块"

        cmd, args = self._entry_cmd_args("deepseek")
        args_yml = ", ".join(_yaml_quote(a) for a in args)
        block = (
            f"{DSH_START}\n"
            f"- insert:\n"
            f"    - id: {SERVER_NAME}\n"
            f"      name: \"@deepseek-ai/dsh-mcp-client\"\n"
            f"      config:\n"
            f"        serverName: {SERVER_NAME}\n"
            f"        transport: stdio\n"
            f"        command: {_yaml_quote(cmd)}\n"
            f"        args: [{args_yml}]\n"
            f"{DSH_END}\n"
        )
        new_txt = (cleaned + "\n\n" + block) if cleaned else block
        _atomic_write(path, new_txt)
        return f"已安全写入 {path}（重启 DSH 生效）"

    def _edit_codex_toml(self, path, install):
        txt = _read_text(path) or ""
        # 先移除已有的标记块
        pat_marked = re.compile(re.escape(CODEX_START) + r".*?" + re.escape(CODEX_END) + r"\r?\n?", re.S)
        cleaned = pat_marked.sub("", txt)
        # 若由 codex cli 写入的未标记节，同样安全移除该节
        pat_sec = re.compile(
            r"(?ms)^\s*\[mcp_servers\.(?:\"desktop-dashboard\"|desktop-dashboard)\].*?(?=^\s*\[|\Z)"
        )
        cleaned = pat_sec.sub("", cleaned).rstrip()

        if not install:
            _atomic_write(path, (cleaned + "\n") if cleaned else "")
            return f"已从 {path} 移除 {SERVER_NAME}"

        cmd, args = self._entry_cmd_args("codex")
        args_toml = ", ".join(_toml_quote(a) for a in args)
        block = (
            f"{CODEX_START}\n"
            f"[mcp_servers.\"{SERVER_NAME}\"]\n"
            f"command = {_toml_quote(cmd)}\n"
            f"args = [{args_toml}]\n"
            f"startup_timeout_sec = 20.0\n"
            f"tool_timeout_sec = 60.0\n"
            f"{CODEX_END}\n"
        )
        new_txt = (cleaned + "\n\n" + block) if cleaned else block
        _atomic_write(path, new_txt)
        return f"已安全写入 {path}"

    def _run_cli(self, cli_path, args):
        proc = subprocess.run(
            [cli_path] + args,
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        return proc.returncode == 0, (out or err)

    # ---------- 对外主操作 ----------
    def install(self, client_id):
        spec = self._find_spec(client_id)
        if not spec:
            return {"ok": False, "error": f"不支持的客户端：{client_id}"}
        if not self.bridge_path.exists():
            return {"ok": False, "error": f"缺少桥接脚本：{self.bridge_path}"}

        kind = spec["kind"]
        cfg = Path(spec["config_path"])
        try:
            if kind == "claude_cli_or_json":
                cli = _find_cli("claude")
                if cli:
                    cmd, args = self._entry_cmd_args("claude")
                    self._run_cli(cli, ["mcp", "remove", "--scope", "user", SERVER_NAME])
                    ok, msg = self._run_cli(
                        cli, ["mcp", "add", "--scope", "user", SERVER_NAME, "--", cmd] + args
                    )
                    if ok:
                        return {"ok": True, "client": client_id, "message": "已通过 claude CLI 添加 MCP（user 作用域）"}
                msg = self._edit_mcp_json(cfg, "mcpServers", "claude", True)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "codebuddy_cli_or_json":
                cli = _find_cli("codebuddy")
                if cli:
                    cmd, args = self._entry_cmd_args("codebuddy")
                    self._run_cli(cli, ["mcp", "remove", "--scope", "user", SERVER_NAME])
                    ok, msg = self._run_cli(
                        cli, ["mcp", "add", "--scope", "user", SERVER_NAME, "--", cmd] + args
                    )
                    if ok:
                        return {"ok": True, "client": client_id, "message": "已通过 codebuddy CLI 添加 MCP（user 作用域）"}
                msg = self._edit_mcp_json(cfg, "mcpServers", "codebuddy", True)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "codex_cli_or_toml":
                msg = self._edit_codex_toml(cfg, True)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "dsh_patch_yml":
                msg = self._edit_dsh_patch(cfg, True)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "doubao_acp":
                msg = self._edit_doubao_acp(cfg, True)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "opencode_json":
                msg = self._edit_mcp_json(cfg, "mcp", client_id, True, opencode=True)
                return {"ok": True, "client": client_id, "message": msg}

            msg = self._edit_mcp_json(cfg, spec.get("root_key", "mcpServers"), client_id, True)
            return {"ok": True, "client": client_id, "message": msg}
        except Exception as exc:
            return {"ok": False, "client": client_id, "error": str(exc)}

    def uninstall(self, client_id):
        spec = self._find_spec(client_id)
        if not spec:
            return {"ok": False, "error": f"不支持的客户端：{client_id}"}
        kind = spec["kind"]
        cfg = Path(spec["config_path"])
        try:
            if kind == "claude_cli_or_json":
                cli = _find_cli("claude")
                if cli:
                    ok, _ = self._run_cli(cli, ["mcp", "remove", "--scope", "user", SERVER_NAME])
                    if ok:
                        return {"ok": True, "client": client_id, "message": "已通过 claude CLI 移除 MCP"}
                msg = self._edit_mcp_json(cfg, "mcpServers", "claude", False)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "codebuddy_cli_or_json":
                cli = _find_cli("codebuddy")
                if cli:
                    ok, _ = self._run_cli(cli, ["mcp", "remove", "--scope", "user", SERVER_NAME])
                    if ok:
                        return {"ok": True, "client": client_id, "message": "已通过 codebuddy CLI 移除 MCP"}
                msg = self._edit_mcp_json(cfg, "mcpServers", "codebuddy", False)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "codex_cli_or_toml":
                msg = self._edit_codex_toml(cfg, False)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "dsh_patch_yml":
                msg = self._edit_dsh_patch(cfg, False)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "doubao_acp":
                msg = self._edit_doubao_acp(cfg, False)
                return {"ok": True, "client": client_id, "message": msg}

            if kind == "opencode_json":
                msg = self._edit_mcp_json(cfg, "mcp", client_id, False, opencode=True)
                return {"ok": True, "client": client_id, "message": msg}

            msg = self._edit_mcp_json(cfg, spec.get("root_key", "mcpServers"), client_id, False)
            return {"ok": True, "client": client_id, "message": msg}
        except Exception as exc:
            return {"ok": False, "client": client_id, "error": str(exc)}

    # ---------- Claude Code Stop Hook 自动领信一键开关 ----------
    def claude_hook_installed(self):
        settings = _claude_dir() / "settings.json"
        try:
            data = _read_json(settings)
            stop_groups = (data.get("hooks") or {}).get("Stop") or []
            for grp in stop_groups:
                hooks = grp.get("hooks") if isinstance(grp, dict) else []
                for h in hooks or []:
                    if isinstance(h, dict) and "claude_inbox_hook.py" in str(h.get("command") or ""):
                        return True
        except Exception:
            pass
        return False

    def set_claude_hook(self, enable):
        settings = _claude_dir() / "settings.json"
        try:
            data = _read_json(settings)
            hooks = data.get("hooks")
            if not isinstance(hooks, dict):
                hooks = {}
                data["hooks"] = hooks
            stop_groups = hooks.get("Stop")
            if not isinstance(stop_groups, list):
                stop_groups = []

            # 先移除已有的 claude_inbox_hook.py 条目（保留其他用户 Hook）
            cleaned = []
            for grp in stop_groups:
                if not isinstance(grp, dict):
                    cleaned.append(grp)
                    continue
                sub = grp.get("hooks")
                if not isinstance(sub, list):
                    cleaned.append(grp)
                    continue
                kept = [h for h in sub if not (isinstance(h, dict) and "claude_inbox_hook.py" in str(h.get("command") or ""))]
                if kept:
                    ng = dict(grp)
                    ng["hooks"] = kept
                    cleaned.append(ng)

            if enable:
                cmd = f'"{self.python_exe}" "{self.claude_hook_path}"'
                cleaned.append({
                    "hooks": [{"type": "command", "command": cmd, "timeout": 5}]
                })

            hooks["Stop"] = cleaned
            _atomic_write(settings, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return {
                "ok": True,
                "installed": enable,
                "message": "已开启 Claude Code 轮次结束自动领信 Hook" if enable else "已关闭 Claude Code 自动领信 Hook",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _configured_command(self, spec):
        """只读提取客户端当前挂载 desktop-dashboard 时配置的启动命令，用于诊断 pythonw.exe 误配。"""
        kind = spec["kind"]
        cfg = Path(spec["config_path"])
        if kind in ("mcp_json", "claude_cli_or_json", "codebuddy_cli_or_json"):
            cands = (
                [cfg, _home() / ".codebuddy" / ".mcp.json", _home() / ".codebuddy" / "mcp.json", _home() / ".codebuddy.json"]
                if kind == "codebuddy_cli_or_json"
                else [cfg]
            )
            for cand in cands:
                try:
                    data = _read_json(cand)
                    root = data.get(spec.get("root_key", "mcpServers"))
                    if isinstance(root, dict) and isinstance(root.get(SERVER_NAME), dict):
                        cmd = root[SERVER_NAME].get("command")
                        if isinstance(cmd, list) and cmd:
                            return str(cmd[0])
                        if isinstance(cmd, str):
                            return cmd.strip()
                except Exception:
                    pass
            return ""
        if kind == "opencode_json":
            try:
                data = _read_json(cfg)
                root = data.get("mcp")
                if isinstance(root, dict) and isinstance(root.get(SERVER_NAME), dict):
                    cmd = root[SERVER_NAME].get("command")
                    if isinstance(cmd, list) and cmd:
                        return str(cmd[0])
                    if isinstance(cmd, str):
                        return cmd.strip()
            except Exception:
                pass
            return ""
        if kind == "codex_cli_or_toml":
            txt = _read_text(cfg) or ""
            m_sec = re.search(
                r"(?ms)^\s*\[mcp_servers\.(?:\"desktop-dashboard\"|desktop-dashboard)\](.*?)(?=^\s*\[|\Z)",
                txt,
            )
            if m_sec:
                m_cmd = re.search(r'^\s*command\s*=\s*["\']([^"\']+)["\']', m_sec.group(1), re.M)
                if m_cmd:
                    return m_cmd.group(1).strip()
            return ""
        if kind == "dsh_patch_yml":
            txt = _read_text(cfg) or ""
            m_blk = re.search(re.escape(DSH_START) + r"(.*?)" + re.escape(DSH_END), txt, re.S)
            if m_blk:
                m_cmd = re.search(r'^\s*command\s*:\s*["\']?([^"\'\r\n]+)', m_blk.group(1), re.M)
                if m_cmd:
                    return m_cmd.group(1).strip()
            return ""
        return ""

    def _pythonw_diagnostic(self, spec, installed):
        if not installed:
            return False, ""
        cmd = self._configured_command(spec)
        if not cmd:
            return False, ""
        low = Path(cmd).name.lower()
        if low in ("pythonw.exe", "pyw.exe"):
            return True, f"当前挂载使用了 {low}（无标准错误输出通道），建议在设置页重新接入以切换为 python.exe"
        return False, ""

    def status(self):
        cmd, base_args = self.python_exe, [str(self.bridge_path)]
        rows = []
        for s in self._specs():
            installed = self._is_installed(s)
            pyw_warn, cmd_warn = self._pythonw_diagnostic(s, installed)
            rows.append({
                "id": s["id"],
                "name": s["name"],
                "tier": s["tier"],
                "available": self._is_available(s),
                "installed": installed,
                "pythonw_warning": pyw_warn,
                "command_warning": cmd_warn,
                "config_path": str(s["config_path"]),
                "notes": s["notes"],
            })
        # 把本机检测到的客户端和主力客户端排前面
        rows.sort(key=lambda r: (0 if r["tier"] == "primary" else 1, 0 if r["available"] else 1, r["name"]))
        return {
            "server_name": SERVER_NAME,
            "python": cmd,
            "bridge_path": str(self.bridge_path),
            "claude_hook_installed": self.claude_hook_installed(),
            "generic_json": {
                "mcpServers": {
                    SERVER_NAME: {"command": cmd, "args": base_args}
                }
            },
            "clients": rows,
        }
