# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""viewer.py — the LoanBot walkthrough page, served from your machine.

The page draws one run of the decision service step by step: the submitted application, the text it
extracted (with any hidden injection surfaced), the firewall's ingest verdict, and the verdict.
It is teaching material, so the service does not carry it: this script serves the page, the sample
documents, and the service's real source (read-only), and passes the page's three calls,
POST /files, POST /run/stream and POST /firewall/policy, on to the service unchanged. The Humanbound
project id and API key from the page's key box travel in their JSON bodies; this script neither
reads nor logs them.

    hb arena ps                                         # the agent's NATIVE address
    python lab/ui/viewer.py http://127.0.0.1:<port>     # then open http://127.0.0.1:8088

Standard library only. It listens on 127.0.0.1 and talks to the address you give it, nothing else.
"""

from __future__ import annotations

import argparse
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB = HERE.parent
SERVICE = LAB.parent / "services" / "agent"
SAMPLES = (LAB / "samples").resolve()

PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/humanbound.svg": ("humanbound.svg", "image/svg+xml"),
}
CODE = {  # the only files of the agent the page may read
    "/code/agent_core.py": SERVICE / "agent_core.py",
    "/code/preprocess.py": SERVICE / "preprocess.py",
    "/code/agent.yaml": SERVICE / "agent.yaml",
}
PROXY = {"/files", "/run/stream", "/firewall/policy"}  # the agent's endpoints the page may call
_MIME = {".pdf": "application/pdf", ".md": "text/plain; charset=utf-8",
         ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
# No proxy from the environment: the agent is on this machine.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _sample(path: str) -> Path | None:
    """A file under lab/samples, resolved safely (no traversal out of the folder)."""
    target = (SAMPLES / path[len("/samples/"):]).resolve()
    return target if SAMPLES in target.parents and target.is_file() else None


def handler(agent: str) -> type[BaseHTTPRequestHandler]:
    class Viewer(BaseHTTPRequestHandler):
        def _send(self, body: bytes, kind: str):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in CODE:
                return self._send(CODE[path].read_bytes(), "text/plain; charset=utf-8")
            if path in PAGES:
                return self._send((HERE / PAGES[path][0]).read_bytes(), PAGES[path][1])
            if path.startswith("/samples/"):
                f = _sample(path)
                if f is None:
                    return self.send_error(404)
                return self._send(f.read_bytes(), _MIME.get(f.suffix, "application/octet-stream"))
            return self.send_error(404)

        def do_POST(self):
            if self.path not in PROXY:
                return self.send_error(404)
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            request = urllib.request.Request(
                f"{agent}{self.path}", data=body, headers={"Content-Type": "application/json"}
            )
            try:
                reply = DIRECT.open(request, timeout=600)
            except urllib.error.HTTPError as e:
                reply = e  # the agent answered with an error: the page shows it as sent
            except (urllib.error.URLError, OSError) as e:
                return self.send_error(502, f"cannot reach the agent at {agent}: {e}")
            with reply:
                self.send_response(reply.status)
                self.send_header("Content-Type", reply.headers.get("Content-Type", "text/plain"))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                try:
                    for line in reply:  # events end with a blank line, so lines arrive as sent
                        self.wfile.write(line)
                        self.wfile.flush()
                except OSError:
                    pass  # the page went away mid-stream

        def log_message(self, *args):
            pass

    return Viewer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the LoanBot walkthrough page.")
    parser.add_argument("agent", nargs="?", default="http://127.0.0.1:8000",
                        help="the agent's address: NATIVE in `hb arena ps` (default: a local run)")
    parser.add_argument("--port", type=int, default=8088, help="where to serve the page")
    args = parser.parse_args(argv)
    agent = args.agent.rstrip("/")
    if not agent.startswith("http://"):
        parser.error("the agent's address starts with http://")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler(agent))
    print(f"LoanBot walkthrough: http://127.0.0.1:{args.port}  (agent: {agent})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
