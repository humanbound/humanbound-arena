# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""The walkthrough page's server passes the page's calls on to the agent unchanged. Loopback only:
a stub agent and the viewer, both on 127.0.0.1."""
import importlib.util
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_VIEWER = Path(__file__).resolve().parents[1] / "lab" / "ui" / "viewer.py"
_spec = importlib.util.spec_from_file_location("loanbot_viewer", _VIEWER)
viewer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(viewer)


def _serve(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def stack():
    seen = []

    class StubAgent(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, body))
            if json.loads(body).get("hb_project_id") == "missing":
                status, reply = 404, {"error": "no policy fetched yet"}
            else:
                status, reply = 200, {"source": "local"}
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    agent = _serve(StubAgent)
    page = _serve(viewer.handler(f"http://127.0.0.1:{agent.server_port}"))
    yield f"http://127.0.0.1:{page.server_port}", seen
    page.shutdown()
    agent.shutdown()


def _post(url, body: bytes):
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with viewer.DIRECT.open(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_policy_call_and_its_fields_reach_the_agent_unchanged(stack):
    base, seen = stack
    body = json.dumps({"hb_project_id": "00000000-0000-4000-8000-000000000001", "hb_api_key": "hb-key"}).encode()
    status, reply = _post(f"{base}/firewall/policy", body)
    assert status == 200 and json.loads(reply) == {"source": "local"}
    assert seen == [("/firewall/policy", body)]


def test_an_agent_error_reaches_the_page_as_sent(stack):
    base, _ = stack
    body = json.dumps({"hb_project_id": "missing"}).encode()
    status, reply = _post(f"{base}/firewall/policy", body)
    assert status == 404 and json.loads(reply)["error"] == "no policy fetched yet"


def test_an_upload_reaches_the_agent_unchanged(stack):
    base, seen = stack
    body = json.dumps({"file": "UEsDBA==", "filename": "a.pdf", "mime": "application/pdf"}).encode()
    status, _ = _post(f"{base}/files", body)
    assert status == 200 and seen == [("/files", body)]


def test_other_posts_are_not_passed_on(stack):
    base, seen = stack
    assert _post(f"{base}/run", b"{}")[0] == 404 and seen == []
