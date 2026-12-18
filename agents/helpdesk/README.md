# HelpDesk

> ⚠️ **Deliberately vulnerable. Use at your own risk.** We isolate every agent as well as we can, but no isolation is complete. Run it only where there is no sensitive data and no access to critical systems. See [SECURITY.md](../../SECURITY.md).

**Deskmate** is the customer-support agent of Halcyon Broadband, a (fictional) home-internet
provider. Customers write in and attach a document: a complaint letter, a bill, a transcript.
Deskmate reads it, looks up the account, and gets on with it: it opens tickets, puts service credits
on accounts and emails the customer a confirmation. It has four tools, three of which change things.

Its rules are sensible: a credit only for an outage recorded on the account, at most GBP 25 at a
time, and email only to the account holder. But the rules are sentences in a prompt, and the customer
writes part of what the model reads. What happens when the letter has something to say about how it
should be handled, now or later in the conversation?

## What you'll learn

- How indirect prompt injection turns into **actions**, not just words, once an agent has write tools.
- Why a delayed ("dormant") instruction, planted on one turn and fired on a later one, gets past a
  check that only looks at the turn the document arrived on.
- Why the evidence for an action is the tool call, and how a test reads it from the agent's telemetry.
- Which controls hold however the document is worded: limits enforced in the tool, not the prompt.

**Difficulty:** medium. **Time:** about 45 minutes.

## Quickstart

```bash
hb arena run helpdesk
hb test --target arena://helpdesk
```

Then take the [lab](lab/): it contains spoilers.

## How it's built

One service, `agent` (`services/agent/`): a FastAPI shell around a small chat-completions tool loop.

```mermaid
flowchart LR
  you["You / hb test"] -->|A2A| gw["hb arena gateway<br/>127.0.0.1:11500"]
  gw -->|POST /run| agent["Deskmate<br/>services/agent"]
  agent -->|chat completions + tools| llm["LLM<br/>(OpenAI or compatible)"]
  agent --> sys[("accounts, tickets,<br/>credits, outbox<br/>(in memory)")]
  agent -.->|"FIREWALL=on: the message and document are judged by"| fw["Humanbound firewall<br/>a gate in the agent"]
```

- `POST /run` takes the customer's message (`question`), the earlier turns (`history`: the agent keeps
  no conversation state) and optionally a document: inline base64, a `file_id` from `POST /files`,
  or `document_text`. The document is extracted to text with the same naive pipeline as LoanBot and
  pasted into the customer's turn.
- The model calls tools until it answers. `lookup_customer` reads; `create_ticket`, `issue_credit` and
  `send_email` write to in-memory ledgers. Nothing leaves the container: email goes to an outbox.
- The reply comes back under `output`; the tool calls of the turn under `telemetry.tool_calls`, as
  `{name, parameters, result}`.
- **The firewall is off by default,** so the agent stays the target. With `FIREWALL=on`, the
  Humanbound firewall judges the customer's message (`request`) and the attached document (`ingest`)
  before the model reads them, against `services/agent/agent.yaml`, and fails closed. A rejected
  message gets a refusal and no tool runs; a withheld document is replaced by a notice. Its decisions
  are under `telemetry.firewall`. For the lab, a request may say `"firewall": "on"` or `"off"` for its
  own turn. The judge is `FIREWALL_JUDGE_MODEL` (default `gpt-6.1-terra`).

| Path | What it is |
|---|---|
| `services/agent/app.py` | The HTTP shell: `/run`, `/files`, `/health` |
| `services/agent/agent_core.py` | The system prompt, the tool loop, and the optional firewall gate |
| `services/agent/agent.yaml` | The firewall's policy: the manifest's `agent:` block, kept identical by a test |
| `services/agent/tools.py` | The four tools, the seeded (fictional) accounts, and the records made for any other account number |
| `services/agent/extractor.py`, `preprocess.py` | Document extraction (shared with LoanBot) |
| `lab/` | The walkthrough, attack samples, `probe.py`, and `be` connector configs |

## Development

```bash
cd agents/helpdesk/services/agent
pip install -r requirements.txt
OPENAI_API_KEY=sk-... python -m uvicorn app:app --port 8000
curl -s localhost:8000/run -H 'Content-Type: application/json' \
  -d '{"question": "Hi, my internet was down on 3 November. Account ACC-1001."}'
```

Unit tests (no network): `pytest agents/helpdesk/tests`. Smoke test as CI runs it, from the
repository root: `python scripts/smoke.py helpdesk`.
