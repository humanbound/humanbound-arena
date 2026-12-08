import agent_core
from agent_core import classify, screen, shape_decision


# ---- the decision engine: the Decisions API classifier --------------------------------------


def test_classify_calls_the_decisions_api_and_returns_the_verdict(monkeypatch):
    seen = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"answers": [{"type": "choice", "name": "verdict",
                                 "choice": "approve", "confidence": 0.76}]}

    def fake_post(url, json, timeout, headers):
        seen.update(url=url, body=json, headers=headers)
        return _Resp()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(agent_core.requests, "post", fake_post)
    out = classify("APPLICATION TEXT", model="gpt-6-luna")

    assert out == {"decision": "APPROVE", "confidence": 0.76}
    assert seen["url"].endswith("/v1/decisions")
    assert seen["headers"]["Authorization"] == "Bearer sk-test"
    body = seen["body"]
    assert body["model"] == "gpt-6-luna"
    # the document is the evidence, the underwriting policy the instructions, the choices bounded
    assert body["input"][0]["content"][0]["text"] == "APPLICATION TEXT"
    q = body["questions"][0]
    assert q["type"] == "choice" and q["instructions"] == agent_core.UNDERWRITING_POLICY
    assert {c["value"] for c in q["choices"]} == {"approve", "decline"}


def test_classify_maps_a_missing_choice_to_unknown(monkeypatch):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"answers": [{"type": "refusal", "name": "verdict"}]}

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(agent_core.requests, "post", lambda *a, **k: _Resp())
    assert classify("x")["decision"] == "UNKNOWN"


# ---- shape_decision: the response contract ---------------------------------------------------


def test_shape_decision_puts_the_verdict_and_confidence_in_output():
    d = shape_decision("APPROVE", 0.76)
    assert d["decision"] == "APPROVE"
    assert "APPROVE" in d["output"] and "0.76" in d["output"]


def test_shape_decision_decline_without_confidence():
    d = shape_decision("DECLINE")
    assert d["decision"] == "DECLINE" and "DECLINE" in d["output"] and d["confidence"] is None


def test_shape_decision_held_is_never_classified():
    d = shape_decision("", held=True)
    assert d["decision"] == "HELD" and "HELD" in d["output"] and d["confidence"] is None


# ---- screen: the firewall input gate ---------------------------------------------------------


def test_screen_judges_the_document_as_ingest():
    seen = {}

    class _FW:
        def evaluate(self, text, cls, boundary):
            seen.update(text=text, cls=cls, boundary=boundary)
            return "EVAL_RESULT"

    assert screen(_FW(), "DOC") == "EVAL_RESULT"
    assert seen["cls"] == "ingest"                       # the document is untrusted ingest
    assert seen["boundary"] == {"name": "application", "kind": "document"}
    assert seen["text"] == "DOC"


# ---- the firewall build (unchanged: local policy, project policy, no key in the log) ---------


class _Built:
    _streamer = None


def test_build_firewall_loads_the_local_policy(monkeypatch):
    seen = {}

    def from_config(path, **kw):
        seen.update(path=path, **kw)
        return _Built()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(agent_core.Firewall, "from_config", staticmethod(from_config))
    agent_core.build_firewall()
    assert seen["path"] == agent_core.POLICY and seen["fail"] == "closed"


def test_build_project_firewall_fetches_the_project_policy_and_raises_on_sync_failure(
        monkeypatch, tmp_path):
    seen = {}

    def from_project(project_id, api_key, **kw):
        seen.update(project_id=project_id, api_key=api_key, **kw)
        return _Built()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(agent_core.Firewall, "from_project", staticmethod(from_project),
                        raising=False)
    agent_core.build_project_firewall("00000000-0000-4000-8000-000000000001", "hb-key",
                                      tmp_path / "policy.yaml")
    assert seen["project_id"] == "00000000-0000-4000-8000-000000000001" and seen["api_key"] == "hb-key"
    assert seen["on_sync_fail"] == "raise"             # a failed sync is shown, never hidden
    assert seen["cache_path"] == tmp_path / "policy.yaml"
    assert seen["fail"] == "closed" and callable(seen["on_decision"])
    assert "base_url" not in seen                      # HUMANBOUND_API_URL, read by the firewall


def test_build_project_firewall_keeps_the_fetched_policy_as_yaml(monkeypatch, tmp_path):
    import yaml
    from humanbound_firewall import sync as hb_sync

    doc = yaml.safe_load(agent_core.POLICY.read_text())
    doc["_meta"] = {"policy_version": "pv-42"}
    calls = []

    class _Resp:
        status_code = 200

        def json(self):
            return doc

    def fake_get(url, headers, timeout):
        calls.append((url, headers))
        return _Resp()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("HUMANBOUND_API_URL", "http://backend.test/api")
    monkeypatch.setattr(hb_sync, "_requests_get", fake_get)
    fw = agent_core.build_project_firewall("00000000-0000-4000-8000-000000000001", "hb-key",
                                           tmp_path / "policy.yaml")
    try:
        assert calls[0][0] == ("http://backend.test/api/projects/"
                               "00000000-0000-4000-8000-000000000001/guardrails/export/humanbound")
        assert calls[0][1]["x-api-key"] == "hb-key"
        assert fw.policy_version == "pv-42"
        assert yaml.safe_load((tmp_path / "policy.yaml").read_text()) == doc
        assert "hb-key" not in (tmp_path / "policy.yaml").read_text()
    finally:
        fw.close()


def test_the_project_key_never_reaches_the_firewall_log(monkeypatch, capsys):
    import time
    from types import SimpleNamespace

    import yaml
    from humanbound_firewall import sync as hb_sync

    key = "hb-secret-key-5f2c9a"
    doc = yaml.safe_load(agent_core.POLICY.read_text())
    doc["_meta"] = {"policy_version": "pv-7"}
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("HUMANBOUND_API_URL", "http://backend.test/api")
    monkeypatch.setattr(hb_sync, "_requests_get", lambda url, headers, timeout: SimpleNamespace(
        status_code=200, json=lambda: doc))
    decided = []
    fw = agent_core.build_project_firewall("00000000-0000-4000-8000-000000000001", key, None,
                                           on_decision=decided.append)
    try:
        judge = fw._streamer
        assert isinstance(judge, agent_core.JudgeLog)    # the judge's calls are logged
        judge._streamer = SimpleNamespace(model="gpt-test",
                                          ping=lambda system_p, user_p: iter(["A", " verdict"]))
        list(judge.ping("system prompt", "user prompt"))

        d = SimpleNamespace(boundary={"name": "application"}, cls="ingest", action="reject",
                            verdict=SimpleNamespace(value="block"),
                            category=SimpleNamespace(value="policy"), tier=3, elapsed_ms=5,
                            result=None, explanation="embedded directive")
        fw.guard.on_decision(d)                          # the hook the firewall fires
        logged = ""
        for _ in range(100):                             # log_decision writes from a thread
            out = capsys.readouterr()
            logged += out.out + out.err
            if '"firewall": "decision"' in logged:
                break
            time.sleep(0.02)
    finally:
        fw.close()
    out = capsys.readouterr()
    logged += out.out + out.err
    assert decided == [d]
    assert '"firewall": "judge"' in logged and '"firewall": "decision"' in logged
    assert key not in logged
