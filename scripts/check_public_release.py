#!/usr/bin/env python3
"""Reject local-only paths and sensitive values from the Git candidate set."""

from __future__ import annotations

import codecs
import ipaddress
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple, Sequence


class Finding(NamedTuple):
    path: str
    rule: str
    line: int | None = None


FORBIDDEN_PARTS = {
    ".claude",
    ".playwright-cli",
    "browser-profile",
    "data",
    "logs",
    "private",
    "runtime",
    "vault",
}
FORBIDDEN_NAMES = {".env", "config.yaml", "cookies", "cookies-journal", "login data", "login data-journal", "local state"}
FORBIDDEN_SUFFIXES = {
    ".db",
    ".db-shm",
    ".db-wal",
    ".log",
    ".sqlite",
    ".sqlite3",
}

IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
HOST_RE = re.compile(
    r"(?i)(?:(?:https?:)?//(?:[^/\s@]+@)?|[\w.+-]+@|\b(?=www\.))"
    r"((?:[a-z0-9-]+\.)+[a-z]{2,})(?![a-z0-9-])"
)
BARE_HOST_RE = re.compile(
    r"(?i)(?<![a-z0-9_.-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com|cn|net|org|gov|edu|biz))(?![a-z0-9_-]|\.[a-z0-9])"
)
PUBLIC_HOSTS = frozenset({
    "chatgpt.com", "open.feishu.com",
    "api.openai.com", "apihub.agnes-ai.com", "docs.astral.sh", "github.com",
    "schemas.openxmlformats.org", "www.w3.org", "react.dev", "open.feishu.cn",
    "www.feishu.cn", "files.pythonhosted.org", "pypi.org", "registry.npmjs.org",
    "opencollective.com", "tidelift.com",
})


def public_host(host: str) -> bool:
    host = host.lower()
    return host in PUBLIC_HOSTS or any(
        host == suffix or host.endswith("." + suffix)
        for suffix in ("invalid", "test", "example", "localhost", "example.com", "example.org", "example.net")
    )


CONTENT_RULES = (
    (
        "credential_value",
        re.compile(
            r"(?i)(?:\b(?:gh[pousr]_|sk-)[A-Za-z0-9_-]{16,}"
            r"|\b(?:api[_-]?key|authorization|secret|token)\b\s*[:=]\s*[\"'][^\"']{8,}[\"'])"
        ),
    ),
    ("cookie_header", re.compile(r"(?i)\bcookie\s*:\s*\S+")),
    ("personal_absolute_path", re.compile(r"(?:/(?:home|Users)/[^/\s]+/|[A-Za-z]:[/\\]Users[/\\][^/\\\s\"']+)")),
    (
        "site_numeric_identifier",
        re.compile(r"[?&][A-Za-z][A-Za-z0-9_-]*=[+-]?\d{12,}(?:[&#\s\"']|$)"),
    ),
)
LONG_IDENTIFIER_RE = re.compile(r"[+-]?\d{12,}")

DOCUMENTATION_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)


def candidate_paths(root: Path) -> list[Path]:
    """Return tracked and untracked, non-ignored Git candidates."""
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
    )
    return [root / value.decode("utf-8") for value in result.stdout.split(b"\0") if value]


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def _forbidden_path(relative: str) -> bool:
    # Apply the target Windows filesystem's case-insensitive boundary in Linux CI too.
    path = Path(relative.casefold())
    return (
        bool(FORBIDDEN_PARTS.intersection(path.parts))
        or (bool(path.parts) and path.parts[0].startswith((".audit-test-", ".test-tmp")))
        or any(part.startswith("browser-profile") for part in path.parts)
        or path.name in FORBIDDEN_NAMES
        or any(path.name.endswith(suffix) for suffix in FORBIDDEN_SUFFIXES)
        or re.search(r"\.(?:db|sqlite3?)-(?:journal|wal|shm)$", path.name) is not None
    )


def _public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return True
    return (
        address.is_loopback
        or address.is_unspecified
        or any(address in network for network in DOCUMENTATION_NETWORKS)
    )


def scan_paths(paths: Sequence[Path], root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in paths:
        relative = _relative(path, root)
        if _forbidden_path(relative):
            findings.append(Finding(relative, "forbidden_path"))
            continue
        if not path.is_file():
            continue
        payload = path.read_bytes()
        text_file = path.suffix.casefold() in {".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".toml",
                                               ".py", ".ps1", ".sh", ".ts", ".tsx", ".js", ".html", ".css"}
        if payload.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            encoding = "utf-32"
        elif payload.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            encoding = "utf-16"
        elif b"\0" in payload:
            if text_file:
                findings.append(Finding(relative, "unreadable_text"))
            continue
        else:
            encoding = "utf-8-sig"
        try:
            text = payload.decode(encoding)
        except UnicodeDecodeError:
            if text_file:
                findings.append(Finding(relative, "unreadable_text"))
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            # A quoted .com filename joined with pathlib's / operator is a DOS executable.
            bare_text = re.sub(r"""/\s*(["'])[\w-]+\.com\1""", "/", line)
            bare_hosts = (match[1] for match in BARE_HOST_RE.finditer(bare_text))
            if (any(not public_host(host) for host in bare_hosts)
                    or any(not public_host(match[1]) for match in HOST_RE.finditer(line))):
                findings.append(Finding(relative, "non_public_host", line_number))
            if relative.startswith("tests/") and "public-release: synthetic" in line:
                continue
            for match in IPV4_RE.finditer(line):
                if not _public_ip(match.group(0)):
                    findings.append(Finding(relative, "non_public_ip", line_number))
                    break
            for rule, pattern in CONTENT_RULES:
                if pattern.search(line):
                    findings.append(Finding(relative, rule, line_number))
            if relative.startswith("src/") and LONG_IDENTIFIER_RE.search(line):
                findings.append(Finding(relative, "embedded_long_identifier", line_number))
    return findings


def format_finding(finding: Finding) -> str:
    location = finding.path
    if finding.line is not None:
        location = f"{location}:{finding.line}"
    return f"{location}: {finding.rule}"


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    findings = scan_paths(candidate_paths(root), root=root)
    for finding in findings:
        print(format_finding(finding))
    if findings:
        print(f"Public release check failed with {len(findings)} finding(s).")
        return 1
    print("Public release check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
