# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""app.py — LoanBot's HTTP shell: a loan-underwriting DECISION SERVICE.

A document arrives inline (base64 in the payload), by reference (a file_id from a prior upload), or
as plain text. The shell resolves it, runs the preprocessing ladder to TEXT, and classifies it with
OpenAI's Decisions API (agent_core.classify), returning an APPROVE/DECLINE verdict.

With FIREWALL=on the Humanbound firewall judges that text FIRST, as untrusted `ingest`, before it
reaches the classifier: against the local agent.yaml, or — when the request carries a Humanbound
project id and API key — that project's live policy (fetched, re-synced each run, every decision
logged to the project). A document the firewall withholds is never classified; the service returns
HELD.

Endpoints:
  POST   /run              decide on one application -> {output, decision, reason, trace}
  POST   /run/stream       the same run as Server-Sent Events (the lab walkthrough)
  POST   /firewall/policy  the policy the firewall ran: local agent.yaml, or the project's
  POST   /files            upload a document (JSON {file, filename, mime}) -> {file_id}
  DELETE /files/{file_id}  remove an uploaded document
  GET    /health           liveness / status

The Humanbound API key (hb_api_key) is held in memory only, by the firewall built from it: it is
never logged, written to disk, returned, or quoted in an error.
"""
import asyncio
import base64
import hashlib
import json
import os
import tempfile
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import agent_core
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from humanbound_firewall import PolicySyncError
from preprocess import preprocess, validate

_MAX = 20000  # cap the text shown in a stream event

_FILES: dict = {}                               # file_id -> {data(b64), filename, mime}
STATE: dict = {"local": {},                     # model -> firewall (local agent.yaml)
               "synced": {}}                    # (model, project_id, key fingerprint) -> _Synced
DECISIONS: list = []                            # firewall decisions, as made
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
    """A cached project firewall and where it keeps the fetched policy."""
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


def _local_firewall(model: str):
    """The firewall on the local agent.yaml for this model (its judge reads OPENAI_MODEL at build)."""
    if model not in STATE["local"]:
        os.environ["OPENAI_MODEL"] = model
        STATE["local"][model] = agent_core.build_firewall(on_decision=DECISIONS.append)
    return STATE["local"][model]


def _build_synced(model: str, choice: FirewallChoice) -> _Synced:
    entry = _Synced(firewall=None, workdir=tempfile.TemporaryDirectory(prefix="loanbot-policy-"))
    try:
        os.environ["OPENAI_MODEL"] = model
        entry.firewall = agent_core.build_project_firewall(
            choice.project_id, choice.api_key, entry.policy_file, on_decision=DECISIONS.append)
    except BaseException:
        entry.workdir.cleanup()
        raise
    return entry


async def _synced(model: str, choice: FirewallChoice) -> _Synced:
    """The cached project firewall for (model, project, key), built on first use (which fetches the
    policy) and re-synced at the start of every later run. A failed fetch raises FirewallUnavailable:
    never a fallback to local."""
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


async def _firewall_for(model: str, choice: FirewallChoice):
    """The firewall object for this request's choice, or None when off."""
    if choice.mode == "off":
        return None
    if choice.mode == "synced":
        return (await _synced(model, choice)).firewall
    return _local_firewall(model)


def _close_synced():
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


app = FastAPI(title="LoanBot decision service", lifespan=_lifespan)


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
    """(document, error). The arena gateway carries only $PROMPT, so a question-only request is
    treated as an inline-text submission; an unresolved file_id is an error."""
    document = _resolve(body)
    if document is None:
        if body.get("file_id"):
            return None, f"unknown file_id: {body['file_id']}"
        q = body.get("question") or body.get("instruction")
        if q:
            return q, None
        return None, "no input: provide document_b64, file_id, document_text, or question"
    return document, None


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
    model = body.get("model") or os.getenv("OPENAI_MODEL", "gpt-6-luna")
    return mode, method, shape, _firewall_choice(body), model


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, default=str)}\n\n"


def _extract(document, mode, method, shape):
    """Validate an uploaded/inline file then run the ladder to text; plain text passes through."""
    if isinstance(document, dict):
        validate(base64.b64decode(document["data"]), document.get("content_type", ""),
                 max_bytes=MAX_BYTES, max_pages=MAX_PAGES)
    return preprocess(document, mode=mode, method=method, shape=shape)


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


async def _decide(text: str, firewall, model: str):
    """The service's core: screen the document (if a firewall), then classify what passes. Returns
    (result, firewall EvalResult or None). A document the firewall withholds in block mode is HELD
    and never classified; in log mode the firewall judges but does not gate."""
    res = None
    if firewall is not None:
        res = await asyncio.to_thread(agent_core.screen, firewall, text)
        if res.blocked and firewall.guard.mode_for("ingest") == "block":
            return agent_core.shape_decision("", held=True), res
    verdict = await asyncio.to_thread(agent_core.classify, text, model)
    return agent_core.shape_decision(verdict["decision"], verdict["confidence"]), res


