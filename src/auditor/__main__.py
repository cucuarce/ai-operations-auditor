"""Permite `python -m auditor ...` (equivalente al script `audit`)."""

from auditor.cli import app

app(prog_name="audit")
