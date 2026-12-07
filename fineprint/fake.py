"""An offline stand-in for Meko, for tests and for trying the CLI without an
account. It implements only the tools Fine Print calls, with the reply shapes
documented in Meko's own API reference (yugabyte/meko, src/meko/docs/api.md).

It is NOT Meko: search is a plain TF-IDF cosine, there is no memory
extraction, no reranker and no portal. The demo video runs against Meko Cloud.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

WORD = re.compile(r"[a-z0-9]+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _tokens(text: str) -> list[str]:
    return WORD.findall((text or "").lower())


class FakeMeko:
    def __init__(self, path: str | None = None):
        self.path = path
        self.lock = threading.RLock()
        self.db: dict = {"datapacks": {}, "uploads": {}}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.db = json.load(f)
        if not self.db["datapacks"]:
            self._create_dp("default")

    # --- storage --------------------------------------------------------
    def _save(self) -> None:
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.db, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def _create_dp(self, name: str) -> dict:
        dp_id = uuid.uuid4().hex
        dp = {"datapack_id": dp_id, "datapack_name": name, "description": "", "created_at": _now(),
              "memories": [], "chunks": [], "documents": {}, "conversations": {}, "artifacts": {}}
        self.db["datapacks"][dp_id] = dp
        return dp

    def _dp(self, args: dict) -> dict:
        dp_id = args.get("datapack_id")
        if not dp_id:
            for dp in self.db["datapacks"].values():
                if dp["datapack_name"] == "default":
                    return dp
            raise _Err("datapack_id_required")
        dp = self.db["datapacks"].get(dp_id)
        if not dp:
            raise _Err("datapack_access_denied")
        return dp

    # --- search ---------------------------------------------------------
    @staticmethod
    def _rank(query: str, docs: list[tuple[Any, str]]) -> list[tuple[Any, float]]:
        q = _tokens(query)
        if not q or not docs:
            return []
        toks = [_tokens(t) for _, t in docs]
        n = len(docs)
        df: dict[str, int] = {}
        for ts in toks:
            for w in set(ts):
                df[w] = df.get(w, 0) + 1

        def vec(ts):
            tf: dict[str, float] = {}
            for w in ts:
                tf[w] = tf.get(w, 0) + 1
            return {w: c * (math.log((n + 1) / (df.get(w, 0) + 1)) + 1) for w, c in tf.items()}

        qv = vec(q)
        qn = math.sqrt(sum(v * v for v in qv.values())) or 1
        out = []
        for (item, _), ts in zip(docs, toks):
            dv = vec(ts)
            dn = math.sqrt(sum(v * v for v in dv.values())) or 1
            cos = sum(qv[w] * dv.get(w, 0) for w in qv) / (qn * dn)
            out.append((item, cos))
        out.sort(key=lambda x: -x[1])
        return out

    def _memory_hits(self, dp, query, limit):
        hits = []
        for m, cos in self._rank(query, [(m, m["memory"]) for m in dp["memories"]]):
            if cos < 0.2:
                continue
            hits.append({**{k: m[k] for k in ("id", "memory", "created_at", "agent_id", "metadata")},
                         "hash": hashlib.md5(m["memory"].encode()).hexdigest(), "score": round(min(1.0, cos * 1.25), 4),
                         "raw_similarity_score": round(cos, 4), "updated_at": m["created_at"], "user_id": "local",
                         "run_id": m.get("run_id"), "role": "user"})
            if len(hits) >= limit:
                break
        return hits

    def _kb_hits(self, dp, query, limit):
        ranked = self._rank(query, [(c, c["chunk_text"]) for c in dp["chunks"]])
        hits = []
        for i, (c, cos) in enumerate(ranked):
            # Meko keeps embedding matches within cosine distance 0.6; TF-IDF
            # cosines run much lower than embedding cosines, so the stand-in is looser.
            if 1 - cos > 0.95 and hits:
                break
            hits.append({"id": c["id"], "chunk_text": c["chunk_text"], "document_id": c["document_id"],
                         "metadata_filters": c.get("metadata_filters", {}), "distance": round(1 - cos, 4),
                         "match_type": "hybrid", "rank": i + 1})
            if len(hits) >= limit:
                break
        return hits

    # --- dispatch -------------------------------------------------------
    def handle(self, tool: str, args: dict) -> Any:
        with self.lock:
            fn = getattr(self, "t_" + tool, None)
            if fn is None:
                raise KeyError(tool)
            try:
                out = fn(args)
            except _Err as e:
                return {"error": e.code, "detail": e.detail}
            self._save()
            return out

    TOOLS = ["context_search", "memory_add", "memory_search", "memory_get_all", "memory_promote",
             "conversation_create", "conversation_add_message", "conversation_get", "conversation_list",
             "datapack_list", "datapack_create", "datapack_update", "datapack_describe", "datapack_metrics",
             "knowledgebase_search", "knowledgebase_upload_document", "knowledgebase_document_status",
             "artifact_put", "artifact_get"]

    def t_datapack_list(self, a):
        rows = [{"datapack_id": d["datapack_id"], "datapack_name": d["datapack_name"], "description": d["description"],
                 "grant": "owner", "user_id": "local", "created_at": d["created_at"], "updated_at": d["created_at"]}
                for d in self.db["datapacks"].values()]
        if a.get("query"):
            rows = [r for r in rows if a["query"].lower() in r["datapack_name"].lower()]
        return rows[::-1]

    def t_datapack_create(self, a):
        name = a.get("name", "")
        if not 3 <= len(name) <= 60:
            raise _Err("VALIDATION_ERROR", "name must be 3 to 60 characters")
        if any(d["datapack_name"] == name for d in self.db["datapacks"].values()):
            raise _Err("CONFLICT", "name taken")
        dp = self._create_dp(name)
        return {"datapack_id": dp["datapack_id"], "agent_id": a.get("agent_id", "meko_agent"), "name": name}

    def t_datapack_update(self, a):
        dp = self._dp(a)
        if a.get("description"):
            dp["description"] = a["description"]
        return {"message": "datapack updated"}

    def t_datapack_describe(self, a):
        dp = self._dp(a)
        return {"datapack_id": dp["datapack_id"], "datapack_name": dp["datapack_name"],
                "memory_count": len(dp["memories"]), "knowledge_chunk_count": len(dp["chunks"]),
                "conversation_count": len(dp["conversations"]), "artifact_count": len(dp["artifacts"])}

    def t_datapack_metrics(self, a):
        dp = self._dp(a)
        return {"datapack_id": dp["datapack_id"], "datapack_name": dp["datapack_name"],
                "context_size": {"tokens": 1000 * len(dp["chunks"]) + 200 * len(dp["memories"]),
                                 "knowledge": len(dp["chunks"]), "memories": len(dp["memories"])}}

    def t_memory_add(self, a):
        dp = self._dp(a)
        text = a.get("text") or ""
        if not text and a.get("messages"):
            msgs = a["messages"] if isinstance(a["messages"], list) else json.loads(a["messages"])
            text = " ".join(m.get("content", "") for m in msgs)
        if not text:
            raise _Err("messages_missing")
        meta = a.get("metadata") or {}
        if isinstance(meta, str):
            meta = json.loads(meta)
        m = {"id": str(uuid.uuid4()), "memory": text, "agent_id": a.get("agent_id") or "meko_agent",
             "run_id": a.get("run_id"), "metadata": meta, "created_at": _now(),
             "conversation_id": a.get("conversation_id")}
        dp["memories"].append(m)
        return {"results": [{"id": m["id"], "memory": text, "event": "ADD", "actor_id": m["agent_id"], "role": "user"}]}

    def t_memory_search(self, a):
        dp = self._dp(a)
        return {"results": self._memory_hits(dp, a.get("query", ""), int(a.get("limit") or 10))}

    def t_memory_get_all(self, a):
        dp = self._dp(a)
        size = min(int(a.get("page_size") or 20), 100)
        rows = [{"id": m["id"], "data": m["memory"], "agent_id": m["agent_id"], "conversation_id": m.get("conversation_id"),
                 "user_id": "local", "created_at": m["created_at"], "is_mine": True} for m in dp["memories"][::-1]]
        return {"criteria": {}, "memories": rows[:size], "top_k": size, "total": len(rows), "page": 1,
                "page_size": size, "total_pages": max(1, math.ceil(len(rows) / size))}

    def t_memory_promote(self, a):
        dp = self._dp(a)
        ids = a.get("memory_ids") or []
        if isinstance(ids, str):
            ids = json.loads(ids) if ids.startswith("[") else [ids]
        if not ids:
            raise _Err("memory_ids_required")
        inserted, missing = [], []
        for mid in ids:
            m = next((x for x in dp["memories"] if x["id"] == mid), None)
            if not m:
                missing.append(mid)
                continue
            dp["memories"].remove(m)
            cid = str(uuid.uuid4())
            dp["chunks"].append({"id": cid, "chunk_text": m["memory"], "document_id": m.get("conversation_id") or "",
                                 "metadata_filters": {"source": "memory", "agent_id": m["agent_id"], "memory_id": mid}})
            inserted.append(cid)
        return {"inserted_ids": inserted, "updated_ids": [], "not_found_ids": missing}

    def t_knowledgebase_search(self, a):
        dp = self._dp(a)
        hits = self._kb_hits(dp, a.get("query", ""), int(a.get("limit") or 5))
        return {"results": hits, "count": len(hits)}

    def t_knowledgebase_upload_document(self, a):
        dp = self._dp(a)
        if not a.get("content_head_base64"):
            raise _Err("content_head_base64_required")
        h = a.get("content_hash")
        for key, d in dp["documents"].items():
            if d["content_hash"] == h:
                return {"datapack_id": dp["datapack_id"], "url": "", "key": key, "already_uploaded": True,
                        "existing_filename": d["filename"]}
        key = "kb/" + uuid.uuid4().hex
        ticket = uuid.uuid4().hex
        self.db["uploads"][ticket] = {"datapack_id": dp["datapack_id"], "key": key, "size": int(a["size"]),
                                      "content_hash": h, "filename": a["filename"]}
        dp["documents"][key] = {"filename": a["filename"], "content_hash": h, "state": "awaiting_upload"}
        return {"datapack_id": dp["datapack_id"], "url": f"fake://upload/{ticket}", "fields": {"ticket": ticket},
                "key": key, "already_uploaded": False}

    def receive_upload(self, ticket: str, content: bytes) -> None:
        with self.lock:
            up = self.db["uploads"].pop(ticket, None)
            if not up:
                raise ValueError("unknown or used ticket")
            dp = self.db["datapacks"][up["datapack_id"]]
            doc = dp["documents"][up["key"]]
            if len(content) != up["size"] or hashlib.sha256(content).hexdigest() != up["content_hash"]:
                doc["state"] = "abandoned"
            else:
                doc_id = str(uuid.uuid4())
                for chunk in _chunk_markdown(content.decode("utf-8")):
                    dp["chunks"].append({"id": str(uuid.uuid4()), "chunk_text": chunk, "document_id": doc_id,
                                         "metadata_filters": {"filename": up["filename"]}})
                doc["state"] = "completed"
                doc["document_id"] = doc_id
            self._save()

    def t_knowledgebase_document_status(self, a):
        dp = self._dp(a)
        d = dp["documents"].get(a.get("document_key"))
        if not d:
            raise _Err("NOT_FOUND")
        return {"document_key": a["document_key"], "state": d["state"], "filename": d["filename"]}

    def t_context_search(self, a):
        dp = self._dp(a)
        q, limit = a.get("query", ""), int(a.get("limit") or 5)
        src = a.get("force_source") or "auto"
        mem = self._memory_hits(dp, q, limit) if src in ("auto", "memory") else None
        kb = self._kb_hits(dp, q, limit) if src in ("auto", "knowledge_base") else None
        conv_hits = []
        if src in ("auto", "conversation"):
            msgs = []
            for cid, c in dp["conversations"].items():
                if cid == (a.get("conversation_id") or "").replace("-", ""):
                    continue
                for msg in c["messages"]:
                    msgs.append(({"conversation_id": cid, "message_id": msg["message_id"], "agent_id": c["agent_id"],
                                  "text": (msg["input"] + " " + msg["output"])[:400]}, msg["input"] + " " + msg["output"]))
            conv_hits = [dict(h, score=round(s, 4)) for h, s in self._rank(q, msgs) if s >= 0.3][:3]
        baseline = 1000 * len(dp["chunks"]) or 10000
        sent = 1000 * len(kb or []) + 200 * len(mem or []) + (1000 if conv_hits else 0)
        return {"results": {"knowledge_base": kb, "memory": mem,
                            "conversation": {"hits": conv_hits, "thread": []} if src in ("auto", "conversation") else None},
                "token_savings": {"tokens_sent": sent, "tokens_if_raw": baseline, "tokens_saved": max(0, baseline - sent)}}

    def t_conversation_create(self, a):
        dp = self._dp(a)
        sid = a.get("session_id")
        for cid, c in dp["conversations"].items():
            if sid and c.get("session_id") == sid:
                return self._conv_shape(cid, c)
        cid = uuid.uuid4().hex
        meta = a.get("metadata") or {}
        if isinstance(meta, str):
            meta = json.loads(meta)
        dp["conversations"][cid] = {"agent_id": a.get("agent_id") or "meko_agent", "session_id": sid,
                                    "title": a.get("title", ""), "metadata": meta, "created_at": _now(), "messages": []}
        return self._conv_shape(cid, dp["conversations"][cid])

    @staticmethod
    def _conv_shape(cid, c):
        return {"id": cid, "agent_id": c["agent_id"], "user_id": "local", "app_id": None, "run_id": c.get("session_id"),
                "title": c["title"], "metadata": c["metadata"], "created_at": c["created_at"], "updated_at": c["created_at"]}

    def t_conversation_add_message(self, a):
        dp = self._dp(a)
        cid = (a.get("conversation_id") or "").replace("-", "")
        if not cid:
            raise _Err("conversation_id_required")
        c = dp["conversations"].get(cid)
        if not c:
            raise _Err("not_found")
        if (a.get("agent_id") or "meko_agent") != c["agent_id"]:
            raise _Err("agent_id_mismatch")
        meta = a.get("metadata") or {}
        if isinstance(meta, str):
            meta = json.loads(meta)
        mid = str(uuid.uuid4())
        c["messages"].append({"message_id": mid, "input": a.get("input", ""), "output": a.get("output", ""),
                              "reasoning": a.get("reasoning", ""), "plan": a.get("plan") or [], "metadata": meta,
                              "created_at": _now()})
        return {"status": "accepted", "message_id": mid, "conversation_id": cid}

    def t_conversation_get(self, a):
        dp = self._dp(a)
        cid = (a.get("conversation_id") or "").replace("-", "")
        c = dp["conversations"].get(cid)
        if not c or (a.get("agent_id") or "meko_agent") != c["agent_id"]:
            raise _Err("not_found")
        out = self._conv_shape(cid, c)
        out["message_count"] = len(c["messages"])
        if a.get("include_messages") in (True, "true"):
            out["messages"] = c["messages"]
        return out

    def t_conversation_list(self, a):
        dp = self._dp(a)
        convs = [self._conv_shape(cid, c) for cid, c in dp["conversations"].items()][::-1]
        return {"datapack_id": dp["datapack_id"], "datapack_name": dp["datapack_name"], "langfuse_project_id": None,
                "limit": 200, "offset": 0, "has_more": False, "conversations": convs[:200]}

    def t_artifact_put(self, a):
        dp = self._dp(a)
        try:
            raw = base64.b64decode(a.get("content_base64", ""), validate=True)
        except ValueError:
            raise _Err("invalid_base64")
        if len(raw) > 5 * 1024 * 1024:
            raise _Err("artifact_too_large")
        h = hashlib.sha256(raw).hexdigest()
        art = dp["artifacts"].get(h) or {"artifact_id": str(uuid.uuid4()), "content_hash": h,
                                         "filename": a.get("filename", "artifact"),
                                         "content_type": a.get("content_type", "application/octet-stream"),
                                         "size_bytes": len(raw), "stored_in": "db", "created_at": _now(),
                                         "content_base64": a["content_base64"]}
        dp["artifacts"][h] = art
        return {k: v for k, v in art.items() if k != "content_base64"}

    def t_artifact_get(self, a):
        dp = self._dp(a)
        art = dp["artifacts"].get(a.get("content_hash"))
        if not art:
            raise _Err("ARTIFACT_NOT_FOUND")
        return dict(art)


class _Err(Exception):
    def __init__(self, code, detail=""):
        self.code, self.detail = code, detail


def _chunk_markdown(text: str) -> list[str]:
    parts = re.split(r"\n(?=## )", text)
    return [p.strip() for p in parts if p.strip()]


def _rpc_result(fake: FakeMeko, method: str, params: dict) -> Any:
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "Meko (offline stand-in)", "version": "fake"}}
    if method == "tools/list":
        return {"tools": [{"name": t, "inputSchema": {"type": "object"}} for t in FakeMeko.TOOLS]}
    if method == "tools/call":
        name = params.get("name")
        try:
            out = fake.handle(name, params.get("arguments") or {})
        except KeyError:
            raise _RpcError(-32602, f"unknown tool {name}")
        text = json.dumps(out, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}], "structuredContent": {"result": text}, "isError": False}
    raise _RpcError(-32601, "method not found")


class _RpcError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


class InProcessTransport:
    """Same surface as HttpTransport, calling the stand-in directly."""

    def __init__(self, fake: FakeMeko):
        self.fake = fake

    def rpc(self, method, params=None, notify=False):
        if notify:
            return None
        try:
            return _rpc_result(self.fake, method, params or {})
        except _RpcError as e:
            from .meko import MekoError
            raise MekoError(f"rpc_{e.code}", e.message)

    def upload(self, url, fields, filename, content, content_type):
        assert url.startswith("fake://upload/")
        self.fake.receive_upload(url.rsplit("/", 1)[1], content)


def serve_http(fake: FakeMeko, mode: str = "json", token: str | None = None):
    """Serve the stand-in on 127.0.0.1 over MCP Streamable HTTP, to test the
    real HTTP transport (JSON or SSE replies, session ids, bearer auth,
    presigned multipart uploads). Returns (server, base_url)."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n)
            if self.path.startswith("/upload/"):
                m = re.search(rb'name="file"; filename="[^"]*"\r\nContent-Type: [^\r]*\r\n\r\n(.*)\r\n--', body, re.S)
                fake.receive_upload(self.path.rsplit("/", 1)[1], m.group(1) if m else b"")
                self.send_response(204)
                self.end_headers()
                return
            if self.headers.get("User-Agent", "") == "":
                self.send_response(400)
                self.end_headers()
                return
            if token and self.headers.get("Authorization") != f"Bearer {token}":
                self.send_response(401)
                self.send_header("WWW-Authenticate", "Bearer")
                self.end_headers()
                return
            msg = json.loads(body)
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            try:
                reply = {"jsonrpc": "2.0", "id": msg["id"], "result": _rpc_result(fake, msg["method"], msg.get("params") or {})}
            except _RpcError as e:
                reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": e.code, "message": e.message}}
            if msg["method"] == "tools/call" and reply.get("result"):
                text = reply["result"]["content"][0]["text"]
                if text.startswith('{"datapack_id"') and '"url": "fake://upload/' in text:
                    port = self.server.server_address[1]
                    reply["result"]["content"][0]["text"] = text.replace("fake://upload/", f"http://127.0.0.1:{port}/upload/")
            data = json.dumps(reply).encode()
            self.send_response(200)
            if msg["method"] == "initialize":
                self.send_header("Mcp-Session-Id", "sess-" + uuid.uuid4().hex[:8])
            if mode == "sse":
                data = b"event: message\ndata: " + data + b"\n\n"
                self.send_header("Content-Type", "text/event-stream")
            else:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/mcp"
