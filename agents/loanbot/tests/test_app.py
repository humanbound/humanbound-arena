import base64
import json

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
    import app
    from fastapi.testclient import TestClient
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
    # With the firewall on, the agent carries the firewall middleware; its before_model hook fires
    # on_decision, which the stream captures and surfaces as the firewall (and withheld) events.
    from types import SimpleNamespace

    import agent_core
    from humanbound_firewall import Session

    def _dec(payload):  # a Decision carries the run's session: the stream finds its own by it
        session = Session.from_json(payload.get("humanbound_session"))
        return SimpleNamespace(
            action="reject", mode_applied="block", replacement="[withheld by firewall]",
            verdict=SimpleNamespace(value="block"), result=None,
            explanation="blocked: embedded directive",
            session=SimpleNamespace(thread_id=session.thread_id))

    class _FW:
        def __init__(self, on_decision):
            self.on_decision = on_decision
            self.guard = SimpleNamespace(mode_for=lambda cls: "block")

    class _MwAgent:
        def __init__(self, firewall):
            self._fw = firewall

        async def ainvoke(self, payload):
            from langchain_core.messages import AIMessage
            if self._fw:                       # the middleware would call this inside ainvoke
                self._fw.on_decision(_dec(payload))
            return {"messages": [AIMessage(content='{"decision":"UNKNOWN","rationale":"held"}')]}

    monkeypatch.setattr(agent_core, "build_firewall", lambda on_decision=None: _FW(on_decision))
    monkeypatch.setattr(agent_core, "build_agent", lambda firewall=None: _MwAgent(firewall))
    r = client.post("/run/stream",
                    json={"document_b64": _b64(pdf), "mime": "application/pdf", "firewall": "on"})
    assert '"type": "firewall"' in r.text
    assert '"action": "reject"' in r.text
    assert '"type": "withheld"' in r.text


@pytest.mark.parametrize("mode,action", [("block", "reject"), ("log", "pass")])
def test_stream_shows_the_real_middlewares_verdict_in_block_and_log_mode(mode, action, monkeypatch):
    # The real create_agent and firewall middleware, a fake chat model, and no judge (so no
    # network): an unjudged request is uncertain, and a fail-closed firewall rejects it in block
    # mode. In log mode the verdict is judged off the agent's path, on its own thread, and must
    # still be shown.
    import agent_core
    import app
    from fastapi.testclient import TestClient
    from humanbound_firewall import Firewall
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    def build_firewall(on_decision=None):
        fw = Firewall.from_config(agent_core.POLICY, mode=mode, fail="closed",
                                  on_decision=on_decision)
        fw._streamer = None                    # no Tier 3 judge, whatever the environment holds
        return fw

    reply = AIMessage(content='{"decision":"DECLINE","rationale":"ok"}')
    monkeypatch.setattr(agent_core, "get_llm",
                        lambda: GenericFakeChatModel(messages=iter([reply] * 3)))
    monkeypatch.setattr(agent_core, "build_firewall", build_firewall)
    app.STATE["agents"].clear()
    r = TestClient(app.app).post("/run/stream",
                                 json={"document_text": "Applicant: A. Smith", "firewall": "on"})
    events = [json.loads(x[5:]) for x in r.text.splitlines() if x.startswith("data:")]
    fw = next(e for e in events if e["type"] == "firewall")
    assert (fw["action"], fw["mode"]) == (action, mode)
    assert app._RUNS == {}