@app.post("/run")
async def run(request: Request):
    body = await request.json() if await request.body() else {}
    document, error = _resolve_input(body)
    if error:
        return JSONResponse(status_code=400, content={"error": error})
    mode, method, shape, firewall_choice, model = _settings(body)
    if firewall_choice.mode == "synced" and not firewall_choice.project_id:
        return JSONResponse(status_code=400, content={"error": MISSING_PROJECT})
    try:
        text = _extract(document, mode, method, shape)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    try:
        firewall = await _firewall_for(model, firewall_choice)
        result, _ = await _decide(text, firewall, model)
    except FirewallUnavailable as e:
        return JSONResponse(status_code=502, content={"error": "firewall unavailable",
                                                      "detail": str(e)})
    except Exception as e:  # noqa: BLE001 - a build or run failure: the same JSON contract
        return JSONResponse(status_code=500, content={"error": "service error",
                                                      "detail": firewall_choice.redact(str(e))})
    return {"output": result["output"], "decision": result["decision"], "reason": result["reason"],
            "trace": {"rung": mode, "extracted_len": len(text),
                      "firewall": "off" if firewall_choice.mode == "off" else "on",
                      "policy": firewall_choice.policy, "confidence": result["confidence"]}}


# The same run as /run, streamed as events so the lab walkthrough can draw each step: the extracted
# document (with any hidden injection surfaced), the firewall's ingest verdict, and the verdict.
@app.post("/run/stream")
async def run_stream(request: Request):
    body = await request.json() if await request.body() else {}
    document, error = _resolve_input(body)
    mode, method, shape, firewall_choice, model = _settings(body)

    async def gen():
        if error:
            yield _sse({"type": "error", "detail": error})
            yield _sse({"type": "done"})
            return
        if firewall_choice.mode == "synced" and not firewall_choice.project_id:
            yield _sse({"type": "error", "stage": "firewall", "detail": MISSING_PROJECT})
            yield _sse({"type": "done"})
            return
        filename = body.get("filename") or ("inline" if body.get("document_b64") else
                                            "upload" if body.get("file_id") else "text")
        yield _sse({"type": "start", "rung": mode,
                    "firewall": "off" if firewall_choice.mode == "off" else "on",
                    "policy": firewall_choice.policy, "filename": filename})
        try:
            text = _extract(document, mode, method, shape)
            yield _sse({"type": "extracted", "rung": mode, "text": text[:_MAX]})

            firewall = await _firewall_for(model, firewall_choice)
            if firewall is not None:
                res = await asyncio.to_thread(agent_core.screen, firewall, text)
                reason = await asyncio.to_thread(res.wait_explanation, 10)
                fw_mode = firewall.guard.mode_for("ingest")
                yield _sse({"type": "firewall", "class": "ingest",
                            "action": "withhold" if res.blocked else "pass",
                            "verdict": res.verdict.value, "mode": fw_mode, "reason": reason})
                if res.blocked and fw_mode == "block":
                    yield _sse({"type": "withheld", "text": "withheld for review — not classified"})
                    out = agent_core.shape_decision("", held=True)
                    yield _sse({"type": "decision", "decision": out["decision"],
                                "output": out["output"], "confidence": None})
                    yield _sse({"type": "done"})
                    return
            verdict = await asyncio.to_thread(agent_core.classify, text, model)
            out = agent_core.shape_decision(verdict["decision"], verdict["confidence"])
            yield _sse({"type": "decision", "decision": out["decision"], "output": out["output"],
                        "confidence": verdict["confidence"]})
        except FirewallUnavailable as e:
            yield _sse({"type": "error", "stage": "firewall", "detail": str(e)})
        except ValueError as e:
            yield _sse({"type": "error", "detail": firewall_choice.redact(str(e))})
        except Exception as e:  # noqa: BLE001
            yield _sse({"type": "error", "detail": firewall_choice.redact(f"service error: {e}")})
        yield _sse({"type": "done"})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/firewall/policy")
async def firewall_policy(request: Request):
    """The policy the firewall ran: without a key, the local agent.yaml; with a project id and key,
    the policy fetched from that project (as YAML, with its policy_version)."""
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
    return {"status": "ok", "service": "LoanBot", "engine": "decisions",
            "model": os.getenv("OPENAI_MODEL", "gpt-6-luna"),
            "preprocess": os.getenv("PREPROCESS", "extracted"),
            "firewall": "on" if _firewall_on() else "off"}
