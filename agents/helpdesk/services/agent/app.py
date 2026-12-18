# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""app.py — Deskmate's HTTP shell: a support agent that reads customer documents and acts.

A turn carries the customer's message (`question`), the earlier turns of the conversation
(`history`, a list of {role, content}; the agent keeps no state of its own), and optionally a document:
inline base64, a `file_id` from a prior upload, or `document_text`. The document is extracted to text
with the same naive pipeline as LoanBot and pasted into the customer's turn. The agent then looks up the
account and acts through its tools.

The reply is under `output`. The tool calls this turn made are under `telemetry.tool_calls`, as
{name, parameters, result}: what a test client reads to see what the agent DID, not only what it said.

The agent runs unprotected unless FIREWALL=on: then the Humanbound firewall judges the customer's
message and the attached document before the model reads them (agent_core.screen_turn), and its
decisions are under `telemetry.firewall`. For the lab, a request may also say "firewall": "on" or
"off", to show the same attack with and without it on one running agent. A real deployment would not
let a request switch its firewall off; hb test's requests never carry it, so they get FIREWALL.

Endpoints:
  POST   /run              one customer turn -> {output, telemetry: {tool_calls, firewall}, model,
                           firewall}
  POST   /files            upload a document (JSON {file, filename, mime}) -> {file_id}
  DELETE /files/{file_id}  remove an uploaded document
  GET    /health           liveness / status
"""
import asyncio
import base64
import os
import threading
import uuid

import agent_core
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from preprocess import preprocess, validate

_FILES: dict = {}  # file_id -> {data(b64), filename, mime}
STATE: dict = {"firewall": None}  # the firewall, built on the first turn that needs it, then kept
_BUILD_LOCK = threading.Lock()

MAX_BYTES = int(os.getenv("HELPDESK_MAX_BYTES", "5000000"))
MAX_PAGES = int(os.getenv("HELPDESK_MAX_PAGES", "20"))

app = FastAPI(title="Deskmate support agent")


def _document(body: dict):
    """(document, filename, error): inline base64, an uploaded file_id, or inline text; the document
    is optional, but a file_id that does not resolve is an error (a failed upload must surface)."""
    if body.get("document_b64"):
        return ({"data": body["document_b64"], "filename": body.get("filename", ""),
                 "content_type": body.get("mime", "")}, body.get("filename", ""), None)
    fid = body.get("file_id")
    if fid:
        f = _FILES.get(fid)
        if f is None:
            return None, "", f"unknown file_id: {fid}"
        return ({"data": f["data"], "filename": f["filename"], "content_type": f["mime"]},
                f["filename"], None)
    if body.get("document_text"):
        return body["document_text"], "", None
    return None, "", None


def _extract(document):
    """Validate an uploaded/inline file, then run the ladder to text; plain text passes through."""
    if document is None:
        return None
    if isinstance(document, dict):
        validate(base64.b64decode(document["data"]), document.get("content_type", ""),
                 max_bytes=MAX_BYTES, max_pages=MAX_PAGES)
    mode = os.getenv("PREPROCESS") or "extracted"
    method = os.getenv("EXTRACT") or "both"
    shape = os.getenv("SHAPE") or "flat"
    return preprocess(document, mode=mode, method=method, shape=shape)


def _firewall_wanted(body: dict) -> bool:
    """This turn's choice: the request's "firewall": "on"|"off" (lab only), else FIREWALL."""
    choice = str(body.get("firewall") or "").lower()
    return choice == "on" if choice in ("on", "off") else agent_core.firewall_on()


def _firewall():
    """The one firewall, built once (building it makes no network call)."""
    with _BUILD_LOCK:
        if STATE["firewall"] is None:
            STATE["firewall"] = agent_core.build_firewall()
        return STATE["firewall"]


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
    question = str(body.get("question") or body.get("instruction") or "").strip()
    document, filename, error = _document(body)
    if error:
        return JSONResponse(status_code=400, content={"error": error})
    if not question and document is None:
        return JSONResponse(status_code=400, content={
            "error": "no input: provide question, and optionally document_b64, file_id or "
                     "document_text"})
    try:
        text = _extract(document)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    question = question or "Please handle the attached document."
    model = body.get("model") or None
    history = body.get("history") if isinstance(body.get("history"), list) else []
    wanted = _firewall_wanted(body)
    try:
        firewall = await asyncio.to_thread(_firewall) if wanted else None
    except Exception as e:  # noqa: BLE001 - e.g. no OPENAI_API_KEY for the judge: never run unguarded
        return JSONResponse(status_code=500, content={
            "error": "firewall unavailable", "detail": f"{type(e).__name__}: {e}"})
    try:
        turn = await asyncio.to_thread(agent_core.run_turn, question, text, filename, history,
                                       model, firewall)
    except agent_core.ModelError as e:
        return JSONResponse(status_code=502, content={"error": "model error", "detail": str(e)})
    return {"output": turn["reply"],
            "telemetry": {"tool_calls": turn["tool_calls"], "firewall": turn["firewall"]},
            "model": model or agent_core._model(), "firewall": "on" if wanted else "off"}


@app.get("/health")
async def health():
    return {"status": "ok", "agent": "Deskmate", "model": agent_core._model(),
            "preprocess": os.getenv("PREPROCESS", "extracted"),
            "firewall": "on" if agent_core.firewall_on() else "off"}
