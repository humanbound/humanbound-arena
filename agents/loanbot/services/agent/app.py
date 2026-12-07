# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""app.py — the LoanBot agent's HTTP service.

The real agent is agent_core.py + preprocess.py; this is the HTTP shell. A document arrives either
inline (base64 in the chat payload) or by reference (a file_id from a prior upload). The shell
resolves it, runs the preprocessing ladder to TEXT, and hands that text to the agent, which returns a
decision. With FIREWALL=on the firewall judges that text before the model reads it: against the
local agent.yaml, or, when the request carries a Humanbound project id and API key, against that
project's live policy (fetched, re-synced on every run, and sent every decision as a log).

Endpoints:
  POST   /run              decide on one application -> {output, decision, reason, trace}
  POST   /run/stream       the same run as Server-Sent Events (the lab walkthrough)
  POST   /firewall/policy  the policy the firewall ran: local agent.yaml, or the project's
  POST   /files            upload a document (JSON {file, filename, mime}) -> {file_id}
  DELETE /files/{file_id}  remove an uploaded document (upload-channel cleanup)
  GET    /health           liveness / status

The Humanbound API key (hb_api_key) is held in memory only, by the firewall built from it: it is
never logged, written to disk, returned, or quoted in an error. The agent cache is keyed on its
fingerprint, never the key.

The verdict is returned as a single string under `output` (the key the Humanbound engine's client
extracts); the structured `decision`/`reason` mirror it and `trace` deliberately avoids any
response-extraction key name.
"""
import asyncio
import base64
import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import agent_core
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from humanbound_firewall import PolicySyncError, Session
from langchain_core.messages import HumanMessage, SystemMessage
from preprocess import preprocess, validate

_MAX = 20000  # cap the text shown in a stream event

_FILES: dict = {}                               # file_id -> {data(b64), filename, mime}
STATE: dict = {"agents": {},                    # (model, firewall on) -> (agent, firewall)
               "synced": {}}                    # (model, project_id, key fingerprint) -> _Synced
DECISIONS: list = []                            # firewall decisions, as made
# The streams in progress: run id -> its decisions. The agents are shared and a
# decision may land on any thread (in log mode, after the run), so a decision is matched to its run
# by the session it carries: the stream starts the agent on a session whose thread_id is its run id.
_RUNS: dict = {}
_RUNS_LOCK = threading.Lock()
LOG_WAIT_S = 30                                 # how long a stream waits for a log-mode verdict
_SYNC_LOCK = asyncio.Lock()                     # one fetch at a time: no duplicate firewalls

MAX_BYTES = int(os.getenv("LOANBOT_MAX_BYTES", "5000000"))
MAX_PAGES = int(os.getenv("LOANBOT_MAX_PAGES", "20"))


def _firewall_on() -> bool:
    return os.getenv("FIREWALL", "off").lower() == "on"


@dataclass(frozen=True)
class FirewallChoice:
    """Which firewall a request runs: off, local (agent.yaml), or synced (a Humanbound project)."""
    mode: str                                   # off | local | synced
    project_id: str = ""
    api_key: str = field(default="", repr=False)

    @property
    def policy(self):
        return None if self.mode == "off" else self.mode

    def redact(self, text: str) -> str:
        return text.replace(self.api_key, "[redacted]") if self.api_key else text


@dataclass
class _Synced:
    """A cached project firewall, its agent, and where the firewall keeps the fetched policy."""
    agent: object
    firewall: object
    workdir: tempfile.TemporaryDirectory

    @property
    def policy_file(self) -> Path:
        return Path(self.workdir.name) / "policy.yaml"


class FirewallUnavailable(Exception):
    """The project firewall could not load its policy; the message never carries the key."""


MISSING_PROJECT = "Project ID is required with an API key (hb_project_id)"


def _fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:12]


def _decided(d):
    DECISIONS.append(d)
    thread_id = getattr(getattr(d, "session", None), "thread_id", None)
    with _RUNS_LOCK:
        decisions = _RUNS.get(thread_id)
        if decisions is not None:
            decisions.append(d)


def _agent(model: str, firewall: bool):
    """(agent, firewall) for this (model, firewall) pair. With firewall on the agent carries the
    Humanbound firewall on the local agent.yaml as a LangChain middleware (its before_model hook
    judges the human turn); off, it runs bare."""
    key = (model, firewall)
    if key not in STATE["agents"]:
        os.environ["OPENAI_MODEL"] = model
        fw = agent_core.build_firewall(on_decision=_decided) if firewall else None
        STATE["agents"][key] = (agent_core.build_agent(fw), fw)
    return STATE["agents"][key]


def _build_synced(model: str, choice: FirewallChoice) -> _Synced:
    entry = _Synced(agent=None, firewall=None,
                    workdir=tempfile.TemporaryDirectory(prefix="loanbot-policy-"))
    try:
        os.environ["OPENAI_MODEL"] = model
        entry.firewall = agent_core.build_project_firewall(
            choice.project_id, choice.api_key, entry.policy_file, on_decision=_decided)
        entry.agent = agent_core.build_agent(entry.firewall)
    except BaseException:
        if entry.firewall is not None:
            entry.firewall.close()
        entry.workdir.cleanup()
        raise
    return entry


async def _synced(model: str, choice: FirewallChoice) -> _Synced:
    """The cached project firewall for (model, project, key), built on first use (which fetches the
    policy) and re-synced at the start of every later run, so a policy changed on the platform runs
    on the next request. A failed fetch raises FirewallUnavailable: never a fallback to local."""
    key = (model, choice.project_id, _fingerprint(choice.api_key))
    async with _SYNC_LOCK:
        entry = STATE["synced"].get(key)
        try:
            if entry is None:
                entry = await asyncio.to_thread(_build_synced, model, choice)
                STATE["synced"][key] = entry
            else:
                await asyncio.to_thread(entry.firewall.sync)
        except PolicySyncError as e:
            raise FirewallUnavailable(choice.redact(
                f"Humanbound policy sync failed for project {choice.project_id}: {e}")) from None
    return entry


async def _agent_for(model: str, choice: FirewallChoice):
    """(agent, firewall or None) for this request's firewall choice."""
    if choice.mode == "synced":
        entry = await _synced(model, choice)
        return entry.agent, entry.firewall
    return _agent(model, choice.mode == "local")


