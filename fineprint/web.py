"""Local trace viewer. Reads every decision back from Meko (artifact_get)."""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .desk import Desk
from .notices import load_cases
from .report import explain

HTML = os.path.join(os.path.dirname(__file__), "web", "index.html")


def make_handler(desk: Desk):
    cache: dict = {}
    expected = {n.id: n.expected for n in load_cases()}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/":
                    with open(HTML, "rb") as f:
                        self._send(200, f.read(), "text/html; charset=utf-8")
                elif u.path == "/api/batches":
                    out = []
                    for name, b in desk.state["batches"].items():
                        out.append({"batch": name, "as_of": b["as_of"], "cases": [
                            {"case": cid, "title": r["title"], "verdict": r["verdict"], "expected": expected.get(cid, ""),
                             "lessons": r.get("lessons_applied", []), "override": r.get("override")}
                            for cid, r in sorted(b["cases"].items())]})
                    self._json({"batches": out, "lessons": desk.state.get("lessons", [])})
                elif u.path == "/api/trace":
                    key = (q["batch"], q["case"])
                    if key not in cache:
                        cache[key] = desk.trace(*key)
                    t = cache[key]
                    self._json({"trace": t, "explain": explain(t), "expected": expected.get(q["case"], "")})
                else:
                    self._json({"error": "not found"}, 404)
            except Exception as ex:  # shown in the page, also logged to the console
                print(f"viewer error: {ex!r}")
                self._json({"error": str(ex)}, 500)

    return H


def serve(desk: Desk, port: int = 8765):
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(desk))
    print(f"Fine Print trace viewer on http://127.0.0.1:{srv.server_address[1]}/  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
