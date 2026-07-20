"""Presentation helpers for compact report viewers."""

from __future__ import annotations

from typing import Tuple

from aw_coach.reports.markdown import AUDIT_HEADING


def split_report_audit(markdown: str) -> Tuple[str, str]:
    """Split generated Markdown without interpreting user-authored HTML."""
    marker = "\n" + AUDIT_HEADING
    index = markdown.find(marker)
    if index < 0:
        return markdown.rstrip(), ""
    main = markdown[:index].rstrip()
    audit = markdown[index + len(marker) :].lstrip("\n").rstrip()
    return main, audit


__all__ = ["split_report_audit"]
