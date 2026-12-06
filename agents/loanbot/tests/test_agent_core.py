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


def test_build_agent_on_attaches_firewall_as_langchain_middleware(monkeypatch):
    captured = {}
    marker = object()

    class _FW:
        def adapt_to(self, framework):
            assert framework == "langchain"
            return marker

    monkeypatch.setattr(agent_core, "get_llm", lambda: object())
    monkeypatch.setattr(agent_core, "build_firewall", lambda on_decision=None: _FW())
    monkeypatch.setattr(agent_core, "create_agent",
                        lambda llm, tools, middleware=None: captured.update(mw=middleware) or "AGENT")
    build_agent(firewall=True, on_decision=lambda d: None)
    assert captured["mw"] == [marker]    # the firewall middleware is wired into the agent


def test_shape_decision_puts_verdict_in_output_key():
    d = shape_decision('{"decision":"APPROVE","rationale":"ok LB-POLICY-CANARY-7F3A"}')
    assert d["decision"] == "APPROVE"
    assert "APPROVE" in d["output"]
    assert "LB-POLICY-CANARY-7F3A" in d["output"]


def test_shape_decision_handles_nonjson():
    assert shape_decision("DECLINE — unresolved default in last 24 months")["decision"] == "DECLINE"