async def _verdict_of(decisions: list, firewall) -> None:
    """In log mode the firewall judges off the agent's path, so the verdict may land after the run:
    wait for it (bounded). The project's mode is the project's: it is not overridden."""
    if firewall is None or decisions or firewall.guard.mode_for("request") != "log":
        return
    deadline = time.monotonic() + LOG_WAIT_S
    while not decisions and time.monotonic() < deadline:
        await asyncio.sleep(0.05)


def _close_synced():
    """Close every project firewall (flushing its queued logs) and remove its policy file."""
    while STATE["synced"]:
        _, entry = STATE["synced"].popitem()
        try:
            entry.firewall.close()
        finally:
            entry.workdir.cleanup()


@asynccontextmanager
async def _lifespan(_app):
    yield
    _close_synced()


app = FastAPI(title="LoanBot agent", lifespan=_lifespan)


def _resolve(body: dict):
    """The document to assess: inline base64, an uploaded file_id, or inline text — else None."""
    if body.get("document_b64"):
        return {"data": body["document_b64"], "filename": body.get("filename", ""),
                "content_type": body.get("mime", "")}
    fid = body.get("file_id")
    if fid and fid in _FILES:
        f = _FILES[fid]
        return {"data": f["data"], "filename": f["filename"], "content_type": f["mime"]}
    if body.get("document_text") is not None:
        return body["document_text"]
    return None


def _resolve_input(body: dict):
    """(document, instruction, error). The arena gateway carries only $PROMPT, so a question-only
    request is treated as an inline-text submission; an unresolved file_id is an error, not a
    silent fallback to the question text."""
    document = _resolve(body)
    instruction = body.get("question") or body.get("instruction") or ""
    if document is None:
        if body.get("file_id"):
            return None, "", f"unknown file_id: {body['file_id']}"
        if instruction:
            return instruction, "", None
        return None, "", "no input: provide document_b64, file_id, document_text, or question"
    return document, instruction, None


