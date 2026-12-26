#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
桌面仪表 · Orca 多 Agent 编排事件只读观测桥（零侵入、零轮询空转）

背景：
- Orca 原生多 Agent 协同（worker-start / send / ask / reply / worker_done / escalation）
  持久化在 %APPDATA%\\orca\\orchestration.db，不经过 desktop-dashboard MCP 工具。
- Python 3.12 自带 sqlite3 为 3.37.2，无法解析 Orca 触发器中的 SQLite 3.38+ JSON `->` 语法，
  直接 sqlite3.connect() 会抛出 `malformed database schema`。

设计：
- 仅监听 orchestration.db 与 orchestration.db-wal 的 mtime/size 变化，未变化时零查询开销；
- 自动按优先级选择兼容只读读取器：
    1) 本机 sqlite3 CLI（版本 >= 3.38，`-readonly -json`）
    2) 本机 Node.js（版本 >= 22.5，内置 `node:sqlite` `DatabaseSync(..., { readOnly: true })`）
    3) Orca 官方只读 CLI（`orca orchestration inbox/run-list --json`）兜底
- 启动首帧仅建立水位线（最大 dispatch rowid 与 message sequence）并缓存路由映射，绝不重放历史语音；
- 后续增量事件以只读投影方式写入 AgentBus（channel="orca_orch"），同步点亮下方星轨与协同语音。
"""

import calendar
import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

DEFAULT_ORCA_OBSERVER_CONFIG = {
    "enabled": True,
    "poll_interval": 2.0,
    "reader": "auto",  # auto | sqlite3 | node | orca_cli
}

_AGENT_ALIASES = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "ag": "antigravity",
    "gemini": "antigravity",
    "codex": "codex",
    "openai-codex": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "claudecode": "claude",
    "codebuddy": "codebuddy",
    "cb": "codebuddy",
    "doubao": "doubao",
    "db": "doubao",
    "deepseek": "deepseek",
    "dsh": "deepseek",
    "deepseek-harness": "deepseek",
    "trae": "trae",
    "trae-cn": "trae_cn",
    "trae_cn": "trae_cn",
    "cursor": "cursor",
    "kimi": "kimi",
    "kimi-code": "kimi",
    "workbuddy": "workbuddy",
    "zcode": "zcode",
    "qoder": "qoder",
    "qoder-cn": "qoder_cn",
    "qoder_cn": "qoder_cn",
    "opencode": "opencode",
    "pi": "pi",
    "qwen": "qwen",
}

_NODE_SQLITE_SCRIPT = r"""
const { DatabaseSync } = require("node:sqlite");
const dbPath = process.argv[1];
const sql = process.argv[2];
const db = new DatabaseSync(dbPath, { readOnly: true });
try {
  const rows = db.prepare(sql).all();
  process.stdout.write(JSON.stringify(rows));
} finally {
  db.close();
}
""".strip()


def normalize_orca_client(raw, default=""):
    """将 Orca 侧 agent 名称归一化为桌面仪表客户端 ID。"""
    s = str(raw or "").strip().lower()
    if not s:
        return default
    if s in _AGENT_ALIASES:
        return _AGENT_ALIASES[s]
    # 处理带前缀或后缀的变体（例如 "antigravity:..." 或 "codex-cli"）
    head = s.split(":", 1)[0].strip()
    if head in _AGENT_ALIASES:
        return _AGENT_ALIASES[head]
    for key, val in _AGENT_ALIASES.items():
        if key in s:
            return val
    return default or head


def parse_orca_timestamp(raw, fallback=None):
    """解析 Orca SQLite UTC 时间串（`YYYY-MM-DD HH:MM:SS` 或 ISO-8601）为 Unix 秒。"""
    if raw is None or raw == "":
        return float(fallback if fallback is not None else time.time())
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v / 1000.0 if v > 1e12 else v
    text = str(raw).strip()
    if not text:
        return float(fallback if fallback is not None else time.time())
    try:
        v = float(text)
        return v / 1000.0 if v > 1e12 else v
    except ValueError:
        pass
    # 兼容 SQLite datetime('now') 的 UTC 串与 ISO-8601
    norm = text.replace("T", " ").rstrip("Z")
    if "+" in norm[10:]:
        try:
            dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
            return dt.timestamp()
        except Exception:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.datetime.strptime(norm, fmt)
            return float(calendar.timegm(dt.utctimetuple())) + (dt.microsecond / 1_000_000.0)
        except ValueError:
            continue
    return float(fallback if fallback is not None else time.time())


def _short_preview(text, limit=72):
    s = " ".join(str(text or "").split()).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def default_orca_db_path():
    """定位本机 Orca orchestration.db 默认路径。"""
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else (home / "AppData" / "Roaming")
        return base / "orca" / "orchestration.db"
    if os.uname().sysname == "Darwin":
        return home / "Library" / "Application Support" / "orca" / "orchestration.db"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else (home / ".config")
    return base / "orca" / "orchestration.db"


def _parse_ver_tuple(text):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _find_sqlite3_exe():
    cand = shutil.which("sqlite3")
    if cand:
        return cand
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        if local:
            winget_root = Path(local) / "Microsoft" / "WinGet" / "Packages"
            if winget_root.is_dir():
                for hit in winget_root.glob("**/sqlite3.exe"):
                    if hit.is_file():
                        return str(hit)
    return None


def _find_node_exe():
    cand = shutil.which("node")
    if cand:
        return cand
    if os.name == "nt":
        for p in (
            Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "nodejs" / "node.exe",
            Path(os.environ.get("LOCALAPPDATA") or "") / "Programs" / "nodejs" / "node.exe",
        ):
            if p.is_file():
                return str(p)
    return None


def _find_orca_exe():
    cand = shutil.which("orca")
    if cand:
        return cand
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        if local:
            p = Path(local) / "Programs" / "orca" / "resources" / "bin" / "orca.exe"
            if p.is_file():
                return str(p)
    return None


def _run_cmd(cmd, timeout=5.0, extra_env=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        timeout=timeout,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    return proc.returncode, out, err


class OrcaCoopObserver:
    """只读监听 Orca 编排数据库，将多 Agent 协同事件增量投影到 AgentBus。"""

    def __init__(self, cfg, bus=None, agent_collector=None, db_path=None, log_fn=None):
        self.bus = bus
        self.agent_collector = agent_collector
        self.log_fn = log_fn
        self.db_path = Path(db_path) if db_path else default_orca_db_path()

        self._lock = threading.Lock()
        self._ocfg = self._extract_cfg(cfg)
        self._reader = None       # "sqlite3" | "node" | "orca_cli" | None
        self._reader_exe = None
        self._reader_checked_at = 0.0

        self._primed = False
        self._last_sig = None
        self._last_sequence = 0
        self._last_dispatch_rowid = 0
        self._events_ingested = 0
        self._last_error = ""
        self._running = False

        # 路由解析缓存：run_id -> info, dispatch_id -> info, handle -> info, orca_sid -> client
        self._runs = {}
        self._dispatches = {}
        self._by_handle = {}
        self._session_clients = {}

    @staticmethod
    def _extract_cfg(cfg):
        out = dict(DEFAULT_ORCA_OBSERVER_CONFIG)
        msg = (cfg or {}).get("messaging") if isinstance(cfg, dict) else None
        raw = msg.get("orca_observer") if isinstance(msg, dict) else None
        if isinstance(raw, dict):
            if "enabled" in raw:
                out["enabled"] = bool(raw["enabled"])
            if "poll_interval" in raw:
                try:
                    out["poll_interval"] = max(0.5, min(30.0, float(raw["poll_interval"])))
                except (TypeError, ValueError):
                    pass
            if "reader" in raw:
                r = str(raw["reader"] or "auto").strip().lower()
                if r in ("auto", "sqlite3", "node", "orca_cli"):
                    out["reader"] = r
        return out

    def update_config(self, cfg):
        new_cfg = self._extract_cfg(cfg)
        with self._lock:
            reader_changed = new_cfg.get("reader") != self._ocfg.get("reader")
            self._ocfg = new_cfg
            if reader_changed:
                self._reader = None
                self._reader_exe = None
                self._reader_checked_at = 0.0

    def is_enabled(self):
        with self._lock:
            return bool(self._ocfg.get("enabled", True))

    def poll_interval(self):
        with self._lock:
            return float(self._ocfg.get("poll_interval", 2.0))

    def set_running(self, val):
        with self._lock:
            self._running = bool(val)

    def get_status(self):
        with self._lock:
            return {
                "enabled": bool(self._ocfg.get("enabled", True)),
                "poll_interval": float(self._ocfg.get("poll_interval", 2.0)),
                "configured_reader": self._ocfg.get("reader", "auto"),
                "reader": self._reader or "none",
                "running": self._running,
                "primed": self._primed,
                "db_path": str(self.db_path),
                "db_exists": self.db_path.is_file(),
                "last_sequence": self._last_sequence,
                "last_dispatch_rowid": self._last_dispatch_rowid,
                "events_ingested": self._events_ingested,
                "last_error": self._last_error,
            }

    def _log(self, msg, level="WARN"):
        if callable(self.log_fn):
            try:
                self.log_fn(msg, level)
            except Exception:
                pass

    # ---------- 读取器探测与执行 ----------
    def _probe_sqlite3(self):
        exe = _find_sqlite3_exe()
        if not exe:
            return None
        try:
            rc, out, _ = _run_cmd([exe, "--version"], timeout=3.0)
            if rc == 0 and _parse_ver_tuple(out) >= (3, 38, 0):
                return exe
        except Exception:
            pass
        return None

    def _probe_node(self):
        exe = _find_node_exe()
        if not exe:
            return None
        try:
            rc, out, _ = _run_cmd([exe, "-v"], timeout=3.0)
            if rc == 0 and _parse_ver_tuple(out) >= (22, 5, 0):
                return exe
        except Exception:
            pass
        return None

    def _probe_orca_cli(self):
        exe = _find_orca_exe()
        if not exe:
            return None
        return exe

    def _ensure_reader(self):
        with self._lock:
            if self._reader and self._reader_exe:
                return self._reader, self._reader_exe
            now = time.time()
            # 探测失败时做 30s 冷却，避免每秒反复启动子进程探测
            if now - self._reader_checked_at < 30.0 and self._reader is None and self._reader_checked_at > 0:
                return None, None
            want = self._ocfg.get("reader", "auto")
            self._reader_checked_at = now

        order = ["sqlite3", "node", "orca_cli"] if want == "auto" else [want]
        probes = {
            "sqlite3": self._probe_sqlite3,
            "node": self._probe_node,
            "orca_cli": self._probe_orca_cli,
        }
        chosen_kind, chosen_exe = None, None
        for kind in order:
            fn = probes.get(kind)
            if not fn:
                continue
            exe = fn()
            if exe:
                chosen_kind, chosen_exe = kind, exe
                break

        with self._lock:
            self._reader = chosen_kind
            self._reader_exe = chosen_exe
            if not chosen_kind:
                self._last_error = f"未找到可用的 Orca 只读读取器（配置={want}，需 sqlite3>=3.38 / node>=22.5 / orca CLI）"
            else:
                self._last_error = ""
        return chosen_kind, chosen_exe

    def _query_sql(self, reader_kind, reader_exe, sql):
        if reader_kind == "sqlite3":
            rc, out, err = _run_cmd(
                [reader_exe, "-readonly", "-json", str(self.db_path), sql],
                timeout=5.0,
            )
            if rc != 0:
                raise RuntimeError(f"sqlite3 查询失败(rc={rc}): {err or out}")
            if not out:
                return []
            data = json.loads(out)
            return data if isinstance(data, list) else []

        if reader_kind == "node":
            rc, out, err = _run_cmd(
                [reader_exe, "-e", _NODE_SQLITE_SCRIPT, str(self.db_path), sql],
                timeout=6.0,
                extra_env={"NODE_NO_WARNINGS": "1"},
            )
            if rc != 0:
                raise RuntimeError(f"node:sqlite 查询失败(rc={rc}): {err or out}")
            if not out:
                return []
            data = json.loads(out)
            return data if isinstance(data, list) else []

        raise RuntimeError(f"不支持的 SQL 读取器：{reader_kind}")

    def _query_orca_cli(self, reader_exe):
        """Orca 官方只读 CLI 兜底路径（无需解析底层 SQLite schema）。"""
        rc_i, out_i, err_i = _run_cmd(
            [reader_exe, "orchestration", "inbox", "--limit", "30", "--full", "--json"],
            timeout=8.0,
        )
        if rc_i != 0:
            raise RuntimeError(f"orca inbox 失败(rc={rc_i}): {err_i or out_i}")
        inbox_doc = json.loads(out_i) if out_i else {}
        msgs = (inbox_doc.get("result") or inbox_doc).get("messages") or []

        runs = []
        try:
            rc_r, out_r, _ = _run_cmd(
                [reader_exe, "orchestration", "run-list", "--limit", "10", "--json"],
                timeout=6.0,
            )
            if rc_r == 0 and out_r:
                rdoc = json.loads(out_r)
                runs = (rdoc.get("result") or rdoc).get("runs") or []
        except Exception:
            pass
        return runs, msgs

    # ---------- 文件变更门控 ----------
    def _file_signature(self):
        if not self.db_path.is_file():
            return None
        try:
            st = self.db_path.stat()
            sig = [st.st_mtime_ns, st.st_size, 0, 0]
        except OSError:
            return None
        wal = Path(str(self.db_path) + "-wal")
        try:
            if wal.is_file():
                wst = wal.stat()
                sig[2] = wst.st_mtime_ns
                sig[3] = wst.st_size
        except OSError:
            pass
        return tuple(sig)

    # ---------- 身份映射 ----------
    def _resolve_session_client(self, orca_session_id, fallback="antigravity"):
        sid = str(orca_session_id or "").strip()
        if not sid:
            return fallback
        if sid in self._session_clients:
            return self._session_clients[sid]
        # 从 AgentCollector 实时快照匹配已知会话
        if self.agent_collector is not None:
            try:
                snap = self.agent_collector.get() or {}
                for a in snap.get("agents") or []:
                    aid = str(a.get("id") or "")
                    asess = str(a.get("session") or "")
                    if sid == asess or aid.endswith(":" + sid):
                        cli = normalize_orca_client(a.get("source"), default="")
                        if cli:
                            self._session_clients[sid] = cli
                            return cli
            except Exception:
                pass
        return fallback

    @staticmethod
    def _extract_worker_agent(start_options_raw):
        if not start_options_raw:
            return ""
        try:
            opts = json.loads(start_options_raw) if isinstance(start_options_raw, str) else start_options_raw
        except Exception:
            return ""
        if not isinstance(opts, dict):
            return ""
        launch = opts.get("launch") if isinstance(opts.get("launch"), dict) else {}
        eff = launch.get("effective") if isinstance(launch.get("effective"), dict) else {}
        req = launch.get("requested") if isinstance(launch.get("requested"), dict) else {}
        for raw in (eff.get("agent"), opts.get("agent"), req.get("agent")):
            c = normalize_orca_client(raw, default="")
            if c:
                return c
        return ""

    def _cache_run_row(self, row):
        rid = str(row.get("id") or "").strip()
        if not rid:
            return
        coord_sid = str(row.get("coordinator_orca_session_id") or "").strip()
        coord_handle = str(row.get("coordinator_handle") or "").strip()
        coord_client = self._resolve_session_client(coord_sid, fallback="antigravity")
        info = {
            "id": rid,
            "objective": str(row.get("objective") or ""),
            "coord_sid": coord_sid,
            "coord_handle": coord_handle,
            "coord_client": coord_client,
        }
        self._runs[rid] = info
        if coord_handle:
            self._by_handle[coord_handle] = {
                "client": coord_client,
                "session": coord_sid or coord_handle,
                "title": _short_preview(info["objective"] or "Orca 协调者", 48),
            }

    def _cache_dispatch_row(self, row):
        did = str(row.get("dispatch_id") or row.get("id") or "").strip()
        if not did:
            return None
        run_id = str(row.get("run_id") or "").strip()
        run_info = self._runs.get(run_id) or {}

        worker_client = self._extract_worker_agent(row.get("start_options"))
        assignee_sid = str(row.get("assignee_orca_session_id") or "").strip()
        assignee_handle = str(row.get("assignee_handle") or "").strip()
        if not worker_client:
            worker_client = self._resolve_session_client(assignee_sid, fallback="antigravity")
        if assignee_sid and worker_client:
            self._session_clients[assignee_sid] = worker_client

        creator_sid = str(row.get("creator_orca_session_id") or run_info.get("coord_sid") or "").strip()
        coord_client = self._resolve_session_client(
            creator_sid, fallback=run_info.get("coord_client") or "antigravity"
        )
        task_title = (
            str(row.get("task_title") or "").strip()
            or str(row.get("display_name") or "").strip()
            or _short_preview(row.get("spec") or "", 64)
            or did
        )
        coord_full = f"{coord_client}:{creator_sid or run_id or 'orca-coord'}"
        worker_full = f"{worker_client}:{assignee_sid or assignee_handle or did}"
        if worker_full == coord_full:
            worker_full = f"{worker_client}:{did}"

        info = {
            "dispatch_id": did,
            "run_id": run_id,
            "task_id": str(row.get("task_id") or ""),
            "task_title": task_title,
            "coord_client": coord_client,
            "coord_id": coord_full,
            "coord_title": _short_preview(run_info.get("objective") or "Orca 协调者", 48),
            "worker_client": worker_client,
            "worker_id": worker_full,
            "worker_title": _short_preview(task_title, 48),
            "assignee_handle": assignee_handle,
            "created_at": parse_orca_timestamp(row.get("created_at")),
        }
        self._dispatches[did] = info
        if assignee_handle:
            self._by_handle[assignee_handle] = {
                "client": worker_client,
                "id": worker_full,
                "title": info["worker_title"],
                "dispatch_id": did,
                "run_id": run_id,
            }
        return info

    def _resolve_endpoint(self, handle, dispatch_id_hint=""):
        h = str(handle or "").strip()
        # 1) dispatch:<ctx_id>
        if h.startswith("dispatch:"):
            did = h.split(":", 1)[1].strip()
            d = self._dispatches.get(did)
            if d:
                return d["worker_id"], d["worker_client"], d["worker_title"]
        # 2) run:<run_id>
        if h.startswith("run:"):
            rid = h.split(":", 1)[1].strip()
            r = self._runs.get(rid)
            if r:
                cid = f"{r['coord_client']}:{r['coord_sid'] or rid}"
                return cid, r["coord_client"], _short_preview(r["objective"] or "Orca 协调者", 48)
        # 3) orca_session_id:<sid>
        if h.startswith("orca_session_id:"):
            sid = h.split(":", 1)[1].strip()
            cli = self._resolve_session_client(sid, fallback="antigravity")
            return f"{cli}:{sid}", cli, f"Orca · {sid[:8]}"
        # 4) 已知 worker handle (structworker_* / term_*)
        if h and h in self._by_handle:
            item = self._by_handle[h]
            cli = item["client"]
            fid = item.get("id") or f"{cli}:{item.get('session') or h}"
            return fid, cli, item.get("title") or h
        # 5) 通过 payload 里的 dispatchId 反查
        if dispatch_id_hint and dispatch_id_hint in self._dispatches:
            d = self._dispatches[dispatch_id_hint]
            if h.startswith("run:"):
                return d["coord_id"], d["coord_client"], d["coord_title"]
            return d["worker_id"], d["worker_client"], d["worker_title"]
        # 6) 兜底
        cli = normalize_orca_client(h, default="antigravity")
        return f"{cli}:{h or 'orca'}", cli, _short_preview(h or "Orca", 40)

    # ---------- SQLite 增量轮询 ----------
    def _poll_sql(self, reader_kind, reader_exe):
        # 1) 首帧建水位线 + 预热路由缓存（绝不产生实时语音/星轨补播）
        if not self._primed:
            runs = self._query_sql(
                reader_kind, reader_exe,
                "SELECT id, objective, coordinator_handle, coordinator_orca_session_id "
                "FROM runs ORDER BY rowid DESC LIMIT 40;"
            )
            for r in runs:
                self._cache_run_row(r)

            dispatches = self._query_sql(
                reader_kind, reader_exe,
                "SELECT d.rowid AS _rid, d.id AS dispatch_id, d.run_id, d.task_id, "
                "d.creator_orca_session_id, d.assignee_handle, d.assignee_orca_session_id, "
                "d.created_at, w.start_options, t.task_title, t.display_name, substr(t.spec,1,120) AS spec "
                "FROM dispatch_contexts d "
                "LEFT JOIN worker_dispatches w ON w.dispatch_id = d.id "
                "LEFT JOIN tasks t ON t.id = d.task_id "
                "ORDER BY d.rowid DESC LIMIT 80;"
            )
            max_drid = 0
            for row in reversed(dispatches):
                rid = int(row.get("_rid") or 0)
                if rid > max_drid:
                    max_drid = rid
                self._cache_dispatch_row(row)

            seq_rows = self._query_sql(
                reader_kind, reader_exe,
                "SELECT COALESCE(MAX(sequence), 0) AS max_seq FROM messages;"
            )
            max_seq = int((seq_rows[0].get("max_seq") if seq_rows else 0) or 0)

            with self._lock:
                self._last_dispatch_rowid = max_drid
                self._last_sequence = max_seq
                self._primed = True
                self._last_error = ""
            return []

        # 2) 增量拉取：先同步近期 runs（轻量）再读增量 dispatch 与 message
        runs = self._query_sql(
            reader_kind, reader_exe,
            "SELECT id, objective, coordinator_handle, coordinator_orca_session_id "
            "FROM runs ORDER BY rowid DESC LIMIT 20;"
        )
        for r in runs:
            self._cache_run_row(r)

        events = []

        # 2a) 增量 dispatch_contexts -> dispatch 事件
        new_dispatches = self._query_sql(
            reader_kind, reader_exe,
            f"SELECT d.rowid AS _rid, d.id AS dispatch_id, d.run_id, d.task_id, "
            f"d.creator_orca_session_id, d.assignee_handle, d.assignee_orca_session_id, "
            f"d.created_at, w.start_options, t.task_title, t.display_name, substr(t.spec,1,120) AS spec "
            f"FROM dispatch_contexts d "
            f"LEFT JOIN worker_dispatches w ON w.dispatch_id = d.id "
            f"LEFT JOIN tasks t ON t.id = d.task_id "
            f"WHERE d.rowid > {int(self._last_dispatch_rowid)} "
            f"ORDER BY d.rowid ASC LIMIT 50;"
        )
        max_drid = self._last_dispatch_rowid
        for row in new_dispatches:
            rid = int(row.get("_rid") or 0)
            if rid > max_drid:
                max_drid = rid
            info = self._cache_dispatch_row(row)
            if not info:
                continue
            ts = info["created_at"]
            events.append({
                "id": f"orca-d-{info['dispatch_id']}",
                "from": info["coord_id"],
                "from_client": info["coord_client"],
                "from_title": info["coord_title"],
                "to": info["worker_id"],
                "to_client": info["worker_client"],
                "to_title": info["worker_title"],
                "chain_id": f"orca-{info['run_id'] or info['dispatch_id']}",
                "pass": 1,
                "reply_to": None,
                "replied_by": None,
                "require_reply": True,
                "channel": "orca_orch",
                "event_kind": "dispatch",
                "silent_voice": False,
                "state": "delivered",
                "reason": "Orca 编排派发 Worker",
                "preview": _short_preview(f"[Orca 派单] {info['task_title']}"),
                "created_at": round(ts, 3),
                "delivered_at": round(ts, 3),
                "replied_at": None,
            })

        # 2b) 增量 messages -> complete / alert / status 事件
        new_msgs = self._query_sql(
            reader_kind, reader_exe,
            f"SELECT sequence, id, type, from_handle, to_handle, subject, "
            f"substr(body,1,240) AS body, payload, created_at, delivered_at "
            f"FROM messages WHERE sequence > {int(self._last_sequence)} "
            f"ORDER BY sequence ASC LIMIT 60;"
        )
        max_seq = self._last_sequence
        for m in new_msgs:
            seq = int(m.get("sequence") or 0)
            if seq > max_seq:
                max_seq = seq
            ev = self._map_message_row(m)
            if ev:
                events.append(ev)

        with self._lock:
            self._last_dispatch_rowid = max_drid
            self._last_sequence = max_seq
            self._last_error = ""
        return events

    def _map_message_row(self, m):
        mtype = str(m.get("type") or "status").strip().lower()
        if mtype == "heartbeat":
            return None

        mid = str(m.get("id") or f"seq-{m.get('sequence')}").strip()
        subject = str(m.get("subject") or "").strip()
        body = str(m.get("body") or "").strip()
        if mtype == "status" and not (subject or body):
            return None

        payload_obj = {}
        raw_payload = m.get("payload")
        if isinstance(raw_payload, str) and raw_payload.strip():
            try:
                parsed = json.loads(raw_payload)
                if isinstance(parsed, dict):
                    payload_obj = parsed
            except Exception:
                pass
        elif isinstance(raw_payload, dict):
            payload_obj = raw_payload

        did_hint = str(payload_obj.get("dispatchId") or payload_obj.get("dispatch_id") or "").strip()
        from_h = str(m.get("from_handle") or m.get("from") or "").strip()
        to_h = str(m.get("to_handle") or m.get("to") or "").strip()

        from_id, from_client, from_title = self._resolve_endpoint(from_h, dispatch_id_hint=did_hint)
        to_id, to_client, to_title = self._resolve_endpoint(to_h, dispatch_id_hint=did_hint)
        if to_id == from_id:
            # 防止异常数据自环
            d = self._dispatches.get(did_hint)
            if d and d["coord_id"] != from_id:
                to_id, to_client, to_title = d["coord_id"], d["coord_client"], d["coord_title"]

        ts = parse_orca_timestamp(m.get("created_at"))
        del_ts = parse_orca_timestamp(m.get("delivered_at"), fallback=ts)

        if mtype == "worker_done":
            event_kind = "complete"
            state = "replied"
            silent_voice = False
            reason = "Orca Worker 完成汇报"
            reply_to = f"orca-d-{did_hint}" if did_hint else None
            replied_at = round(ts, 3)
            prefix = "[Orca 完成] "
        elif mtype in ("escalation", "decision_gate", "question"):
            event_kind = "alert"
            state = "delivered"
            silent_voice = False
            reason = f"Orca {mtype}"
            reply_to = None
            replied_at = None
            prefix = "[Orca 提醒] "
        elif mtype in ("dispatch", "handoff"):
            # dispatch_contexts 已发过对应派单事件时，避免同一派单重复播报
            event_kind = "dispatch"
            state = "delivered"
            silent_voice = bool(mtype == "dispatch" and did_hint and did_hint in self._dispatches)
            reason = f"Orca {mtype}"
            reply_to = None
            replied_at = None
            prefix = "[Orca 协作] "
        elif mtype == "merge_ready":
            event_kind = "complete"
            state = "replied"
            silent_voice = False
            reason = "Orca 分支就绪"
            reply_to = f"orca-d-{did_hint}" if did_hint else None
            replied_at = round(ts, 3)
            prefix = "[Orca 就绪] "
        else:  # status
            event_kind = "status"
            state = "delivered"
            silent_voice = True
            reason = "Orca 状态同步"
            reply_to = None
            replied_at = None
            prefix = "[Orca 状态] "

        preview_src = subject or body or mtype
        return {
            "id": f"orca-m-{mid}",
            "from": from_id,
            "from_client": from_client,
            "from_title": from_title,
            "to": to_id,
            "to_client": to_client,
            "to_title": to_title,
            "chain_id": f"orca-{did_hint or mid}",
            "pass": 2 if event_kind == "complete" else 1,
            "reply_to": reply_to,
            "replied_by": None,
            "require_reply": False,
            "channel": "orca_orch",
            "event_kind": event_kind,
            "silent_voice": silent_voice,
            "state": state,
            "reason": reason,
            "preview": _short_preview(prefix + preview_src),
            "created_at": round(ts, 3),
            "delivered_at": round(del_ts, 3),
            "replied_at": replied_at,
        }

    # ---------- Orca CLI 兜底轮询 ----------
    def _poll_orca_cli(self, reader_exe):
        runs, msgs = self._query_orca_cli(reader_exe)
        for r in runs:
            if isinstance(r, dict):
                self._cache_run_row(r)
        if not self._primed:
            max_seq = 0
            for m in msgs:
                if isinstance(m, dict):
                    s = int(m.get("sequence") or 0)
                    if s > max_seq:
                        max_seq = s
            with self._lock:
                self._last_sequence = max_seq
                self._primed = True
                self._last_error = ""
            return []

        events = []
        max_seq = self._last_sequence
        ordered = sorted(
            [m for m in msgs if isinstance(m, dict)],
            key=lambda x: int(x.get("sequence") or 0),
        )
        for m in ordered:
            seq = int(m.get("sequence") or 0)
            if seq <= self._last_sequence:
                continue
            if seq > max_seq:
                max_seq = seq
            ev = self._map_message_row(m)
            if ev:
                events.append(ev)

        with self._lock:
            self._last_sequence = max_seq
            self._last_error = ""
        return events

    # ---------- 主轮询入口 ----------
    def poll_once(self, force=False):
        """检查文件变更并拉取增量 Orca 协同事件；若绑定了 bus 则自动投影。"""
        if not self.is_enabled():
            return []
        sig = self._file_signature()
        if sig is None:
            return []
        if not force and self._primed and sig == self._last_sig:
            return []

        reader_kind, reader_exe = self._ensure_reader()
        if not reader_kind or not reader_exe:
            return []

        try:
            if reader_kind in ("sqlite3", "node"):
                events = self._poll_sql(reader_kind, reader_exe)
            elif reader_kind == "orca_cli":
                events = self._poll_orca_cli(reader_exe)
            else:
                events = []
            self._last_sig = sig
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)[:240]
            self._log(f"Orca 协同观测读取失败({reader_kind})：{exc}", "WARN")
            return []

        if events and self.bus is not None:
            try:
                added = self.bus.ingest_external_events(events)
                if added > 0:
                    with self._lock:
                        self._events_ingested += added
            except Exception as exc:
                with self._lock:
                    self._last_error = f"注入总线失败: {exc}"[:240]
                self._log(f"Orca 事件注入 AgentBus 失败：{exc}", "WARN")
        return events
