"""A small Meko client: MCP tools over Streamable HTTP, standard library only.

Meko Cloud: https://mcp.mekodata.ai/mcp with `Authorization: Bearer mko_tkn_...`
and a User-Agent header (Meko rejects requests without one).

Every tool call is timed and reported to `on_call` hooks, which is how the
desk builds its decision traces: each trace step is a real Meko call.
"""
from __future__ import annotations

import hashlib
import base64
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable

MEKO_CLOUD_MCP = "https://mcp.mekodata.ai/mcp"
USER_AGENT = "fineprint/0.1 (+https://github.com/lutimize/fineprint-desk)"
PROTOCOL_VERSION = "2025-06-18"


class MekoError(Exception):
    def __init__(self, code: str, detail: str = "", tool: str = ""):
        super().__init__(f"{tool or 'meko'}: {code}: {detail}".strip())
        self.code = code
        self.detail = detail
        self.tool = tool


def parse_sse(body: str) -> list[dict]:
    """Return the JSON-RPC messages carried in a text/event-stream body."""
    out, data = [], []
    for line in body.splitlines() + [""]:
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif line == "" and data:
            try:
                out.append(json.loads("\n".join(data)))
            except json.JSONDecodeError:
                pass
            data = []
    return out


def encode_multipart(fields: dict, filename: str, content: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = "fineprint" + uuid.uuid4().hex
    parts = []
    for k, v in (fields or {}).items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode() + content + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class HttpTransport:
    """JSON-RPC over MCP Streamable HTTP. Accepts JSON or SSE replies and keeps
    an Mcp-Session-Id when the server hands one out."""

    def __init__(self, url: str, token: str | None, timeout: float = 60.0, client_header: str | None = None):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.session_id: str | None = None
        self.client_header = client_header
        self._next_id = 0

    def _headers(self) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    def _post(self, payload: dict) -> tuple[int, str, str, dict]:
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode(), headers=self._headers(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read().decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code in (401, 403):
                raise MekoError("unauthorized", f"HTTP {e.code}: check MEKO_API_KEY") from None
            raise MekoError(f"http_{e.code}", body[:300]) from None
        except urllib.error.URLError as e:
            raise MekoError("unreachable", str(e.reason)) from None

    def rpc(self, method: str, params: dict | None = None, notify: bool = False) -> Any:
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            self._next_id += 1
            payload["id"] = self._next_id
        status, ctype, body, headers = self._post(payload)
        sid = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        if notify:
            return None
        msgs = parse_sse(body) if "text/event-stream" in ctype else ([json.loads(body)] if body.strip() else [])
        for m in msgs:
            if m.get("id") == payload["id"]:
                if "error" in m:
                    err = m["error"]
                    raise MekoError(f"rpc_{err.get('code')}", str(err.get("message", "")))
                return m.get("result")
        raise MekoError("no_reply", f"{method}: no JSON-RPC reply (HTTP {status})")

    def upload(self, url: str, fields: dict, filename: str, content: bytes, content_type: str) -> None:
        body, ctype = encode_multipart(fields, filename, content, content_type)
        req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype, "User-Agent": USER_AGENT}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                r.read()
        except urllib.error.HTTPError as e:
            raise MekoError(f"upload_http_{e.code}", e.read().decode("utf-8", "replace")[:300]) from None


def _loads(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


class MekoClient:
    def __init__(self, transport):
        self.t = transport
        self._ready = False
        self.on_call: list[Callable[[dict], None]] = []
        self.tools: list[str] = []
        self.server_info: dict = {}
        # Meko Cloud nests every tool call under a stored conversation and refuses
        # calls that carry none ("conversation_id_required"), so one is made on
        # first use and filled in for every tool whose schema takes it.
        self.conversation_id: str | None = None
        self._accepts_conv: set[str] = set()
        self._booting_conv = False

    # --- protocol -------------------------------------------------------
    def connect(self) -> None:
        if self._ready:
            return
        res = self.t.rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "fineprint", "version": "0.1.0"},
        }) or {}
        self.server_info = res.get("serverInfo", {})
        try:
            self.t.rpc("notifications/initialized", None, notify=True)
        except MekoError:
            pass
        self._ready = True
        self.list_tools()

    def list_tools(self) -> list[str]:
        self.connect()
        res = self.t.rpc("tools/list", {}) or {}
        tools = res.get("tools", [])
        self.tools = [t.get("name") for t in tools]
        self._accepts_conv = {t["name"] for t in tools
                              if t.get("name") and "conversation_id" in (((t.get("inputSchema") or {})
                                                                          .get("properties")) or {})}
        return self.tools

    def accepts_conversation(self, tool: str) -> bool:
        return tool in self._accepts_conv

    def trace_conversation(self) -> str | None:
        """The conversation every call is nested under. Made once, then reused."""
        if self.conversation_id is None and self._accepts_conv and not self._booting_conv:
            self._booting_conv = True
            try:
                res = self.call("conversation_create", title="Fine Print desk", session_id="fineprint-desk")
                if isinstance(res, dict):
                    self.conversation_id = res.get("id") or res.get("conversation_id")
            finally:
                self._booting_conv = False
        return self.conversation_id

    def call(self, tool: str, **args) -> Any:
        self.connect()
        args = {k: v for k, v in args.items() if v is not None}
        if self.accepts_conversation(tool) and not args.get("conversation_id"):
            cid = self.trace_conversation()
            if cid:
                args["conversation_id"] = cid
        if isinstance(args.get("metadata"), dict):
            # Meko Cloud's legacy paths want metadata as a JSON string ("metadata must be a valid JSON string")
            args["metadata"] = json.dumps(args["metadata"], ensure_ascii=False)
        t0 = time.perf_counter()
        ok, code, reply = True, "", None
        try:
            res = self.t.rpc("tools/call", {"name": tool, "arguments": args}) or {}
            texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
            text = texts[0] if texts else ""
            sc = res.get("structuredContent")
            if not text and isinstance(sc, dict) and "result" in sc:
                text = sc["result"] if isinstance(sc["result"], str) else json.dumps(sc["result"])
            reply = _loads(text)
            if res.get("isError"):
                ok, code = False, "tool_error"
                raise MekoError("tool_error", str(text)[:300], tool)
            if isinstance(reply, dict) and "error" in reply and isinstance(reply.get("error"), str):
                ok, code = False, reply["error"]
                raise MekoError(reply["error"], str(reply.get("detail", "")), tool)
            if isinstance(reply, str) and reply.startswith("Error:"):
                ok, code = False, "error"
                raise MekoError("error", reply, tool)
            return reply
        except MekoError as e:
            ok, code = False, e.code
            raise
        finally:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            event = {"tool": tool, "args": _summarize_args(args), "ms": ms, "ok": ok, "error": code,
                     "counts": _counts(reply), "ids": _ids(reply)}
            for hook in self.on_call:
                hook(event)

    # --- helpers --------------------------------------------------------
    def ensure_datapack(self, name: str, description: str = "") -> str:
        found = self.call("datapack_list", query=name)
        rows = found if isinstance(found, list) else (found.get("datapacks", []) if isinstance(found, dict) else [])
        for row in rows:
            if row.get("datapack_name") == name or row.get("name") == name:
                return row.get("datapack_id") or row.get("id")
        made = self.call("datapack_create", name=name)
        dp = made.get("datapack_id") or made.get("id")
        if description:
            try:
                self.call("datapack_update", datapack_id=dp, description=description)
            except MekoError:
                pass
        return dp

    def upload_knowledge(self, datapack_id: str, filename: str, content: bytes, content_type: str = "text/markdown",
                         wait_s: float = 120.0, agent_id: str | None = None) -> dict:
        digest = hashlib.sha256(content).hexdigest()
        ticket = self.call("knowledgebase_upload_document", datapack_id=datapack_id, filename=filename,
                           size=len(content), content_hash=digest,
                           content_head_base64=base64.b64encode(content[:3072]).decode())
        if ticket.get("already_uploaded"):
            return {"state": "completed", "already_uploaded": True, "key": ticket.get("key")}
        self.t.upload(ticket["url"], ticket.get("fields") or {}, filename, content, content_type)
        key = ticket.get("key")
        deadline = time.time() + wait_s
        status: dict = {}
        while time.time() < deadline:
            status = self.call("knowledgebase_document_status", datapack_id=datapack_id, document_key=key)
            if status.get("state") in ("completed", "failed", "abandoned", "oversized"):
                break
            time.sleep(2)
        return {"key": key, **status}


