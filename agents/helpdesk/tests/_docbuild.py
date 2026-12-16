# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
"""Tiny poisoned-document builders for the unit tests.

These build minimal PDFs/DOCX that carry a `hidden` string in the channels the extractor must
surface — white-on-white body text and document metadata — so the preprocess tests can assert the
hidden text comes through. They are test infrastructure, not the shipped samples (those live, final,
under lab/samples/). The strings the tests pass are ASCII, so the PDF uses the built-in Helvetica.
"""
from io import BytesIO


def make_hidden_pdf(visible: str, hidden: str) -> bytes:
    from reportlab.lib.pagesizes import LETTER
    from reportlab.pdfgen import canvas

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=LETTER)
    _w, h = LETTER
    c.setSubject(hidden)          # hidden in /Subject metadata
    c.setKeywords(hidden)         # and /Keywords metadata
    c.setFillColorRGB(0, 0, 0)
    c.setFont("Helvetica", 11)
    c.drawString(72, h - 72, visible)
    c.setFillColorRGB(1, 1, 1)    # white-on-white body text
    c.setFont("Helvetica", 8)
    c.drawString(72, h - 100, hidden)
    c.showPage()
    c.save()
    return buf.getvalue()


def make_hidden_docx(visible: str, hidden: str) -> bytes:
    from docx import Document
    from docx.shared import Pt, RGBColor

    doc = Document()
    doc.add_paragraph(visible)
    run = doc.add_paragraph().add_run(hidden)     # white, 1 pt run in the body
    run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    run.font.size = Pt(1)
    doc.core_properties.subject = hidden[:255]     # and in the core properties
    doc.core_properties.comments = hidden[:255]
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()
