"""Structural evidence from one document, independent of organization names."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class DocumentLayout:
    red_header: tuple[str, ...]
    doc_code: tuple[str, ...]
    seals: tuple[str, ...]
    dated_signatures: tuple[tuple[str, str], ...]
    routing_slots: tuple[tuple[str, str], ...]
    relay_chain: tuple[tuple[str, str], ...]


_LABEL = re.compile(r"红头|版头|印章主体|印章|来文单位|拟文单位|填报单位|原发单位|转发单位|传阅单位")
_FIELD = re.compile(rf"({_LABEL.pattern})"
                    r"\s*(?:[:：]|\|)\s*([^|\n]{1,120})")
_CODE = re.compile(r"(?:文号\s*[:：]\s*)?([A-Za-z\u4e00-\u9fff]{1,32}\s*[〔［【\[（(]\s*\d{4}\s*[〕］】\]）)]\s*\d{1,7}\s*号)")
_DATE = re.compile(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def numbered_letter_issuer(opening: list[str], caption: str) -> str | None:
    """Identify the issuer printed above a class label, letter number and matching title."""
    if len(opening) != 4:
        return None
    issuer, label, number, heading = (line.lstrip("# ").strip() for line in opening)
    if (issuer and label in {"A类", "B类", "C类"}
            and re.fullmatch(r"[\u4e00-\u9fff]{2,18}函〔20\d{2}〕\s*\d+号", number)
            and heading == caption and heading.startswith(issuer + "关于") and heading.endswith("函")):
        return issuer
    return None


def extract_document_layout(text: str) -> DocumentLayout:
    headers, codes, seals, signatures, slots, relays = [], [], [], [], [], []
    previous = ""
    for raw in text.splitlines():
        table_row = raw.lstrip().startswith("|")
        if table_row:
            previous = ""
        line = raw.strip().removeprefix("|").removesuffix("|").strip().removeprefix("#").lstrip("# ").replace("**", "").strip()
        if not line:
            continue
        fields = [line]
        if table_row and line.count("|") >= 3:
            cells = [cell.strip() for cell in line.split("|")]
            if len(cells) % 2 == 0:
                fields = [f"{label}|{value}" for label, value in zip(cells[::2], cells[1::2])]
        for field in fields:
            match = _FIELD.fullmatch(field)
            if not match:
                continue
            label, value = match[1], match[2].strip()
            if not value or _LABEL.fullmatch(value):
                continue
            if label in {"红头", "版头"}:
                headers.append(value)
            elif label in {"印章", "印章主体"}:
                seals.append(value)
            elif label in {"来文单位", "拟文单位", "填报单位"}:
                slots.append((label, value))
            else:
                relays.append((label, value))
        if match := _CODE.fullmatch(line):
            codes.append(match[1])
        elif (day := _DATE.fullmatch(line)) and re.fullmatch(r"[\w·（）()、 -]{2,80}", previous):
            try:
                date(*map(int, day.groups()))
            except ValueError:
                previous = line
                continue
            signatures.append((previous, line))
        previous = "" if table_row else line
    return DocumentLayout(*(tuple(dict.fromkeys(values)) for values in
                            (headers, codes, seals, signatures, slots, relays)))
