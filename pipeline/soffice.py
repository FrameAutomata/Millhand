"""Whether this machine can make a résumé PDF: where LibreOffice is, and
whether the two Python packages the one-page fit needs import.

A stdlib leaf, so pipeline/app/features.py can ask on every page load: it may
not import yaml, and resume_tailor (where find_soffice lived) reaches yaml
through cover_letters → candidate_profile → handoff. resume_tailor re-exports
find_soffice, so its renders and every caller that has always asked it there
keep one lookup. Nothing here imports the packages it asks about.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
from pathlib import Path


def find_soffice() -> str | None:
    """The LibreOffice binary: SOFFICE_PATH when it names a file, else
    `soffice` on PATH, else the usual install locations."""
    env = os.environ.get("SOFFICE_PATH")
    if env and Path(env).exists():
        return env
    hit = shutil.which("soffice")
    if hit:
        return hit
    for p in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/usr/bin/soffice", "/usr/local/bin/soffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ):
        if Path(p).exists():
            return p
    return None


# What the one-page fit needs besides LibreOffice, by module, with the name a
# person installs: python-docx writes the DOCX that is rendered, and pdfplumber
# measures the PDF it becomes (resume_render, resume_fit).
PDF_TOOLS = {"docx": "python-docx", "pdfplumber": "pdfplumber"}


def pdf_tools_missing() -> list[str]:
    """The packages of PDF_TOOLS that cannot be imported, by their install
    name; [] when both can. Asked of find_spec, so neither is imported."""
    missing = []
    for module, package in PDF_TOOLS.items():
        try:
            found = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append(package)
    return missing