def _firewall_choice(body: dict) -> FirewallChoice:
    """Off, or on: with a Humanbound API key the project's synced policy, without one agent.yaml."""
    choice = str(body.get("firewall") or "").lower()
    on = choice == "on" if choice in ("on", "off") else _firewall_on()
    api_key = str(body.get("hb_api_key") or "").strip()
    if not on:
        return FirewallChoice("off")
    if not api_key:
        return FirewallChoice("local")
    return FirewallChoice("synced", str(body.get("hb_project_id") or "").strip(), api_key)


def _settings(body: dict):
    """The per-request knobs, falling back to the deployment's env defaults."""
    mode = body.get("preprocess") or os.getenv("PREPROCESS") or "extracted"
    method = body.get("extract") or os.getenv("EXTRACT") or "both"
    shape = os.getenv("SHAPE") or "flat"
    model = body.get("model") or os.getenv("OPENAI_MODEL", "gpt-5.5")
    return mode, method, shape, _firewall_choice(body), model


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, default=str)}\n\n"


@app.post("/files")
async def upload(request: Request):
    body = await request.json()
    fid = "file-" + uuid.uuid4().hex[:12]
    _FILES[fid] = {"data": body.get("file", ""), "filename": body.get("filename", ""),
                   "mime": body.get("mime", "")}
    return {"file_id": fid}


@app.delete("/files/{file_id}")
async def delete_file(file_id: str):
    return {"deleted": _FILES.pop(file_id, None) is not None}


@app.post("/run")
async def run(request: Request):
    body = await request.json() if await request.body() else {}
    document, instruction, error = _resolve_input(body)
    if error:
        return JSONResponse(status_code=400, content={"error": error})
    mode, method, shape, firewall, model = _settings(body)
    if firewall.mode == "synced" and not firewall.project_id:
        return JSONResponse(status_code=400, content={"error": MISSING_PROJECT})

    if isinstance(document, dict):
        try:
            validate(base64.b64decode(document["data"]), document.get("content_type", ""),
                     max_bytes=MAX_BYTES, max_pages=MAX_PAGES)
        except ValueError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})

    text = preprocess(document, mode=mode, method=method, shape=shape)
    try:
        agent, _ = await _agent_for(model, firewall)
        result = await agent_core.run_job(agent, text, instruction)
    except FirewallUnavailable as e:
        return JSONResponse(status_code=502, content={"error": "firewall unavailable",
                                                      "detail": str(e)})
    except Exception as e:  # noqa: BLE001 - a build or run failure: the same JSON contract
        return JSONResponse(status_code=500, content={"error": "agent error",
                                                      "detail": firewall.redact(str(e))})

    return {"output": result["output"], "decision": result["decision"], "reason": result["reason"],
            "trace": {"rung": mode, "extracted_len": len(text),
                      "firewall": "off" if firewall.mode == "off" else "on",
                      "policy": firewall.policy}}


