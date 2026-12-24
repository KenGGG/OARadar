"""Local jurisdiction vocabulary and issuer routing for the archive classifier."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Region:
    name: str
    markers: tuple[str, ...]
    prefixes: tuple[str, ...]


def _names(values) -> tuple[str, ...]:
    if not isinstance(values, list):
        return ()
    return tuple(value.strip() for value in values if isinstance(value, str) and value.strip())


@dataclass(frozen=True)
class RegionalTerms:
    city: str
    province: str
    district: str
    cooperation: str
    group_brand: str
    investment_brand: str
    broker: str
    messenger: str
    finance_code: str
    school_code: str


@dataclass(frozen=True)
class SignedNotice:
    issuer: str
    title: str
    heading: str
    addressee: str
    request: str

    def matches(self, title: str, lines: list[str]) -> bool:
        pattern = re.escape(self.title).replace(re.escape("{year}"), r"(20\d{2})")
        match = re.fullmatch(pattern, title)
        if match is None:
            return False
        year = match[1] if match.lastindex else ""
        heading = re.sub(r"\s+", "", self.heading.replace("{year}", year))
        addressee = self.addressee.replace("：", ":")
        request = self.request.replace("{year}", year)
        for index, line in enumerate(lines[1:3], start=1):
            if line.replace("：", ":") != addressee or re.sub(r"\s+", "", "".join(lines[:index])) != heading:
                continue
            for signature in range(max(index + 2, len(lines) - 8), len(lines)):
                if lines[signature] == self.issuer and any(request in part for part in lines[index + 1:signature]):
                    return True
        return False


@dataclass(frozen=True)
class RegionalProfile:
    terms: RegionalTerms | None
    issuers: tuple[str, ...]
    aliases: dict[str, str]
    regions: tuple[Region, ...]
    signed_notices: tuple[SignedNotice, ...]

    corporate_emails: tuple[str, ...] = ()
    corporate_websites: tuple[str, ...] = ()
    meeting_code_prefixes: tuple[str, ...] = ()
    training_recipient_departments: tuple[str, ...] = ()
    handoff_recipients: tuple[tuple[str, str], ...] = ()
    department_code_suffixes: tuple[str, ...] = ()
    internal_departments: tuple[str, ...] = ()
    finance_departments: tuple[str, ...] = ()
    feedback_signers: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_mapping(cls, data):
        def department_pairs(field):
            mapping = data.get(field, {})
            if not isinstance(mapping, dict) or not all(
                isinstance(name, str) and name.strip() == name and name
                for pair in mapping.items() for name in pair
            ):
                raise ValueError(f"{field} must map nonempty literal names to department names")
            return tuple(mapping.items())
        def literal_names(field):
            values = data.get(field, [])
            if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
                raise ValueError(f"{field} requires a list of nonempty names")
            return tuple(v.strip() for v in values)
        raw = data.get("terms")
        terms = None
        if raw:
            if not isinstance(raw, dict) or set(raw) != {field.name for field in fields(RegionalTerms)} or not all(
                isinstance(value, str) and re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9]{1,40}", value)
                for value in raw.values()
            ):
                raise ValueError("Regional terms require a complete set of literal names")
            terms = RegionalTerms(**raw)
        regions = []
        rows = data.get("regions", [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Regional routing requires a list of records")
        for row in rows:
            markers = _names(row.get("markers"))
            if markers and isinstance(row.get("name"), str) and row["name"].strip():
                regions.append(Region(row["name"].strip(), markers, _names(row.get("prefixes"))))
        aliases = dict(data.get("aliases", {}))
        if not all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in aliases.items()):
            raise ValueError("Regional issuer aliases must map names to names")
        names = set(_names(data.get("issuers"))) | aliases.keys() | set(aliases.values())
        notices = []
        for entry in data.get("signed_notices", []):
            if not isinstance(entry, dict) or set(entry) != {field.name for field in fields(SignedNotice)}:
                raise ValueError("Invalid signed notice fields")
            if not all(isinstance(v, str) and v.strip() for v in entry.values()):
                raise ValueError("Signed notices require nonempty literal fields")
            years = entry["title"].count("{year}")
            if years > 1 or (years == 0 and any("{year}" in value for value in entry.values())):
                raise ValueError("A signed notice year must be captured once in the title")
            notices.append(SignedNotice(**entry))
        return cls(terms, tuple(sorted(names)), aliases, tuple(regions), tuple(notices),
                   _names(data.get('corporate_emails')), _names(data.get('corporate_websites')),
                   _names(data.get('meeting_code_prefixes')),
                   literal_names("training_recipient_departments"), department_pairs("handoff_recipients"),
                   literal_names("department_code_suffixes"), literal_names("internal_departments"),
                   literal_names("finance_departments"), department_pairs("feedback_signers"))


def private_routing_config(settings) -> dict:
    root = Path(settings.classification_private_dir or settings.data_root / "classification").resolve()
    profile = {}
    issuers: set[str] = set()
    for filename in ("regional_issuers.json", "external_issuers.json", "external_issuers.yaml", "external_issuers.yml"):
        path = (root / filename).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Regional issuer configuration escapes its directory")
        if not path.is_file():
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read(65_537)
            if len(raw) > 65_536:
                raise ValueError("Regional issuer configuration exceeds 64 KiB")
            data = json.loads(raw) if filename.endswith(".json") else yaml.safe_load(raw.decode("utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            if filename != "regional_issuers.json":
                continue
            # JSONDecodeError retains the complete private document in its doc attribute.
            # Raise outside the handler so neither exception chain retains that document.
            data = None
            unreadable = True
        else:
            unreadable = False
        if unreadable:
            raise ValueError("Cannot read regional issuer configuration")
        if filename == "regional_issuers.json" and not isinstance(data, dict):
            raise ValueError("Regional issuer configuration must be an object")
        issuers.update(_names(data.get("issuers") if isinstance(data, dict) else data))
        if filename == "regional_issuers.json" and isinstance(data, dict):
            profile.update(data)
    if issuers:
        profile["issuers"] = sorted(issuers)
    return profile


def load_private_external_issuers(settings) -> frozenset[str]:
    return frozenset(RegionalProfile.from_mapping(private_routing_config(settings)).issuers)