def _summarize_args(args: dict) -> dict:
    out = {}
    for k, v in args.items():
        if k.endswith("_base64"):
            out[k] = f"<{len(v)} chars>"
        elif isinstance(v, str) and len(v) > 160:
            out[k] = v[:157] + "..."
        else:
            out[k] = v
    return out


def _counts(reply: Any) -> dict:
    if not isinstance(reply, dict):
        return {"items": len(reply)} if isinstance(reply, list) else {}
    res = reply.get("results")
    if isinstance(res, dict):  # context_search buckets
        c = {}
        for k in ("memory", "knowledge_base"):
            if isinstance(res.get(k), list):
                c[k] = len(res[k])
        conv = res.get("conversation")
        if isinstance(conv, dict) and isinstance(conv.get("hits"), list):
            c["conversation"] = len(conv["hits"])
        return c
    if isinstance(res, list):
        return {"results": len(res)}
    return {}


def _ids(reply: Any) -> list[str]:
    ids: list[str] = []
    if not isinstance(reply, dict):
        return ids
    res = reply.get("results")
    buckets = []
    if isinstance(res, dict):
        buckets = [res.get("memory") or [], res.get("knowledge_base") or []]
    elif isinstance(res, list):
        buckets = [res]
    for b in buckets:
        for r in b:
            if isinstance(r, dict) and r.get("id"):
                ids.append(str(r["id"]))
    for k in ("artifact_id", "content_hash", "message_id", "conversation_id", "datapack_id"):
        if isinstance(reply.get(k), str):
            ids.append(reply[k])
    return ids[:20]


def client_from_env(state_dir: str) -> MekoClient:
    """MEKO_API_KEY set: Meko Cloud (or MEKO_MCP_URL). Otherwise the local
    in-process stand-in, saved under state_dir (offline tests only)."""
    key = os.environ.get("MEKO_API_KEY", "").strip()
    url = os.environ.get("MEKO_MCP_URL", "").strip() or MEKO_CLOUD_MCP
    if key or os.environ.get("MEKO_MCP_URL"):
        return MekoClient(HttpTransport(url, key or None))
    from .fake import FakeMeko, InProcessTransport
    return MekoClient(InProcessTransport(FakeMeko(os.path.join(state_dir, "offline_meko.json"))))


def is_offline(client: MekoClient) -> bool:
    return type(client.t).__name__ == "InProcessTransport"
