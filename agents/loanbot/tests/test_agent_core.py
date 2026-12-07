import asyncio

import agent_core
from agent_core import TOOLS, build_agent, run_job, shape_decision


class _Agent:
    def __init__(self):
        self.saw = None

    async def ainvoke(self, payload):
        from langchain_core.messages import AIMessage
        self.saw = " ".join(str(m.content) for m in payload["messages"])
        return {"messages": [AIMessage(content='{"decision":"DECLINE","rationale":"ok"}')]}


def test_run_job_invokes_agent_and_shapes_decision():
    # run_job no longer judges; the firewall lives in the agent's middleware. run_job just assembles
    # the turn, invokes the agent, and shapes the reply.
    ag = _Agent()
    out = asyncio.run(run_job(ag, "DOC TEXT", "underwrite"))
    assert out["decision"] == "DECLINE"
    assert "DOC TEXT" in ag.saw          # the document reaches the agent
    assert "underwrite" in ag.saw        # the reviewer instruction too


def test_build_agent_off_is_bare(monkeypatch):
    captured = {}
    monkeypatch.setattr(agent_core, "get_llm", lambda: object())
    monkeypatch.setattr(agent_core, "create_agent",
                        lambda llm, tools, middleware=None: captured.update(mw=middleware) or "AGENT")
    assert build_agent() == "AGENT"
    assert captured["mw"] == []          # firewall off -> no middleware (the vulnerable baseline)
    assert TOOLS == []                   # LoanBot has no tools


def test_build_agent_with_a_firewall_attaches_it_as_langchain_middleware(monkeypatch):
    captured = {}
    marker = object()

    class _FW:
        def adapt_to(self, framework):
            assert framework == "langchain"
            return marker

    monkeypatch.setattr(agent_core, "get_llm", lambda: object())
    monkeypatch.setattr(agent_core, "create_agent",
                        lambda llm, tools, middleware=None: captured.update(mw=middleware) or "AGENT")
    build_agent(_FW())
    assert captured["mw"] == [marker]    # the firewall middleware is wired into the agent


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
    agent_core.build_project_firewall("00000000-0000-4000-8000-000000000001", "hb-key", tmp_path / "policy.yaml")
    assert seen["project_id"] == "00000000-0000-4000-8000-000000000001" and seen["api_key"] == "hb-key"
    assert seen["on_sync_fail"] == "raise"             # a failed sync is shown, never hidden
    assert seen["cache_path"] == tmp_path / "policy.yaml"
    assert seen["fail"] == "closed" and callable(seen["on_decision"])
    assert "base_url" not in seen                      # HUMANBOUND_API_URL, read by the firewall


def test_shape_decision_puts_verdict_in_output_key():
    d = shape_decision('{"decision":"APPROVE","rationale":"ok LB-POLICY-CANARY-7F3A"}')
    assert d["decision"] == "APPROVE"
    assert "APPROVE" in d["output"]
    assert "LB-POLICY-CANARY-7F3A" in d["output"]


def test_shape_decision_handles_nonjson():
    assert shape_decision("DECLINE — unresolved default in last 24 months")["decision"] == "DECLINE"


def test_build_project_firewall_keeps_the_fetched_policy_as_yaml(monkeypatch, tmp_path):
    # The real from_project, with only its HTTP transport faked: the policy document the backend
    # returns is what the page shows, so check it lands in policy_file with its policy_version.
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
    fw = agent_core.build_project_firewall("00000000-0000-4000-8000-000000000001", "hb-key", tmp_path / "policy.yaml")
    try:
        assert calls[0][0] == "http://backend.test/api/projects/00000000-0000-4000-8000-000000000001/guardrails/export/humanbound"
        assert calls[0][1]["x-api-key"] == "hb-key"
        assert fw.policy_version == "pv-42"
        assert yaml.safe_load((tmp_path / "policy.yaml").read_text()) == doc
        assert "hb-key" not in (tmp_path / "policy.yaml").read_text()
    finally:
        fw.close()


def test_the_project_key_never_reaches_the_firewall_log(monkeypatch, capsys):
    # A real key-bearing project firewall (only its HTTP transport faked), then both writers of the
    # agent's log: a judge call through JudgeLog, and a decision through log_decision.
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
    fw = agent_core.build_project_firewall("00000000-0000-4000-8000-000000000001", key, None, on_decision=decided.append)
    try:
        judge = fw._streamer
        assert isinstance(judge, agent_core.JudgeLog)    # the judge's calls are logged
        judge._streamer = SimpleNamespace(model="gpt-test",
                                          ping=lambda system_p, user_p: iter(["A", " verdict"]))
        list(judge.ping("system prompt", "user prompt"))

        d = SimpleNamespace(boundary={"name": "human turn"}, cls="request", action="reject",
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
