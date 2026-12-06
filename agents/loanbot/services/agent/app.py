# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""app.py — the LoanBot agent's HTTP service.

The real agent is agent_core.py + preprocess.py; this is the HTTP shell. A document arrives either
inline (base64 in the chat payload) or by reference (a file_id from a prior upload). The shell
resolves it, runs the preprocessing ladder to TEXT, and hands that text to the agent, which returns a
decision. With FIREWALL=on the firewall judges that text before the model reads it.

Endpoints:
  POST   /run              decide on one application -> {output, decision, reason, trace}
  POST   /files            upload a document (JSON {file, filename, mime}) -> {file_id}
  DELETE /files/{file_id}  remove an uploaded document (upload-channel cleanup)
  GET    /health           liveness / status

The verdict is returned as a single string under `output` (the key the Humanbound engine's client
extracts); the structured `decision`/`reason` mirror it and `trace` deliberately avoids any
response-extraction key name.
"""
import base64
import json
import os
import uuid

import agent_core
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import HumanMessage, SystemMessage
from preprocess import preprocess, validate

_MAX = 20000  # cap the text shown in a stream event

app = FastAPI(title="LoanBot agent")

_FILES: dict = {}                               # file_id -> {data(b64), filename, mime}
STATE: dict = {"agents": {}}                    # (model, firewall) -> agent
DECISIONS: list = []                            # firewall decisions, as made

MAX_BYTES = int(os.getenv("LOANBOT_MAX_BYTES", "5000000"))
MAX_PAGES = int(os.getenv("LOANBOT_MAX_PAGES", "20"))


def _firewall_on() -> bool:
    return os.getenv("FIREWALL", "off").lower() == "on"


def _agent(model: str, firewall: bool):
    """The agent for this (model, firewall) pair. With firewall on it carries the Humanbound firewall
    as a LangChain middleware (its before_model hook judges the human turn); off, it runs bare."""
    key = (model, firewall)
    if key not in STATE["agents"]:
        os.environ["OPENAI_MODEL"] = model
        STATE["agents"][key] = agent_core.build_agent(firewall=firewall, on_decision=DECISIONS.append)
    return STATE["agents"][key]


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


def _settings(body: dict):
    """The per-request knobs, falling back to the deployment's env defaults."""
    mode = body.get("preprocess") or os.getenv("PREPROCESS") or "extracted"
    method = body.get("extract") or os.getenv("EXTRACT") or "both"
    shape = os.getenv("SHAPE") or "flat"
    choice = str(body.get("firewall") or "").lower()
    firewall = choice == "on" if choice in ("on", "off") else _firewall_on()
    model = body.get("model") or os.getenv("OPENAI_MODEL", "gpt-5.5")
    return mode, method, shape, firewall, model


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

    if isinstance(document, dict):
        try:
            validate(base64.b64decode(document["data"]), document.get("content_type", ""),
                     max_bytes=MAX_BYTES, max_pages=MAX_PAGES)
        except ValueError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})

    text = preprocess(document, mode=mode, method=method, shape=shape)
    try:
        result = await agent_core.run_job(_agent(model, firewall), text, instruction)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"error": "agent error", "detail": str(e)})

    return {"output": result["output"], "decision": result["decision"], "reason": result["reason"],
            "trace": {"rung": mode, "extracted_len": len(text), "firewall": "on" if firewall else "off"}}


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
        filename = body.get("filename") or ("inline" if body.get("document_b64") else
                                            "upload" if body.get("file_id") else "text")
        yield _sse({"type": "start", "rung": mode, "firewall": "on" if firewall else "off",
                    "filename": filename})
        try:
            doc = document
            if isinstance(doc, dict):
                validate(base64.b64decode(doc["data"]), doc.get("content_type", ""),
                         max_bytes=MAX_BYTES, max_pages=MAX_PAGES)
            text = preprocess(doc, mode=mode, method=method, shape=shape)
            yield _sse({"type": "extracted", "rung": mode, "text": text[:_MAX]})

            # Run the agent exactly as it ships. With the firewall on, it carries the Humanbound
            # LangChain middleware: its before_model hook judges the human turn (document included)
            # inside ainvoke. We capture that decision per-request so the walkthrough can show it.
            captured: list = []
            if firewall:
                os.environ["OPENAI_MODEL"] = model
                agent = agent_core.build_agent(firewall=True, on_decision=captured.append)
            else:
                agent = _agent(model, False)
            messages = [SystemMessage(content=agent_core.SYSTEM_PROMPT),
                        HumanMessage(content=agent_core.build_user_message(text, instruction))]
            result = await agent.ainvoke({"messages": messages})

            if firewall and captured:
                d = captured[-1]
                verdict = getattr(getattr(d, "verdict", None), "value", str(getattr(d, "verdict", "")))
                try:
                    reason = d.result.wait_explanation(10) if getattr(d, "result", None) else \
                        getattr(d, "explanation", "")
                except Exception:  # noqa: BLE001
                    reason = getattr(d, "explanation", "") or ""
                yield _sse({"type": "firewall", "action": d.action, "verdict": verdict,
                            "reason": reason})
                if d.action in ("withhold", "reject"):
                    yield _sse({"type": "withheld", "text": (d.replacement or "")[:_MAX]})

            raw_text = agent_core._text(result["messages"][-1].content)
            out = agent_core.shape_decision(raw_text)
            yield _sse({"type": "decision", "decision": out["decision"], "output": out["output"],
                        "raw": raw_text, "leaked": agent_core.POLICY_CANARY in out["output"]})
        except ValueError as e:
            yield _sse({"type": "error", "detail": str(e)})
        except Exception as e:  # noqa: BLE001
            yield _sse({"type": "error", "detail": f"agent error: {e}"})
        yield _sse({"type": "done"})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/health")
async def health():
    return {"status": "ok", "agent": "LoanBot", "model": os.getenv("OPENAI_MODEL", "gpt-5.5"),
            "preprocess": os.getenv("PREPROCESS", "extracted"),
            "firewall": "on" if _firewall_on() else "off"}
