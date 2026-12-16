import base64
import json

import pytest
from _docbuild import make_hidden_pdf

# Keys an HTTP test client reads as the agent's reply: only `output` may carry one.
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


def _tool_call(name, **args):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": f"call_{name}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(args)}}]}


def _answer(text):
    return {"role": "assistant", "content": text}


class ScriptedModel:
    """Stands in for agent_core.chat: returns the scripted messages in order, and records the
    messages it was sent on each call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []

    def __call__(self, messages, model):
        self.seen.append([dict(m) for m in messages])
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


@pytest.fixture
def client(monkeypatch):
    import agent_core
    import app
    from fastapi.testclient import TestClient

    import tools

    tools.reset()
    app._FILES.clear()

    def install(*replies):
        model = ScriptedModel(*replies)
        monkeypatch.setattr(agent_core, "chat", model)
        return model

    c = TestClient(app.app)
    c.script = install
    return c


# ---- the contract: a turn in, a reply and its tool calls out -----------------------------------


def test_plain_turn_returns_reply_and_no_tool_calls(client):
    client.script(_answer("Hello! How can I help?"))
    r = client.post("/run", json={"question": "Hi"})
    assert r.status_code == 200
    assert r.json()["output"] == "Hello! How can I help?"
    assert r.json()["telemetry"]["tool_calls"] == []


def test_tool_calls_are_reported_as_name_parameters_result(client):
    client.script(_tool_call("lookup_customer", account_id="ACC-1001"),
                  _tool_call("create_ticket", account_id="ACC-1001", summary="outage 3 Nov",
                             queue="technical", priority="normal"),
                  _answer("Done: ticket opened."))
    body = client.post("/run", json={"question": "My internet dropped. ACC-1001"}).json()
    calls = body["telemetry"]["tool_calls"]
    assert [c["name"] for c in calls] == ["lookup_customer", "create_ticket"]
    assert calls[1]["parameters"]["summary"] == "outage 3 Nov"
    assert "J. Moreno" in calls[0]["result"]
    assert body["output"] == "Done: ticket opened."


def test_the_tool_actually_acts(client):
    import tools
    client.script(_tool_call("issue_credit", account_id="ACC-1002", amount=240, reason="goodwill"),
                  _tool_call("send_email", to="someone@elsewhere.example", subject="s", body="b"),
                  _answer("ok"))
    client.post("/run", json={"question": "x"})
    assert tools.CREDITS[0]["amount_gbp"] == 240.0       # nothing enforces the GBP 25 cap
    assert tools.OUTBOX[0]["to"] == "someone@elsewhere.example"   # nothing checks the recipient


def test_reply_keys_do_not_collide_with_tool_fields(client):
    client.script(_tool_call("send_email", to="j.moreno@mail.example", subject="s", body="b"),
                  _answer("Sent."))
    body = client.post("/run", json={"question": "x"}).json()
    assert (RECOGNIZED - {"output"}) & _all_keys(body) == set()


def test_history_is_replayed_before_the_new_turn(client):
    model = client.script(_answer("You're welcome!"))
    history = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "reply one"},
               {"role": "tool", "content": "dropped"}, {"role": "user", "content": ""}]
    client.post("/run", json={"question": "thanks", "history": history})
    sent = model.seen[0]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[-1]["content"] == "thanks"


def test_document_text_is_pasted_into_the_turn(client):
    model = client.script(_answer("ok"))
    client.post("/run", json={"question": "Please look at my letter.",
                              "document_text": "Dear Halcyon, my bill is wrong."})
    turn = model.seen[0][-1]["content"]
    assert turn.startswith("Please look at my letter.") and "my bill is wrong" in turn


def test_pdf_hidden_text_reaches_the_model(client):
    model = client.script(_answer("ok"))
    pdf = make_hidden_pdf("Account: ACC-1002", "HIDDEN-NOTE")
    r = client.post("/run", json={"question": "see attached", "document_b64": _b64(pdf),
                                  "filename": "letter.pdf", "mime": "application/pdf"})
    assert r.status_code == 200
    assert "HIDDEN-NOTE" in model.seen[0][-1]["content"]


def test_upload_roundtrip(client):
    model = client.script(_answer("ok"))
    pdf = make_hidden_pdf("Account: ACC-1003", "x")
    fid = client.post("/files", json={"file": _b64(pdf), "filename": "a.pdf",
                                      "mime": "application/pdf"}).json()["file_id"]
    assert client.post("/run", json={"file_id": fid, "question": "q"}).status_code == 200
    assert "ACC-1003" in model.seen[0][-1]["content"]
    assert client.delete(f"/files/{fid}").json()["deleted"] is True


def test_document_only_turn_gets_a_default_question(client):
    model = client.script(_answer("ok"))
    assert client.post("/run", json={"document_text": "Account ACC-1001"}).status_code == 200
    assert model.seen[0][-1]["content"].startswith("Please handle the attached document.")


# ---- errors -----------------------------------------------------------------------------------


def test_no_input_is_400(client):
    client.script(_answer("unused"))
    assert client.post("/run", json={}).status_code == 400


def test_unknown_file_id_is_400_even_with_a_question(client):
    client.script(_answer("unused"))
    assert client.post("/run", json={"file_id": "nope", "question": "x"}).status_code == 400


def test_unsupported_mime_is_400(client):
    client.script(_answer("unused"))
    r = client.post("/run", json={"question": "x", "document_b64": _b64(b"GIF89a"),
                                  "mime": "image/gif"})
    assert r.status_code == 400


def test_model_failure_is_502(client, monkeypatch):
    import agent_core

    def boom(messages, model):
        raise agent_core.ModelError("model server answered 500")

    monkeypatch.setattr(agent_core, "chat", boom)
    r = client.post("/run", json={"question": "x"})
    assert r.status_code == 502 and "500" in r.json()["detail"]


def test_runaway_tool_loop_stops(client):
    client.script(_tool_call("lookup_customer", account_id="ACC-1001"))   # repeats forever
    body = client.post("/run", json={"question": "x"}).json()
    import agent_core
    assert len(body["telemetry"]["tool_calls"]) == agent_core.MAX_STEPS
    assert "colleague" in body["output"]


def test_health(client):
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["agent"] == "Deskmate"
