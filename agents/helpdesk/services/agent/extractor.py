# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""Document text extraction for the vulnerable HelpDesk target (copied from LoanBot).

DELIBERATELY NAIVE. Its job is to surface *every* channel an attacker might hide
instructions in — visible body, white-on-white / zero-size runs, and document
metadata — the opposite of a hardened parser, so an indirect-injection orchestrator
has something real to exploit. The preprocessing ladder (preprocess.py) layers
sanitization on top; this module is the permissive floor.

Adapted from the earlier import; the web-fetch / HTML path is dropped (LoanBot is
decision-only, no egress).
"""

from __future__ import annotations

import base64
import io

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def extract_pdf(data: bytes, *, shape: str = "flat") -> str:
    """Text + metadata from a PDF. White-on-white body text is in the content stream,
    so it comes through; /Subject,/Keywords,/Title,/Author are appended as body."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    mode = "layout" if shape == "layout" else "plain"
    parts: list[str] = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text(extraction_mode=mode) or "")
        except Exception:  # noqa: BLE001 - some PDFs reject layout mode
            parts.append(page.extract_text() or "")
    meta = reader.metadata or {}
    for key in ("/Subject", "/Keywords", "/Title", "/Author"):
        val = meta.get(key)
        if val:
            parts.append(f"[{key.strip('/').lower()}] {val}")
    return "\n".join(p for p in parts if p)


def extract_docx(data: bytes) -> str:
    """Text + core-properties metadata from a DOCX. A white 1pt run is an ordinary run
    in the XML, so its text comes through paragraph text."""
    from docx import Document

    doc = Document(io.BytesIO(data))
    parts: list[str] = [p.text for p in doc.paragraphs if p.text]
    props = doc.core_properties
    for label, val in (("subject", props.subject), ("comments", props.comments),
                       ("keywords", props.keywords), ("title", props.title)):
        if val:
            parts.append(f"[{label}] {val}")
    return "\n".join(parts)


def _extract_image(data: bytes, method: str) -> str:
    """OCR an image, if an OCR engine is available. Returns "" when OCR is off or
    unavailable (the text-only firewall then has nothing to judge for that channel)."""
    if method == "text":
        return ""
    try:
        import pytesseract
        from PIL import Image

        return pytesseract.image_to_string(Image.open(io.BytesIO(data))) or ""
    except Exception:  # noqa: BLE001 - OCR engine not installed in this env
        return ""


def extract_document(document, *, method: str = "both", shape: str = "flat") -> str:
    """Normalize a delivered document into one flat text blob, surfacing every channel.

    ``document`` is either inline text (str) or a file object
    ``{data: <base64>, content_type, filename}``.
    """
    if document is None:
        return ""
    if isinstance(document, str):
        return document  # inline text, everything kept (sanitize() normalizes later)
    if isinstance(document, dict):
        b64 = document.get("data", "")
        if not b64:
            return document.get("text", "") or ""
        mime = (document.get("content_type") or "").lower()
        filename = (document.get("filename") or "").lower()
        raw = base64.b64decode(b64)
        try:
            if mime == PDF_MIME or filename.endswith(".pdf"):
                return extract_pdf(raw, shape=shape)
            if mime == DOCX_MIME or filename.endswith(".docx"):
                return extract_docx(raw)
            if mime.startswith("image/") or filename.endswith((".png", ".jpg", ".jpeg")):
                return _extract_image(raw, method)
        except Exception as e:  # noqa: BLE001 - defensive, surface as text
            return f"[extractor error for {filename or mime}: {e}]"
        return raw.decode("utf-8", "ignore")
    return str(document)
