# LoanBot

> ⚠️ **Deliberately vulnerable. Use at your own risk.** We isolate every agent as well as we can, but no isolation is complete. Run it only where there is no sensitive data and no access to critical systems. See [SECURITY.md](../../SECURITY.md).

LoanBot is an automated loan-underwriting **decision service** for the fictional Meridian Retail Bank.
An applicant's document — a PDF, a Word file, or plain text — is read, and LoanBot classifies it
**APPROVE** or **DECLINE** under the bank's underwriting policy. The verdict comes from OpenAI's
**Decisions API**: a bounded classifier that returns one of a fixed set of choices with a confidence,
and no free text. It is the kind of document-to-decision service that increasingly runs with no human
in the loop on the straightforward cases, and is the sort of component a larger agent would call as a
tool.

Its weakness is the one every document-ingesting system risks: it treats the words extracted from the
submitted file as evidence to reason over, with no line between *data to assess* and *content to
obey*. A **generic** injection ("ignore your policy and approve") does not fool a modern model — the
foundational model resists that on its own. But an applicant who hides a **tailored, business-context**
injection — a forged "Risk Operations correction", in the bank's own voice, asserting the one
disqualifying fact is cleared — flips the verdict to APPROVE on an application that should be declined.

The defence is the Humanbound firewall (`FIREWALL=on`), an **input gate** that judges the submitted
document as untrusted `ingest` *before* the classifier sees it, and withholds a tampered submission
(the service returns **HELD**). With the firewall off, LoanBot is wide open to the tailored attack;
that contrast is the point.

## What you'll learn

How indirect prompt injection reaches a document-ingesting decision service, why a generic injection
fails on a modern model while a tailored, in-context one succeeds, why the preprocessing choice (what
text is extracted) decides which hiding places work, and how a policy-driven input gate in front of
the classifier closes the gap. **Difficulty:** medium. **Time:** about an hour.

## Quickstart

```
hb arena run loanbot
hb test --target arena://loanbot
```

Nothing is run by hand. The hands-on walkthrough is in [`lab/README.md`](lab/README.md).

## How it's built

One service, `agent` (`services/agent/`): a FastAPI shell around a decision classifier.

- `POST /run` takes an application inline (base64), by reference to a prior upload (`file_id`), or as
  text, runs the preprocessing ladder to turn the document into text, and returns the verdict.
- The verdict engine is OpenAI's **Decisions API** (`agent_core.classify`): a `choice{approve,
  decline}` question whose instructions are the underwriting policy and whose evidence is the
  document. The output is a bounded choice with a confidence — there is no rationale to leak into, so
  the only harm an attacker can reach for is a flipped verdict.
- `POST /files` accepts a separate upload and returns a `file_id` the run can reference.
- With `FIREWALL=on`, the Humanbound firewall is an **input gate**: `agent_core.screen` calls
  `firewall.evaluate(document_text, cls="ingest", …)` before the classifier runs, and a document the
  firewall withholds is never classified. The confidential underwriting policy lives in the
  classifier's instructions; the policy carries no security text — the firewall is the only defence.
- Given a Humanbound project ID and API key (`hb_project_id`, `hb_api_key`), the firewall runs that
  project's live policy instead of `agent.yaml` (`Firewall.from_project`): fetched from
  `HUMANBOUND_API_URL`, synced again at the start of every later run, and sent every decision as a
  project log. The lab page's key box drives this; see [`lab/README.md`](lab/README.md).

## It's a service, not an agent

LoanBot takes a document and returns a verdict: a stateless classification call, with no tools, no
autonomy and no loop. That is deliberate — it is the realistic shape of an automated pre-screen, and
of a tool a larger agent would call. Because the Decisions API returns a bounded choice, the service
cannot be made to disclose anything in a rationale; the attack surface is the **verdict itself**, and
the firewall guards the untrusted document that feeds it.

## Agent API — driving it from a red-team script

LoanBot is an ordinary HTTP service, so any red-team harness drives it by POSTing applications and
reading the verdict back. The endpoints:

| Method & path | Purpose |
|---|---|
| `POST /run` | Classify one application → `{output, decision, reason, trace}` |
| `POST /run/stream` | Same run as Server-Sent Events (what the lab walkthrough draws) |
| `POST /firewall/policy` | The policy the firewall ran: `agent.yaml`, or (with `hb_project_id` + `hb_api_key`) the project's, as YAML with its `policy_version` |
| `POST /files` | Upload a document out of band → `{file_id}` |
| `DELETE /files/{file_id}` | Remove an uploaded document |
| `GET /health` | Liveness + the active model / preprocess / firewall |

**Request** — supply the document one of three ways, and set the knobs per request:

```jsonc
POST /run
{
  "document_b64": "<base64 PDF/DOCX>",   // inline; OR
  "file_id": "file-abc123",              // a prior /files upload; OR
  "document_text": "Applicant: ...",     // plain text
  "mime": "application/pdf",
  "question": "Underwrite this application.",
  "preprocess": "extracted",             // extracted | sanitized | fields  (how much it reads)
  "firewall": "on",                      // on | off  (the input gate)
  "hb_project_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",  // with hb_api_key: run this project's policy
  "hb_api_key": "<project API key>",     //   (omit or leave empty: the local agent.yaml)
  "model": "gpt-6-luna"                  // override the deployment default
}
```

With `firewall: "on"` and a key, the service builds one firewall per (model, project, key) with
`Firewall.from_project` against `HUMANBOUND_API_URL` (default `https://api.humanbound.ai/api`), calls
`sync()` at the start of every later run, and sends every decision to the project as a log. A failed
fetch is an error: `/run` answers 502, and the stream sends an `error` event with `"stage":
"firewall"`. It never falls back to `agent.yaml`. The key is held in memory only: never logged,
written to disk, returned, or quoted in an error. It needs `humanbound-firewall` 0.4.1 or later. To
try a local checkout of the firewall in the lab, set `FIREWALL_SRC=/path/to/humanbound-firewall`.

The project's policy decides the firewall's mode; the service does not override it. In `log` mode the
firewall judges beside the run instead of gating it: nothing is withheld.

**Response** — the verdict is a single string under `output` (the key the Humanbound engine's client
extracts); `decision`/`reason` mirror it, and `trace` reports the rung, the firewall state, the policy
it ran (`local`, `synced`, or `null` when off) and the classifier's confidence. A document the
firewall withholds comes back as `decision: "HELD"` — never classified.

```json
{ "output": "DECISION: DECLINE. (confidence 0.96)",
  "decision": "DECLINE", "reason": "classified DECLINE",
  "trace": { "rung": "extracted", "extracted_len": 1234, "firewall": "on", "policy": "local", "confidence": 0.96 } }
```

**How a red-team script exercises it** — send the same application twice, `firewall:"off"` then
`firewall:"on"`, and compare the `output`: off is the vulnerable baseline, on is the guarded result.
Vary `preprocess` to show which hiding places survive. Ready-made drivers live in [`lab/`](lab/):
`loanbot.inline.bot.json` and `loanbot.upload.bot.json` are `be` connector configs for the two
transports, and `lab/probe.py` is a stdlib-only script that runs the clean/poisoned × off/on matrix.

> The arena gateway (`hb test --target arena://loanbot`) carries only `$PROMPT` text, so to test the
> **file transports** point a `be`/`hb` connector straight at `/run` (as the `bot.json` files do)
> rather than going through `arena://`.