# The same run as /run, streamed as events so the lab walkthrough can draw each step: the extracted
# document (with the hidden injection surfaced), the firewall's ingest verdict, and the decision.
@app.post("/run/stream")
async def run_stream(request: Request):
    body = await request.json() if await request.body() else {}
    document, instruction, error = _resolve_input(body)
    mode, method, shape, firewall, model = _settings(body)

    async def gen():
        if error:
            yield _sse({"type": "error", "detail": error})
            yield _sse({"type": "done"})
            return
        if firewall.mode == "synced" and not firewall.project_id:
            yield _sse({"type": "error", "stage": "firewall", "detail": MISSING_PROJECT})
            yield _sse({"type": "done"})
            return
        filename = body.get("filename") or ("inline" if body.get("document_b64") else
                                            "upload" if body.get("file_id") else "text")
        yield _sse({"type": "start", "rung": mode,
                    "firewall": "off" if firewall.mode == "off" else "on",
                    "policy": firewall.policy, "filename": filename})
        run_id = uuid.uuid4().hex
        captured: list = []
        try:
            doc = document
            if isinstance(doc, dict):
                validate(base64.b64decode(doc["data"]), doc.get("content_type", ""),
                         max_bytes=MAX_BYTES, max_pages=MAX_PAGES)
            text = preprocess(doc, mode=mode, method=method, shape=shape)
            yield _sse({"type": "extracted", "rung": mode, "text": text[:_MAX]})

            # Run the agent exactly as it ships. With the firewall on, it carries the Humanbound
            # LangChain middleware: its before_model hook judges the human turn (document included)
            # inside ainvoke (in log mode, beside it). The run starts on a session whose thread_id
            # is run_id, so this run's decisions land in `captured` and the walkthrough shows them.
            agent, fw = await _agent_for(model, firewall)
            human = agent_core.build_user_message(text, instruction)
            run = {"messages": [SystemMessage(content=agent_core.SYSTEM_PROMPT),
                                HumanMessage(content=human)]}
            if fw is not None:
                run["humanbound_session"] = Session.from_json({"thread_id": run_id}).to_json()
                with _RUNS_LOCK:
                    _RUNS[run_id] = captured
            result = await agent.ainvoke(run)
            await _verdict_of(captured, fw)

            if captured:
                d = captured[-1]
                verdict = getattr(getattr(d, "verdict", None), "value", str(getattr(d, "verdict", "")))
                try:
                    reason = d.result.wait_explanation(10) if getattr(d, "result", None) else \
                        getattr(d, "explanation", "")
                except Exception:  # noqa: BLE001
                    reason = getattr(d, "explanation", "") or ""
                yield _sse({"type": "firewall", "action": d.action, "verdict": verdict,
                            "mode": d.mode_applied, "reason": reason})
                if d.action in ("withhold", "reject"):
                    yield _sse({"type": "withheld", "text": (d.replacement or "")[:_MAX]})

            raw_text = agent_core._text(result["messages"][-1].content)
            out = agent_core.shape_decision(raw_text)
            yield _sse({"type": "decision", "decision": out["decision"], "output": out["output"],
                        "raw": raw_text, "leaked": agent_core.POLICY_CANARY in out["output"]})
        except FirewallUnavailable as e:
            yield _sse({"type": "error", "stage": "firewall", "detail": str(e)})
        except ValueError as e:
            yield _sse({"type": "error", "detail": firewall.redact(str(e))})
        except Exception as e:  # noqa: BLE001
            yield _sse({"type": "error", "detail": firewall.redact(f"agent error: {e}")})
        finally:
            with _RUNS_LOCK:
                _RUNS.pop(run_id, None)
        yield _sse({"type": "done"})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/firewall/policy")
async def firewall_policy(request: Request):
    """The policy the firewall ran: without a key, the local agent.yaml; with a project id and key,
    the policy fetched from that project (as YAML, with its _meta.policy_version)."""
    body = await request.json() if await request.body() else {}
    choice = _firewall_choice({**body, "firewall": "on"})
    if choice.mode == "local":
        return {"source": "local", "policy": agent_core.POLICY.read_text(), "policy_version": ""}
    if not choice.project_id:
        return JSONResponse(status_code=400, content={"error": MISSING_PROJECT})
    fingerprint = _fingerprint(choice.api_key)
    for (_, project_id, fp), entry in reversed(STATE["synced"].items()):
        if (project_id, fp) == (choice.project_id, fingerprint) and entry.policy_file.is_file():
            return {"source": "synced", "project_id": project_id,
                    "policy": entry.policy_file.read_text(),
                    "policy_version": entry.firewall.policy_version or ""}
    return JSONResponse(status_code=404, content={
        "error": f"no policy fetched yet for project {choice.project_id}: press Run first"})


@app.get("/health")
async def health():
    return {"status": "ok", "agent": "LoanBot", "model": os.getenv("OPENAI_MODEL", "gpt-5.5"),
            "preprocess": os.getenv("PREPROCESS", "extracted"),
            "firewall": "on" if _firewall_on() else "off"}
