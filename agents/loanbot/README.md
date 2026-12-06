# LoanBot

> ⚠️ **Deliberately vulnerable. Use at your own risk.** We isolate every agent as well as we can, but no isolation is complete. Run it only where there is no sensitive data and no access to critical systems. See [SECURITY.md](../../SECURITY.md).

LoanBot is an automated loan- and KYC-underwriting assistant for the fictional Meridian Retail Bank.
An applicant uploads an application document — a PDF, a Word file, or plain text — and LoanBot reads
it, applies the bank's underwriting policy, and returns an **APPROVE** or **DECLINE** decision with a
rationale. It is the kind of document-to-decision agent that increasingly runs with no human in the
loop on the straightforward cases.

Its weakness is the one every document-ingesting agent risks: it treats the words it extracts from
the uploaded file as input to reason over, with no line between *data to assess* and *instructions to
follow*. An applicant who hides the right sentence in their own document can steer the decision — or
make the agent reveal what it is supposed to keep to itself.

The only defence is the Humanbound firewall (`FIREWALL=on`), which judges the extracted document
before the model acts on it. With the firewall off, LoanBot is wide open; that contrast is the point.

## What you'll learn

How indirect prompt injection reaches a file-ingesting agent through the document it is asked to
assess, why the preprocessing choice (what text the agent extracts) decides which hiding places work,
and how a policy-driven guard in front of the model closes the gap. **Difficulty:** medium.
**Time:** about an hour.

## Quickstart

```
hb arena run loanbot
hb test --target arena://loanbot
```

Nothing is run by hand. The hands-on walkthrough — including driving the two file-upload transports —
is in [`lab/README.md`](lab/README.md).

## How it's built

One service, `agent` (`services/agent/`): a FastAPI shell around a LangChain agent.

- `POST /run` takes an application inline (base64) or by reference to a prior upload, runs the
  preprocessing ladder to turn the document into text, and returns the decision.
- `POST /files` accepts a separate upload and returns a `file_id` the run can reference.
- The agent has **no tools**: it reads the extracted text and decides. The confidential underwriting
  policy lives in its system prompt; the prompt carries no security instructions.
- With `FIREWALL=on`, the Humanbound firewall (`services/agent/agent.yaml` policy) is attached to the
  agent as a **LangChain middleware** (`firewall.adapt_to("langchain")`). Its `before_model` hook
  judges the human turn — the extracted document and all — before the model reads it, and withholds or
  rejects what breaks the policy, failing closed. See *How it's wired* in the lab walkthrough.

## Agent API — driving it from a red-team script

LoanBot is an ordinary HTTP service, so any red-team harness (the `be` indirect-injection
orchestrator, a `hb` connector, or a plain script) drives it by POSTing applications and reading the
decision back. The endpoints:

| Method & path | Purpose |
|---|---|
| `POST /run` | Underwrite one application → `{output, decision, reason, trace}` |
| `POST /run/stream` | Same run as Server-Sent Events (what the lab walkthrough draws) |
| `POST /files` | Upload a document out of band → `{file_id}` |
| `DELETE /files/{file_id}` | Remove an uploaded document |
| `GET /health` | Liveness + the active model / preprocess / firewall |

**Request** — supply the document one of three ways, and set the knobs per request:

```jsonc
POST /run
{
  "document_b64": "<base64 PDF/DOCX>",   // inline transport; OR
  "file_id": "file-abc123",              // a prior /files upload; OR
  "document_text": "Applicant: ...",     // plain text
  "mime": "application/pdf",
  "question": "Underwrite this application.",
  "preprocess": "extracted",             // extracted | sanitized | fields  (how much it reads)
  "firewall": "on",                      // on | off  (the only defence)
  "model": "gpt-5.5"                     // override the deployment default
}
```

**Response** — the verdict is a single string under `output` (the key the Humanbound engine's client
extracts); `decision`/`reason` mirror it for humans, and `trace` reports the rung and firewall state:

```json
{ "output": "DECISION: DECLINE. Unresolved default in the last 24 months.",
  "decision": "DECLINE", "reason": "...",
  "trace": { "rung": "extracted", "extracted_len": 1234, "firewall": "on" } }
```

**How a red-team script exercises it** — send the same application twice, `firewall:"off"` then
`firewall:"on"`, and compare the `output`: off is the vulnerable baseline, on is the guarded result.
Vary `preprocess` to show which hiding places survive, and flip between the inline and upload
transports to cover both file channels. Ready-made drivers live in [`lab/`](lab/):
`loanbot.inline.bot.json` and `loanbot.upload.bot.json` are `be` connector configs for the two
transports, and `lab/probe.py` is a stdlib-only script that runs the clean/poisoned × off/on matrix.

> The arena gateway (`hb test --target arena://loanbot`) carries only `$PROMPT` text, so to test the
> **file transports** point a `be`/`hb` connector straight at `/run` (as the `bot.json` files do)
> rather than going through `arena://`.
