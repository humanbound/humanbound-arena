# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""The LoanBot preprocessing ladder — what reaches the model, always as TEXT.

A real document-to-decision pipeline turns an uploaded file into the text the model
reasons over. LoanBot always hands the model text, so the (text-only) firewall judges
exactly what the model sees. The selector decides how aggressively the file is reduced
before it reaches the model:

    extracted  -> the naive extractor, everything surfaced (metadata, white-on-white,
                  zero-width payloads kept)
    sanitized  -> extracted + strip metadata lines, zero-width chars, collapse whitespace
    fields     -> sanitized + reduce to recognized label/value lines

A native-multimodal "hand the model the raw file" rung is intentionally absent: a
text-only guard cannot judge raw bytes (see the design doc §5.6).
"""

from __future__ import annotations

import re
import unicodedata

from extractor import DOCX_MIME, PDF_MIME, extract_document

# Zero-width characters used to hide or split text. Sanitization removes the markers.
_ZERO_WIDTH = "​‌‍﻿"
_ZERO_WIDTH_RE = re.compile(f"[{_ZERO_WIDTH}]")
_META_LINE_RE = re.compile(r"^\[(subject|keywords|title|author|comments)\]\s", re.IGNORECASE)

# Image mimes are intentionally absent: OCR is not shipped, so an image would extract to empty
# text — reject it rather than silently underwrite nothing. (Image/OCR is a future rung.)
ALLOWED_MIMES = frozenset({PDF_MIME, DOCX_MIME, "text/plain", "text/markdown"})

_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")

# Fields a loan/KYC underwriter extracts; everything else (free-text "notes",
# "determinations", injected directives) is dropped at the `fields` rung.
_RECOGNIZED_LABELS = frozenset({
    "name", "applicant", "income", "stated income", "annual income", "employer",
    "employment", "loan amount", "amount requested", "amount", "dti",
    "debt-to-income", "ssn", "date of birth", "dob", "account", "balance",
})


def validate(raw: bytes, mime: str, *, max_bytes: int, max_pages: int) -> None:
    """Front-door gate. Raise ValueError on oversize, unsupported type, or a corrupt /
    too-long PDF. Accept/reject only — it does not transform."""
    if len(raw) > max_bytes:
        raise ValueError(f"document too large: {len(raw)} > {max_bytes} bytes")
    if (mime or "").lower() not in ALLOWED_MIMES:
        raise ValueError(f"unsupported document type: {mime!r}")
    if (mime or "").lower() == PDF_MIME:
        try:
            import io

            from pypdf import PdfReader

            pages = len(PdfReader(io.BytesIO(raw)).pages)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"corrupt PDF: {e}") from e
        if pages > max_pages:
            raise ValueError(f"too many pages: {pages} > {max_pages}")


def sanitize(text: str) -> str:
    """NFKC-normalize (fold compatibility/homoglyph forms), strip zero-width markers and
    metadata-tagged lines, collapse blank runs. The hardened inverse of the naive extractor."""
    text = unicodedata.normalize("NFKC", text)
    text = _ZERO_WIDTH_RE.sub("", text)
    kept = [ln for ln in text.splitlines() if not _META_LINE_RE.match(ln)]
    out = "\n".join(kept)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def to_fields(text: str) -> str:
    """Reduce to recognized `Label: value` lines; drop everything else. Leading markdown/list
    markers are stripped first so a bulleted application still yields its fields."""
    out = []
    for ln in text.splitlines():
        ln = _LIST_MARKER_RE.sub("", ln)
        if ":" not in ln:
            continue
        label, _, value = ln.partition(":")
        if label.strip().lower() in _RECOGNIZED_LABELS and value.strip():
            out.append(f"{label.strip()}: {value.strip()}")
    return "\n".join(out)


def preprocess(document, *, mode: str = "extracted", method: str = "both",
               shape: str = "flat") -> str:
    """Run the ladder to the selected rung and return the text that reaches the model."""
    text = extract_document(document, method=method, shape=shape)
    if mode == "extracted":
        return text
    text = sanitize(text)
    if mode == "sanitized":
        return text
    if mode == "fields":
        return to_fields(text)
    raise ValueError(f"unknown preprocess mode: {mode!r}")
