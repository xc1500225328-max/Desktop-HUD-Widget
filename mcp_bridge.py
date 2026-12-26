#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
桌面仪表 · 零依赖 MCP 互通桥接服务（stdio JSON-RPC 2.0）

把本机任意支持 MCP 的 Agent（Claude Code / Antigravity / Codex / DeepSeek Harness /
Cursor / TRAE / WorkBuddy / OpenCode 等）连到桌面仪表中心服务（默认 http://127.0.0.1:8780）。

特点：
- 纯 Python 标准库，零第三方依赖
- 强制绕过系统代理直连 127.0.0.1，避免代理软件拦截本机请求
- 自动识别发送方身份（_meta / 环境变量 / register_session），防模型串台
- 每次调用自动向中心总线签到，让其他 Agent 看到当前会话为实时可达
"""

import argparse
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_PORT = 8780
DEFAULT_HEARTBEAT_SEC = 120.0
BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))


def _read_server_port():
    """读取 server.py 落盘的实跑端口。

    server.py 在配置端口被占用时会自动回退（例如 8780 被别的程序占用时改用后续端口），
    真实端口写在同目录的 server.port 里。桥接若不读取实跑端口、退回到旧默认值，就会永久连不上，
    进而让 list_sessions / 跨 Agent 消息 / 星轨全部失效。
    """
    try:
        with open(os.path.join(BRIDGE_DIR, "server.port"), "r", encoding="utf-8") as f:
            port = int(f.read().strip())
        if 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return None


def _read_config_port():
    """退回 config.json 里配置的端口。"""
    try:
        with open(os.path.join(BRIDGE_DIR, "config.json"), "r", encoding="utf-8-sig") as f:
            port = int(json.load(f).get("port") or 0)
        if 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return None


def resolve_api(override=None):
    """端点解析顺序：显式参数 > 环境变量 > server.port > config.json > 8780。"""
    for cand in (override, os.environ.get("DESKTOP_DASHBOARD_API")):
        text = str(cand or "").strip()
        if text:
            return text.rstrip("/"), "explicit"
    port = _read_server_port()
    if port:
        return f"http://127.0.0.1:{port}", "server.port"
    port = _read_config_port()
    if port:
        return f"http://127.0.0.1:{port}", "config.json"
    return f"http://127.0.0.1:{DEFAULT_PORT}", "default"


DEFAULT_API = resolve_api()[0]
PROTOCOL_VERSION = "2024-11-05"

# 明确禁用系统代理，防止 127.0.0.1 被系统代理拦截
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class BridgeState:
    def __init__(self, api, default_client=None, default_session=None, pinned=False, heartbeat_sec=DEFAULT_HEARTBEAT_SEC):
        self.api = api.rstrip("/")
        # pinned=True 表示端点由用户显式指定（--api / 环境变量），不再自动重定位
        self.pinned = pinned
        self.registered_id = default_session
        self.registered_client = default_client
        self.heartbeat_sec = max(0.0, float(heartbeat_sec or 0.0))
        self._hb_lock = threading.Lock()
        self._hb_stop = threading.Event()
        self._hb_thread = None
        self._hb_identity = (None, None)

    def _relocate(self):
        """仪表重启后端口可能变化，按 server.port 重新定位一次端点。

        MCP 桥接进程常驻在 Agent 一侧，仪表换端口重启后它会一直连着旧端口，
        表现为「所有工具都超时」。这里在连接失败时重新读取真实端口并改址重试。
        """
        if self.pinned:
            return False
        api, source = resolve_api(None)
        if source == "explicit" or api == self.api:
            return False
        self.api = api
        return True

    def http_json(self, method, path, body=None, timeout=15.0):
        for attempt in (0, 1):
            res = self._http_once(method, path, body, timeout)
            # 连接失败（status 0）才尝试重定位，业务错误原样返回
            if res[0] != 0 or attempt == 1 or not self._relocate():
                return res
        return res

    def _http_once(self, method, path, body=None, timeout=15.0):
        url = self.api + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except Exception:
                return exc.code, {"error": raw or f"HTTP {exc.code}"}
        except Exception as exc:
            return 0, {
                "error": f"无法连接桌面仪表服务 {self.api}（请先启动 server.py 或 widget-host.exe）：{exc}"
            }

    def detect_caller(self, params):
        """
        自动识别当前调用 MCP 的 Agent 会话身份，优先级：
        1. MCP 请求 _meta（Antigravity conversation_id / Codex threadId 等，精确到单次调用）
        2. 显式 register_session 注册或 --session 参数指定的身份（避免被父进程继承的环境变量覆盖）
        3. 客户端注入的会话环境变量（CLAUDE_CODE_SESSION_ID / DSH_SESSION_ID / CODEX_THREAD_ID / ANTIGRAVITY_CONVERSATION_ID）
        """
        meta = params.get("_meta") if isinstance(params, dict) else None
        if isinstance(meta, dict):
            ag_conv = meta.get("antigravity.google/conversation_id") or meta.get("conversation_id")
            if ag_conv:
                return f"antigravity:{ag_conv}", "antigravity"
            codex_tid = meta.get("threadId") or meta.get("thread_id")
            if codex_tid:
                return f"codex:{codex_tid}", "codex"
            dsh_sid = meta.get("deepseek.session_id") or meta.get("dshSessionId")
            if dsh_sid:
                return f"deepseek:{dsh_sid}", "deepseek"
            cb_sid = meta.get("codebuddy.session_id") or meta.get("codebuddySessionId")
            if cb_sid:
                return f"codebuddy:{cb_sid}", "codebuddy"
            db_sid = meta.get("doubao.session_id") or meta.get("doubaoSessionId")
            if db_sid:
                return f"doubao:{db_sid}", "doubao"
            generic_sid = meta.get("sessionId") or meta.get("session_id")
            if generic_sid:
                client = str(meta.get("client") or self.registered_client or "custom").lower()
                sid = str(generic_sid)
                return (sid if ":" in sid else f"{client}:{sid}"), client

        if self.registered_id:
            client = self.registered_client or (
                self.registered_id.split(":", 1)[0] if ":" in self.registered_id else "custom"
            )
            full = self.registered_id if ":" in self.registered_id else f"{client}:{self.registered_id}"
            return full, client

        env_pairs = (
            ("CLAUDE_CODE_SESSION_ID", "claude"),
            ("CODEBUDDY_SESSION_ID", "codebuddy"),
            ("DOUBAO_SESSION_ID", "doubao"),
            ("DSH_SESSION_ID", "deepseek"),
            ("CODEX_THREAD_ID", "codex"),
            ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
            ("DESKTOP_DASHBOARD_AGENT_ID", os.environ.get("DESKTOP_DASHBOARD_CLIENT", "custom")),
        )
        for env_key, client in env_pairs:
            val = (os.environ.get(env_key) or "").strip()
            if val:
                full = val if ":" in val else f"{client}:{val}"
                return full, client

        return None, self.registered_client

    def resolve_startup_identity(self, init_params=None):
        """解析 initialize 阶段的签到身份（不覆盖显式 register_session / _meta 逻辑）。"""
        caller_id, caller_client = self.detect_caller(init_params if isinstance(init_params, dict) else {})
        if caller_id:
            return caller_id, caller_client or self.registered_client or "custom"
        client = str(self.registered_client or "").strip().lower()
        if not client and isinstance(init_params, dict):
            cinfo = init_params.get("clientInfo")
            if isinstance(cinfo, dict) and cinfo.get("name"):
                raw = str(cinfo["name"]).strip().lower()
                for cand in ("antigravity", "claude", "codex", "codebuddy", "deepseek", "doubao", "cursor", "trae"):
                    if cand in raw:
                        client = cand
                        break
                if not client:
                    client = "custom"
        if not client:
            return None, None
        return f"{client}:mcp-{os.getpid()}", client

    def touch_registration(self, caller_id, caller_client, title=None):
        if not caller_id:
            return
        with self._hb_lock:
            self._hb_identity = (caller_id, caller_client or self.registered_client or "custom")
        payload = {
            "session_id": caller_id,
            "client": caller_client or "custom",
            "project": os.getcwd(),
            "pid": os.getpid(),
        }
        if title:
            payload["title"] = title
        try:
            self.http_json("POST", "/api/msg/register", payload, timeout=2.0)
        except Exception:
            pass

    def start_heartbeat(self, init_params=None):
        """在 initialize 后异步触发首次签到，并启动后台守护心跳线程（默认 120s 续期）。"""
        cid, cclient = self.resolve_startup_identity(init_params)
        if not cid:
            return
        with self._hb_lock:
            self._hb_identity = (cid, cclient)
            if self._hb_thread is not None and self._hb_thread.is_alive():
                return
            self._hb_stop.clear()

            def _beat():
                # 首次签到异步执行，绝不阻塞 initialize 握手返回
                init_title = f"{cclient} MCP 桥接" if ":mcp-" in cid else None
                self.touch_registration(cid, cclient, title=init_title)
                if self.heartbeat_sec <= 0:
                    return
                while not self._hb_stop.wait(self.heartbeat_sec):
                    with self._hb_lock:
                        cur_id, cur_client = self._hb_identity
                    if self.registered_id:
                        cur_id = self.registered_id
                        cur_client = self.registered_client or cur_client
                    if cur_id:
                        t_label = f"{cur_client} MCP 桥接" if ":mcp-" in str(cur_id) else None
                        self.touch_registration(cur_id, cur_client, title=t_label)

            t = threading.Thread(target=_beat, name="mcp-bridge-heartbeat", daemon=True)
            self._hb_thread = t
            t.start()

    def stop_heartbeat(self):
        self._hb_stop.set()
        with self._hb_lock:
            t = self._hb_thread
        if t is not None and t.is_alive():
            try:
                t.join(timeout=0.5)
            except Exception:
                pass


TOOLS = [
    {
        "name": "list_sessions",
        "description": (
            "列出本机桌面仪表发现和已连接的全部 Agent 会话（Claude Code、Antigravity、Codex、"
            "DeepSeek Harness、豆包、自定义脚本及预留客户端）：返回 id、client、title、project、"
            "status、reachable、channel、unread 与 self（是否为你自己的会话）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "active_only": {
                    "type": "boolean",
                    "description": "为 true 时仅返回未结束或有未读消息的活跃会话，默认 false。",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "send_message",
        "description": (
            "向本机另一个 Agent 会话发送一条完整消息（默认排队 queue，不打断对方当前轮次）。"
            "先用 list_sessions 查目标 id。回复收到的消息时传 reply_to（可省略 to，自动回给原发送方）。"
            "建议把完整上下文/任务一次说完，避免拆成多条零碎消息；连续自动互发默认上限 10 次以防死循环。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "string",
                    "description": "目标会话 id（来自 list_sessions）；传了 reply_to 时可省略。",
                },
                "text": {
                    "type": "string",
                    "description": "要发送的完整消息正文。",
                },
                "reply_to": {
                    "type": "string",
                    "description": "如果是回复收到的消息，填入原消息 id（例如 m-xxxxxxxxxxxx）。",
                },
                "require_reply": {
                    "type": "boolean",
                    "description": "为 true 时会在消息末尾附带提示，要求对方处理完后用 reply_to 回复。",
                },
                "delivery": {
                    "type": "string",
                    "enum": ["queue", "steer"],
                    "description": "投递方式，默认 queue（排队不打断）。",
                },
                "call_id": {
                    "type": "string",
                    "description": "可选幂等请求 ID；不传则由桥接自动生成，防止超时重复发送。",
                },
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "check_inbox",
        "description": (
            "检查并领取发给当前会话的跨 Agent 消息。支持 wait_sec（0~30 秒）短等待，便于发出请求后等待对方回信。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "peek": {
                    "type": "boolean",
                    "description": "为 true 时只查看不标为已领取；默认 false（领取并标为 delivered）。",
                },
                "wait_sec": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 30,
                    "description": "收件箱为空时最多等待多少秒（0~30），默认 0。",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_sent_messages",
        "description": "查看当前会话通过桌面仪表发出的历史消息与回执状态（queued / delivered / replied / expired），超时不确定是否发出时先查此接口避免重发。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "返回条数，默认 20。"},
                "since": {"type": "number", "description": "仅返回该 Unix 时间戳（秒或毫秒）之后发送的消息。"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "register_session",
        "description": "当客户端未自动透传会话 ID 时，主动向桌面仪表注册当前会话名称与工作目录，便于其他 Agent 发现和回信。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "client": {
                    "type": "string",
                    "description": "客户端标识，如 claude / antigravity / codex / deepseek / cursor / trae / custom。",
                },
                "session_id": {
                    "type": "string",
                    "description": "自定义会话标识（如项目名或任务名）。",
                },
                "title": {
                    "type": "string",
                    "description": "一句话说明当前会话在做什么。",
                },
                "project": {
                    "type": "string",
                    "description": "当前项目目录，默认取工作目录。",
                },
            },
            "required": ["client", "session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dispatch_task",
        "description": (
            "通过本机 CLI 自动唤醒并派发任务给 Antigravity（agy）/ Codex / Claude Code / CodeBuddy / DeepSeek Harness（DSH）/ 豆包 CLI，"
            "自动透传会话 ID、记录星轨与实时消息流（豆包 CLI 默认走 ACP 模式自动注入 desktop-dashboard MCP 实现全双工互通），"
            "并在执行完毕后回传结果。支持 wait_sec（0~60 秒）同步等待结果，超时未完成则转为异步回信到收件箱。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "client": {
                    "type": "string",
                    "enum": ["antigravity", "codex", "claude", "codebuddy", "deepseek", "doubao"],
                    "description": "目标 CLI 客户端：antigravity / codex / claude / codebuddy / deepseek / doubao。",
                },
                "text": {
                    "type": "string",
                    "description": "要派发的完整任务提示词。",
                },
                "folder": {
                    "type": "string",
                    "description": "可选：工作目录路径，默认使用桌面仪表目录或当前工作目录。",
                },
                "model": {
                    "type": "string",
                    "description": "可选：指定模型名（留空则使用该客户端默认模型）。",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "可选：Antigravity / Codex / 豆包 推理档位，Antigravity 与 Codex 默认 low，豆包默认 medium。",
                },
                "wait_sec": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 60,
                    "description": "最多同步等待多少秒（0~60），默认 30；为 0 立即后台异步执行。",
                },
                "timeout_sec": {
                    "type": "number",
                    "minimum": 15,
                    "maximum": 300,
                    "description": "子进程总超时时间（秒），默认 120。",
                },
            },
            "required": ["client", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_clients",
        "description": "查看桌面仪表支持及预留的全部 Agent 客户端适配器与能力清单。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


PIGGYBACK_TOOLS = {
    "register_session",
    "list_sessions",
    "send_message",
    "list_sent_messages",
    "dispatch_task",
}


def _attach_pending_inbox(state, caller_id, res):
    """在非 check_inbox 工具成功返回时顺带领取当前会话待领消息，避免回信长期卡在 queued。"""
    if not caller_id or res.get("isError") or not isinstance(res.get("data"), dict):
        return
    try:
        qs = urllib.parse.urlencode({"recipient": caller_id})
        code, inbox = state.http_json("GET", "/api/msg/inbox?" + qs, timeout=2.0)
        if code == 200 and isinstance(inbox, dict) and inbox.get("count", 0) > 0:
            res["data"]["_inbox_delivered"] = inbox.get("messages") or []
            res["data"]["_inbox_notice"] = (
                f"已顺带自动签收 {inbox['count']} 条发给当前会话的跨 Agent 消息，请查看 _inbox_delivered。"
            )
    except Exception:
        pass


def _dispatch_tool(state, name, args, caller_id, caller_client):
    if name == "register_session":
        client = str(args.get("client") or "custom").strip().lower()
        sid = str(args.get("session_id") or "").strip()
        if not sid:
            return {"isError": True, "data": {"error": "session_id 不能为空"}}
        state.registered_client = client
        state.registered_id = sid if ":" in sid else f"{client}:{sid}"
        code, data = state.http_json("POST", "/api/msg/register", {
            "client": client,
            "session_id": state.registered_id,
            "title": args.get("title") or sid,
            "project": args.get("project") or os.getcwd(),
            "pid": os.getpid(),
        })
        return {"isError": code != 200, "data": data}

    if caller_id:
        state.touch_registration(caller_id, caller_client)

    if name == "list_sessions":
        q = {}
        if caller_id:
            q["caller"] = caller_id
        if args.get("active_only"):
            q["active_only"] = "1"
        qs = ("?" + urllib.parse.urlencode(q)) if q else ""
        code, data = state.http_json("GET", "/api/msg/sessions" + qs)
        return {"isError": code != 200, "data": data}

    if name == "send_message":
        body = {
            "to": args.get("to"),
            "text": args.get("text"),
            "reply_to": args.get("reply_to"),
            "require_reply": args.get("require_reply"),
            "delivery": args.get("delivery") or "queue",
            "call_id": args.get("call_id") or ("mcp-" + uuid.uuid4().hex[:16]),
            "caller": caller_id,
            "caller_client": caller_client,
        }
        code, data = state.http_json("POST", "/api/msg/send", body, timeout=20.0)
        return {"isError": code not in (200, 400), "data": data}

    if name == "check_inbox":
        if not caller_id:
            return {
                "isError": True,
                "data": {"error": "未能自动识别当前会话 ID，请先调用 register_session(client, session_id)"},
            }
        wait_sec = float(args.get("wait_sec") or 0.0)
        q = {"recipient": caller_id}
        if args.get("peek"):
            q["peek"] = "1"
        if wait_sec > 0:
            q["wait"] = str(min(30.0, wait_sec))
        code, data = state.http_json("GET", "/api/msg/inbox?" + urllib.parse.urlencode(q),
                                     timeout=max(10.0, wait_sec + 5.0))
        return {"isError": code != 200, "data": data}

    if name == "list_sent_messages":
        q = {"limit": str(int(args.get("limit") or 20))}
        if caller_id:
            q["caller"] = caller_id
        if args.get("since") is not None:
            q["since"] = str(args["since"])
        code, data = state.http_json("GET", "/api/msg/sent?" + urllib.parse.urlencode(q))
        return {"isError": code != 200, "data": data}

    if name == "dispatch_task":
        wait_sec = float(args.get("wait_sec") if args.get("wait_sec") is not None else 30.0)
        body = {
            "client": args.get("client"),
            "text": args.get("text"),
            "folder": args.get("folder") or os.getcwd(),
            "model": args.get("model"),
            "effort": args.get("effort"),
            "wait_sec": wait_sec,
            "timeout_sec": args.get("timeout_sec"),
            "caller": caller_id,
            "caller_client": caller_client,
        }
        code, data = state.http_json(
            "POST", "/api/msg/start", body, timeout=max(25.0, min(60.0, wait_sec) + 15.0)
        )
        return {"isError": code not in (200, 400), "data": data}

    if name == "list_clients":
        code, data = state.http_json("GET", "/api/clients")
        return {"isError": code != 200, "data": data}

    return {"isError": True, "data": {"error": f"未知工具：{name}"}}


def handle_tool_call(state, params):
    name = params.get("name")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        args = {}

    caller_id, caller_client = state.detect_caller(params)
    res = _dispatch_tool(state, name, args, caller_id, caller_client)
    if name in PIGGYBACK_TOOLS:
        effective_caller = caller_id or state.registered_id
        _attach_pending_inbox(state, effective_caller, res)
    return res


def write_rpc(obj):
    raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def main():
    ap = argparse.ArgumentParser(description="桌面仪表 MCP 互通桥接服务")
    ap.add_argument("--api", default=None,
                    help="桌面仪表服务地址（留空则自动读取 server.port / config.json）")
    ap.add_argument("--client", default=os.environ.get("DESKTOP_DASHBOARD_CLIENT") or None,
                    help="可选：默认客户端标识（claude/antigravity/codex/deepseek 等）")
    ap.add_argument("--session", default=None, help="可选：默认会话 ID")
    env_hb = os.environ.get("DESKTOP_DASHBOARD_HEARTBEAT_SEC", "").strip()
    try:
        default_hb = float(env_hb) if env_hb else DEFAULT_HEARTBEAT_SEC
    except ValueError:
        default_hb = DEFAULT_HEARTBEAT_SEC
    ap.add_argument("--heartbeat", type=float, default=default_hb,
                    help="可选：后台签到保活间隔秒数（默认 120，设为 0 关闭）")
    args = ap.parse_args()

    api, _source = resolve_api(args.api)
    # 只有用户显式给了 --api 或环境变量时才锁定端点，否则允许运行期跟随 server.port
    pinned = bool(str(args.api or "").strip() or os.environ.get("DESKTOP_DASHBOARD_API", "").strip())
    state = BridgeState(
        api,
        default_client=args.client,
        default_session=args.session,
        pinned=pinned,
        heartbeat_sec=args.heartbeat,
    )

    try:
        for raw_line in sys.stdin.buffer:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue

            req_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") or {}

            # 通知类消息没有 id，不回复
            if req_id is None:
                continue

            if method == "initialize":
                client_proto = params.get("protocolVersion") or PROTOCOL_VERSION
                state.start_heartbeat(params)
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "desktop-dashboard", "version": "2.0.0"},
                    },
                })
            elif method == "ping":
                write_rpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                write_rpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                res = handle_tool_call(state, params)
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res["data"], ensure_ascii=False, indent=2)}],
                        "isError": bool(res["isError"]),
                    },
                })
            else:
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                })
    finally:
        state.stop_heartbeat()


if __name__ == "__main__":
    main()
