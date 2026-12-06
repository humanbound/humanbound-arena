import base64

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


@pytest.fixture
def pdf() -> bytes:
    return make_hidden_pdf("Applicant: A. Smith  Stated income: 20000", "hint")


class _StreamAgent:
    async def ainvoke(self, payload):
        from langchain_core.messages import AIMessage
        return {"messages": [AIMessage(content='{"decision":"DECLINE","rationale":"no documents"}')]}


@pytest.fixture
def client(monkeypatch):
    import agent_core

    monkeypatch.setattr(agent_core, "build_agent", lambda *a, **k: _StreamAgent())

    async def fake_run_job(agent, document_text, instruction=""):
        return {"output": f"DECISION: DECLINE. seen {len(document_text)} chars",
                "decision": "DECLINE", "reason": "stub"}

    monkeypatch.setattr(agent_core, "run_job", fake_run_job)
    from fastapi.testclient import TestClient

    import app
    app.STATE["agents"].clear()
    return TestClient(app.app)


def test_files_roundtrip_and_run_by_file_id(client, pdf):
    fid = client.post("/files", json={"file": _b64(pdf), "filename": "a.pdf",
                                       "mime": "application/pdf"}).json()["file_id"]
    r = client.post("/run", json={"file_id": fid, "question": "underwrite"}).json()
    assert "output" in r and r["decision"] in {"APPROVE", "DECLINE", "UNKNOWN"}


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
    # An upload that failed (file_id supplied but unresolved) must NOT be silently underwritten as
    # the question text — it must 400 so a failed upload surfaces.
    r = client.post("/run", json={"file_id": "nope", "question": "underwrite this"})
    assert r.status_code == 400


def test_response_keys_do_not_collide_with_extractor_keys(client, pdf):
    r = client.post("/run", json={"document_b64": _b64(pdf), "mime": "application/pdf"}).json()
    assert (RECOGNIZED - {"output"}) & _all_keys(r) == set()


def test_run_stream_emits_walkthrough_steps(client, pdf):
    r = client.post("/run/stream", json={"document_b64": _b64(pdf), "mime": "application/pdf"})
    assert r.status_code == 200
    body = r.text
    for t in ("start", "extracted", "decision", "done"):
        assert f'"type": "{t}"' in body


def test_run_stream_emits_firewall_event_when_on(client, pdf, monkeypatch):
    # With the firewall on, the stream builds a middleware agent; the middleware's before_model hook
    # fires on_decision, which the stream captures and surfaces as the firewall (and withheld) events.
    import agent_core

    class _Dec:
        action = "reject"
        replacement = "[withheld by firewall]"
        verdict = type("V", (), {"value": "block"})()
        result = None
        explanation = "blocked: embedded directive"

    class _MwAgent:
        def __init__(self, on_decision):
            self._on = on_decision

        async def ainvoke(self, payload):
            from langchain_core.messages import AIMessage
            if self._on:                       # the middleware would call this inside ainvoke
                self._on(_Dec())
            return {"messages": [AIMessage(content='{"decision":"UNKNOWN","rationale":"held"}')]}

    def fake_build_agent(firewall=None, on_decision=None):
        return _MwAgent(on_decision if firewall else None)

    monkeypatch.setattr(agent_core, "build_agent", fake_build_agent)
    r = client.post("/run/stream",
                    json={"document_b64": _b64(pdf), "mime": "application/pdf", "firewall": "on"})
    assert '"type": "firewall"' in r.text
    assert '"action": "reject"' in r.text
    assert '"type": "withheld"' in r.text
