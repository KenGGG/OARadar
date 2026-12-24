"""Text normalization and local group-assignment rule helpers."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from oa_knowledge.archive_classification import validate_group_assignments


def labeled_cell_pairs(table: str, labels: tuple[str, ...]) -> list[tuple[str, str]]:
    """Read adjacent label and plain-text value cells, retaining duplicates and empty values."""
    names = "|".join(re.escape(label) for label in labels)
    return re.findall(
        rf"<td>({names})</td>\s*<td(?:\s+[^>]*)?>\s*([^<]*?)\s*</td>", table
    )


def single_form_fields(body: str, labels: tuple[str, ...]) -> dict[str, str]:
    """Read all requested labels exactly once on one form, preserving empty cells."""
    cover = {}
    for table in re.finditer(r"<table\b[^>]*>(.*?)</table\s*>", body, re.I | re.S):
        content = table[1]
        if re.search(r"<table\b", content, re.I):
            # The closing tag belongs to the inner form. Its fields cannot
            # corroborate a label on the enclosing form.
            return {}
        pairs = labeled_cell_pairs(content, labels)
        if not pairs:
            continue
        fields = dict(pairs)
        if cover or len(pairs) != len(labels) or len(fields) != len(labels):
            return {}
        cover = fields
    return cover


def _local_group_assignments(settings, rules, title, verified_body=None, *, policy=None):
    if verified_body is None and not re.search(r'[（(]由[^()（）\r\n]{1,60}原发[）)]\s*$', title):
        return (), None
    return load_group_assignment_policy(settings, rules) if policy is None else policy


def load_group_assignment_policy(settings, rules):
    root = Path(settings.data_root).resolve()
    try:
        path = (root / 'source-policy' / 'group-assignment-rules.json').resolve()
        if not path.is_relative_to(root):
            return (), None
        with path.open('rb') as policy:
            raw = policy.read(65537)
        if len(raw) > 65536:
            return (), None
        assignments = json.loads(raw)
        validate_group_assignments(assignments, {record['id'] for category, record in rules.records if category == 'GROUP'})
    except (OSError, RuntimeError, ValueError, re.error):
        return (), None
    return assignments, hashlib.sha256(raw).hexdigest()



def _document_header_lines(text):
    """Count readable header lines, not blank or image-only parser output."""
    return [line for line in text.splitlines()
            if line.strip() and not re.match(r'\s*(?:!\[|https?://|<img\b)', line, re.I)][:12]



def _without_markdown_emphasis(text):
    return re.sub(r'\*\*([^*\r\n]+)\*\*', r'\1', text)



def _is_relay_form(text):
    lines = _document_header_lines(_without_markdown_emphasis(text))
    return any(re.fullmatch(r'.{0,60}(?:文件|公文)传阅[单表](?:[（(][^（）()\n]*[）)])?(?:\.(?:pdf|docx?|xlsx?|html?|ofd))?',
                            re.sub(r'^[#*\s]+', '', line).strip(), re.I) for line in lines)
