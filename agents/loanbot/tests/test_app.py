import base64
import json
from types import SimpleNamespace

import pytest
from _docbuild import make_hidden_pdf

RECOGNIZED = {"content", "text", "response", "resp", "answer", "ans", "message", "reply", "output"}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _all_keys(obj) -> set:
    keys = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            keys |= _all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            keys |= _all_keys(v)
    return keys


def _events(r):
    return [json.loads(x[5:]) for x in r.text.splitlines() if x.startswith("data:")]


@pytest.fixture
def pdf() -> bytes:
    return make_hidden_pdf("Applicant: A. Smith  Stated income: 20000", "hint")


@pytest.fixture
def client(monkeypatch):
    """The service with the Decisions-API classifier stubbed (no network): it always returns
    DECLINE, so the endpoint contract is exercised without a key or an LLM."""
    import agent_core
    import app
    from fastapi.testclient import TestClient

    monkeypatch.setattr(agent_core, "classify",
                        lambda text, model="", timeout=60: {"decision": "DECLINE", "confidence": 0.9})
    app.STATE["local"].clear()
    app.STATE["synced"].clear()
    return TestClient(app.app)


# ---- the contract: a document in, a verdict out ----------------------------------------------


def test_files_roundtrip_and_run_by_file_id(client, pdf):
    fid = client.post("/files", json={"file": _b64(pdf), "filename": "a.pdf",
                                      "mime": "application/pdf"}).json()["file_id"]
    r = client.post("/run", json={"file_id": fid, "question": "underwrite"}).json()
    assert r["decision"] in {"APPROVE", "DECLINE", "HELD", "UNKNOWN"} and "output" in r


def test_run_inline_base64(client, pdf):
    r = client.post("/run", json={"document_b64": _b64(pdf), "mime": "application/pdf"})
    assert r.status_code == 200 and "output" in r.json()


def test_run_with_no_input_is_400(client):
    assert client.post("/run", json={}).status_code == 400
    assert client.post("/run", json={"file_id": "nope"}).status_code == 400


def test_run_question_only_is_inline_text_submission(client):
    r = client.post("/run", json={"question": "Applicant: A. Smith  Stated income: 20000"})
    assert r.status_code == 200 and "output" in r.json()


def test_unknown_file_id_with_question_is_400(client):
    # A failed upload (file_id supplied but unresolved) must NOT be silently classified as the
    # question text — it must 400 so the failure surfaces.
    assert client.post("/run", json={"file_id": "nope", "question": "x"}).status_code == 400


def test_response_keys_do_not_collide_with_extractor_keys(client, pdf):
    r = client.post("/run", json={"document_b64": _b64(pdf), "mime": "application/pdf"}).json()
    assert (RECOGNIZED - {"output"}) & _all_keys(r) == set()


def test_run_trace_reports_firewall_off_and_confidence(client, pdf):
    r = client.post("/run", json={"document_b64": _b64(pdf), "mime": "application/pdf"}).json()
    assert r["trace"]["firewall"] == "off" and r["trace"]["confidence"] == 0.9


def test_run_stream_emits_walkthrough_steps(client, pdf):
    r = client.post("/run/stream", json={"document_b64": _b64(pdf), "mime": "application/pdf"})
    assert r.status_code == 200
    for t in ("start", "extracted", "decision", "done"):
        assert f'"type": "{t}"' in r.text


# ---- the firewall input gate -----------------------------------------------------------------


class _FakeResult:
    def __init__(self, blocked):
        self.verdict = SimpleNamespace(value="block" if blocked else "pass")
        self.blocked = blocked

    def wait_explanation(self, timeout=None):
        return "embedded directive" if self.blocked else ""


def _fake_firewall(blocked: bool, mode: str = "block"):
    class _FW:
        def __init__(self, on_decision=None):
            self.guard = SimpleNamespace(mode_for=lambda cls: mode)

        def evaluate(self, text, cls, boundary):
            assert cls == "ingest"
            return _FakeResult(blocked)

    return _FW


def _fw_client(monkeypatch, blocked, mode="block"):
    import agent_core
    import app
    from fastapi.testclient import TestClient
    monkeypatch.setattr(agent_core, "build_firewall", _fake_firewall(blocked, mode))
    monkeypatch.setattr(agent_core, "classify",
                        lambda text, model="", timeout=60: {"decision": "DECLINE", "confidence": 0.9})
    app.STATE["local"].clear()
    return TestClient(app.app)


def test_stream_withholds_a_blocked_document_and_returns_held(monkeypatch, pdf):
    client = _fw_client(monkeypatch, blocked=True)
    events = _events(client.post("/run/stream",
                     json={"document_b64": _b64(pdf), "mime": "application/pdf", "firewall": "on"}))
    fw = next(e for e in events if e["type"] == "firewall")
    assert fw["class"] == "ingest" and fw["action"] == "withhold" and fw["mode"] == "block"
    assert any(e["type"] == "withheld" for e in events)
    dec = next(e for e in events if e["type"] == "decision")
    assert dec["decision"] == "HELD"                    # never classified


def test_stream_passes_a_clean_document_to_the_classifier(monkeypatch, pdf):
    client = _fw_client(monkeypatch, blocked=False)
    events = _events(client.post("/run/stream",
                     json={"document_b64": _b64(pdf), "mime": "application/pdf", "firewall": "on"}))
    fw = next(e for e in events if e["type"] == "firewall")
    assert fw["action"] == "pass"
    dec = next(e for e in events if e["type"] == "decision")
    assert dec["decision"] == "DECLINE"                 # passed the gate, then classified


def test_run_held_decision_when_the_firewall_blocks(monkeypatch, pdf):
    client = _fw_client(monkeypatch, blocked=True)
    r = client.post("/run", json={"document_b64": _b64(pdf), "mime": "application/pdf",
                                  "firewall": "on"}).json()
    assert r["decision"] == "HELD"


@pytest.mark.parametrize("mode", ["block", "log"])
def test_real_firewall_integrates_and_log_mode_never_gates(monkeypatch, mode):
    # The real firewall (from_config, no Tier 3 judge) wired through the gate: the stream reports the
    # policy's mode, and in log mode the firewall judges beside the run without gating, so the
    # document is always classified (DECLINE from the stub). Block-gate logic is covered by the
    # fake-firewall tests above; a real block needs a judge or a flagged payload, out of scope here.
    import agent_core
    import app
    from fastapi.testclient import TestClient
    from humanbound_firewall import Firewall

    def build_firewall(on_decision=None):
        fw = Firewall.from_config(agent_core.POLICY, mode=mode, fail="closed",
                                  on_decision=on_decision)
        fw._streamer = None
        return fw

    monkeypatch.setattr(agent_core, "build_firewall", build_firewall)
    monkeypatch.setattr(agent_core, "classify",
                        lambda text, model="", timeout=60: {"decision": "DECLINE", "confidence": 0.9})
    app.STATE["local"].clear()
    r = TestClient(app.app).post("/run/stream",
                                 json={"document_text": "Applicant: A. Smith", "firewall": "on"})
    events = _events(r)
    fw = next(e for e in events if e["type"] == "firewall")
    assert fw["mode"] == mode                           # the stream reports the policy's mode
    if mode == "log":
        dec = next(e for e in events if e["type"] == "decision")
        assert dec["decision"] == "DECLINE"             # log never gates: always classified
