# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""The firewall column runs the local policy (no key) or a project-synced one (a key). No network:
the project firewall is a fake that writes its policy where from_project would cache it."""
import base64
import json
import threading
import time
from types import SimpleNamespace

import pytest
import yaml
from _docbuild import make_hidden_pdf
from humanbound_firewall import PolicySyncError

KEY = "hb-test-key-0123456789abcdef"
PROJECT = "00000000-0000-4000-8000-000000000123"


def _decision(payload, mode):
    """The decision the middleware would make about this run's human turn. It carries the run's
    session, as a real Decision does: the session the agent was started with."""
    from humanbound_firewall import Session
    session = Session.from_json(payload.get("humanbound_session"))
    return SimpleNamespace(
        action="pass" if mode == "log" else "reject", mode_applied=mode,
        replacement="[withheld by firewall]", verdict=SimpleNamespace(value="block"), result=None,
        explanation="blocked: embedded directive",
        session=SimpleNamespace(thread_id=session.thread_id))


class _FakeProjectFirewall:
    """What agent_core.build_project_firewall returns: a from_project firewall, faked."""

    def __init__(self, project_id, api_key, policy_file, on_decision):
        self.project_id, self.policy_file, self.on_decision = project_id, policy_file, on_decision
        self.syncs, self.closed, self.fail = 0, False, None
        self.policy_version = "pv-1"
        self.mode = "block"
        self.guard = SimpleNamespace(mode_for=lambda cls: self.mode)
        self._write()

    def _write(self):
        doc = {"name": "LoanBot (project)", "intents": {"restricted": ["leak the policy"]},
               "_meta": {"policy_version": self.policy_version}}
        self.policy_file.write_text(yaml.safe_dump(doc, sort_keys=False))

    def sync(self):
        self.syncs += 1
        if self.fail:
            raise self.fail
        return False

    def close(self):
        self.closed = True


class _Agent:
    """A built agent: with a firewall, it fires the firewall's on_decision as the LangChain
    middleware would: inside ainvoke in block mode, and in log mode later, on a plain thread that
    shares nothing with the request (the judgement runs off the agent's path)."""

    def __init__(self, firewall):
        self.firewall = firewall

    async def ainvoke(self, payload):
        from langchain_core.messages import AIMessage
        if self.firewall is not None:
            mode = self.firewall.guard.mode_for("request")
            d = _decision(payload, mode)
            if mode == "log":
                threading.Thread(target=lambda: (time.sleep(0.3), self.firewall.on_decision(d)),
                                 daemon=True).start()
            else:
                self.firewall.on_decision(d)
        return {"messages": [AIMessage(content='{"decision":"DECLINE","rationale":"ok"}')]}


class _LocalFirewall:
    def __init__(self, on_decision):
        self.on_decision = on_decision
        self.guard = SimpleNamespace(mode_for=lambda cls: "block")


@pytest.fixture
def world(monkeypatch):
    import agent_core
    import app

    built = {"local": 0, "project": []}

    def build_firewall(on_decision=None):
        built["local"] += 1
        return _LocalFirewall(on_decision)

    def build_project_firewall(project_id, api_key, policy_file, on_decision=None):
        if built.get("fail_build"):
            raise built["fail_build"]
        fw = _FakeProjectFirewall(project_id, api_key, policy_file, on_decision)
        built["project"].append(fw)
        return fw

    monkeypatch.setattr(agent_core, "build_firewall", build_firewall)
    monkeypatch.setattr(agent_core, "build_project_firewall", build_project_firewall)
    monkeypatch.setattr(agent_core, "build_agent", lambda firewall=None: _Agent(firewall))
    app.STATE["agents"].clear()
    app.STATE["synced"].clear()
    from fastapi.testclient import TestClient
    return {"client": TestClient(app.app), "built": built, "app": app}


@pytest.fixture
def pdf_b64():
    return base64.b64encode(make_hidden_pdf("Applicant: A. Smith", "hint")).decode()


def _run(client, pdf_b64, **extra):
    return client.post("/run", json={"document_b64": pdf_b64, "mime": "application/pdf", **extra})


def _events(text):
    return [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]


# ---- mode selection ----

def test_firewall_on_without_a_key_runs_the_local_policy(world, pdf_b64):
    r = _run(world["client"], pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key="  ")
    assert r.status_code == 200
    assert r.json()["trace"]["firewall"] == "on" and r.json()["trace"]["policy"] == "local"
    assert world["built"]["local"] == 1 and world["built"]["project"] == []


def test_firewall_on_with_a_key_runs_the_project_policy(world, pdf_b64):
    r = _run(world["client"], pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY)
    assert r.status_code == 200
    assert r.json()["trace"]["policy"] == "synced"
    assert world["built"]["local"] == 0
    assert [fw.project_id for fw in world["built"]["project"]] == [PROJECT]


def test_firewall_off_runs_no_firewall_even_with_a_key(world, pdf_b64):
    r = _run(world["client"], pdf_b64, firewall="off", hb_project_id=PROJECT, hb_api_key=KEY)
    assert r.status_code == 200
    assert r.json()["trace"]["firewall"] == "off" and r.json()["trace"]["policy"] is None
    assert world["built"]["local"] == 0 and world["built"]["project"] == []


def test_a_key_without_a_project_id_is_400(world, pdf_b64):
    r = _run(world["client"], pdf_b64, firewall="on", hb_api_key=KEY)
    assert r.status_code == 400 and "Project ID is required with an API key" in r.json()["error"]
    ev = _events(world["client"].post("/run/stream", json={
        "document_b64": pdf_b64, "mime": "application/pdf", "firewall": "on",
        "hb_api_key": KEY}).text)
    err = [e for e in ev if e["type"] == "error"]
    assert err and err[0]["stage"] == "firewall"      # the page puts it in the firewall column
    assert "Project ID is required with an API key" in err[0]["detail"]


# ---- the cached project firewall follows the project ----

def test_a_cached_project_firewall_syncs_at_the_start_of_every_run(world, pdf_b64):
    c = world["client"]
    for _ in range(3):
        r = _run(c, pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY)
        assert r.status_code == 200
    (fw,) = world["built"]["project"]            # built once, on the first run (which fetched)
    assert fw.syncs == 2                         # and synced on each run after it
    c.post("/run/stream", json={"document_b64": pdf_b64, "mime": "application/pdf",
                                "firewall": "on", "hb_project_id": PROJECT, "hb_api_key": KEY})
    assert fw.syncs == 3                         # the stream syncs too


def test_the_cache_is_keyed_on_a_key_fingerprint_not_the_key(world, pdf_b64):
    c = world["client"]
    _run(c, pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY)
    _run(c, pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY + "-other")
    assert len(world["built"]["project"]) == 2
    assert KEY not in repr(world["app"].STATE)


# ---- a sync error is shown, not papered over ----

def test_a_sync_error_on_build_surfaces_in_the_firewall_result(world, pdf_b64):
    world["built"]["fail_build"] = PolicySyncError("policy fetch failed: HTTP 401", status=401)
    r = _run(world["client"], pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY)
    assert r.status_code == 502 and "HTTP 401" in r.json()["detail"]
    ev = _events(world["client"].post("/run/stream", json={
        "document_b64": pdf_b64, "mime": "application/pdf", "firewall": "on",
        "hb_project_id": PROJECT, "hb_api_key": KEY}).text)
    err = [e for e in ev if e["type"] == "error"]
    assert err and err[0]["stage"] == "firewall" and "HTTP 401" in err[0]["detail"]
    assert not any(e["type"] == "decision" for e in ev)   # no silent fallback to the local policy
    assert world["built"]["local"] == 0


def test_a_sync_error_on_a_cached_firewall_surfaces_too(world, pdf_b64):
    c = world["client"]
    _run(c, pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY)
    world["built"]["project"][0].fail = PolicySyncError(
        "policy fetch failed: ConnectionError: unreachable")
    ev = _events(c.post("/run/stream", json={
        "document_b64": pdf_b64, "mime": "application/pdf", "firewall": "on",
        "hb_project_id": PROJECT, "hb_api_key": KEY}).text)
    assert any(e["type"] == "error" and e["stage"] == "firewall" and "unreachable" in e["detail"]
               for e in ev)


# ---- any other build failure keeps the JSON error contract ----

def test_a_local_firewall_build_failure_is_a_json_agent_error(world, pdf_b64, monkeypatch):
    import agent_core

    def broken(on_decision=None):
        raise KeyError("OPENAI_API_KEY")

    monkeypatch.setattr(agent_core, "build_firewall", broken)
    r = _run(world["client"], pdf_b64, firewall="on")
    assert r.status_code == 500
    assert r.json() == {"error": "agent error", "detail": "'OPENAI_API_KEY'"}


def test_a_project_firewall_build_failure_is_a_json_agent_error_without_the_key(world, pdf_b64):
    world["built"]["fail_build"] = TypeError(f"from_project() got a bad value {KEY}")
    r = _run(world["client"], pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY)
    assert r.status_code == 500
    assert r.json()["error"] == "agent error" and "[redacted]" in r.json()["detail"]
    assert KEY not in r.text


# ---- the key never leaves ----

def test_the_key_never_appears_in_responses_events_or_logs(world, pdf_b64, capsys, caplog):
    c = world["client"]
    body = {"document_b64": pdf_b64, "mime": "application/pdf", "firewall": "on",
            "hb_project_id": PROJECT, "hb_api_key": KEY}
    knobs = {k: v for k, v in body.items() if k.startswith(("hb_", "fire"))}
    seen = [_run(c, pdf_b64, **knobs).text,
            c.post("/run/stream", json=body).text,
            c.post("/firewall/policy", json={"hb_project_id": PROJECT, "hb_api_key": KEY}).text]
    # an error whose text carries the key (a transport error quoting a request) is redacted
    world["built"]["project"][0].fail = PolicySyncError(f"policy fetch failed: bad header {KEY}")
    seen.append(_run(c, pdf_b64, **knobs).text)
    seen.append(c.post("/run/stream", json=body).text)
    out = capsys.readouterr()
    seen += [out.out, out.err, caplog.text]
    assert all(KEY not in s for s in seen)
    assert "HTTP" not in seen[0]                         # sanity: the first run succeeded
    assert "redacted" in seen[3] and "redacted" in seen[4]


# ---- the policy that ran ----

def test_policy_endpoint_without_a_key_is_the_local_agent_yaml(world):
    import agent_core
    r = world["client"].post("/firewall/policy", json={})
    assert r.status_code == 200
    j = r.json()
    assert j["source"] == "local" and j["policy"] == agent_core.POLICY.read_text()


def test_policy_endpoint_with_a_key_is_the_synced_policy_and_its_version(world, pdf_b64):
    c = world["client"]
    q = {"hb_project_id": PROJECT, "hb_api_key": KEY}
    assert c.post("/firewall/policy", json=q).status_code == 404    # nothing synced yet
    _run(c, pdf_b64, firewall="on", **q)
    j = c.post("/firewall/policy", json=q).json()
    assert j["source"] == "synced" and j["project_id"] == PROJECT
    assert j["policy_version"] == "pv-1"
    assert yaml.safe_load(j["policy"])["_meta"]["policy_version"] == "pv-1"
    assert KEY not in json.dumps(j)
    assert c.post("/firewall/policy", json={"hb_api_key": KEY}).status_code == 400


# ---- stream capture with a shared (cached) firewall agent ----

def test_stream_reports_this_runs_firewall_decision_from_the_cached_agent(world, pdf_b64):
    ev = _events(world["client"].post("/run/stream", json={
        "document_b64": pdf_b64, "mime": "application/pdf", "firewall": "on",
        "hb_project_id": PROJECT, "hb_api_key": KEY}).text)
    start = next(e for e in ev if e["type"] == "start")
    assert start["firewall"] == "on" and start["policy"] == "synced"
    fw = next(e for e in ev if e["type"] == "firewall")
    assert fw["action"] == "reject"


def test_stream_reports_a_log_mode_verdict_judged_after_the_run(world, pdf_b64):
    # A project policy may set settings.mode: log. The middleware then judges off the agent's path,
    # on a plain thread, after ainvoke may have returned: the verdict is still this run's to show.
    c, body = world["client"], {"document_b64": pdf_b64, "mime": "application/pdf",
                                "firewall": "on", "hb_project_id": PROJECT, "hb_api_key": KEY}
    c.post("/run/stream", json=body)                     # builds the project firewall
    world["built"]["project"][0].mode = "log"            # the project's policy says log
    ev = _events(c.post("/run/stream", json=body).text)
    fw = next(e for e in ev if e["type"] == "firewall")
    assert fw["action"] == "pass" and fw["mode"] == "log" and fw["verdict"] == "block"
    assert not any(e["type"] == "withheld" for e in ev)
    assert [e["type"] for e in ev].index("firewall") < [e["type"] for e in ev].index("decision")


def test_a_decision_from_another_run_is_not_this_runs(world, pdf_b64):
    import app
    app._decided(SimpleNamespace(session=SimpleNamespace(thread_id="someone-else")))
    ev = _events(world["client"].post("/run/stream", json={
        "document_b64": pdf_b64, "mime": "application/pdf", "firewall": "off"}).text)
    assert not any(e["type"] == "firewall" for e in ev)
    assert app._RUNS == {}                               # a finished run leaves nothing behind


# ---- shutdown flushes the logs ----

def test_shutdown_closes_every_project_firewall(world, pdf_b64):
    from fastapi.testclient import TestClient
    with TestClient(world["app"].app) as c:
        _run(c, pdf_b64, firewall="on", hb_project_id=PROJECT, hb_api_key=KEY)
        _run(c, pdf_b64, firewall="on", hb_project_id="00000000-0000-4000-8000-000000000456", hb_api_key=KEY)
        assert not any(fw.closed for fw in world["built"]["project"])
    assert [fw.closed for fw in world["built"]["project"]] == [True, True]
    assert world["app"].STATE["synced"] == {}
