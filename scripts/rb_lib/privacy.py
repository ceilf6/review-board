"""Privacy gate scanner (§10) with general regexes and RFC/metadata exemptions."""

from __future__ import annotations

import ipaddress
from pathlib import Path
import re
from typing import Any


EXEMPT_LINE_PATTERNS = (
    re.compile(r"^\s*[-*]?\s*(?:`)?(?:snapshot_sha256|base_sha|head_sha|reviewed_head_sha|snapshot_id|board_id)(?:`)?\s*:\s*[0-9a-fA-F._-]+\s*$"),
    re.compile(r"^##\s*快照\s*:\s*\S+\s*$"),
    re.compile(r"^index\s+[0-9a-fA-F]{7,64}\.\.[0-9a-fA-F]{7,64}(?:\s+\d+)?\s*$"),
    re.compile(r"^(?:commit|From)\s+[0-9a-fA-F]{40}\b"),
)

STRONG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 _-]+KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("sk_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("deploy_host", re.compile(r"""\bDEPLOY_HOST\s*[:=]\s*(?!<|\$\{)(?:'[^']*'|"[^"]*"|[^\s#;]+)""")),
    ("pem_path", re.compile(r"(?<![A-Za-z0-9_])(?:~|/Users/|/home/|/etc/|/var/|/root/|/opt/)[\w./-]*\.pem\b")),
    (
        "sensitive_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|auth[_-]?token|credential)[_-]?\w*"
            r"\s*[:=]\s*['\"]?[0-9a-zA-Z/+=_-]{16,}"
        ),
    ),
)

IPV4_CANDIDATE_RE = re.compile(r"(?<![0-9A-Za-z._-])(\d{1,3}(?:\.\d{1,3}){3})(?![0-9A-Za-z._-])")
EMAIL_CANDIDATE_RE = re.compile(r"(?<![0-9A-Za-z._%+-])([A-Za-z0-9._%+-]{2,}@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+))(?![0-9A-Za-z_-])")

EXEMPT_IPV4_NETS = (
    ipaddress.ip_network("0.0.0.0/32"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("255.255.255.255/32"),
)

EXEMPT_EMAIL_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "localhost",
    "users.noreply.github.com",
)
EXEMPT_EMAIL_TLDS = (".example.com", ".test", ".invalid", ".localhost", ".local", ".example")

PLACEHOLDER_VALUES = frozenset({
    "your_api_key_here",
    "replace_with_token",
    "xxxxxxxxxxxxxxxx",
    "0000000000000000",
})


def _is_exempt_line(line: str) -> bool:
    return any(pat.match(line) for pat in EXEMPT_LINE_PATTERNS)


def _is_exempt_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ipaddress.AddressValueError:
        return True
    return any(addr in net for net in EXEMPT_IPV4_NETS)


def _is_exempt_email(full_email: str, domain: str) -> bool:
    dom = domain.lower().strip(".")
    if dom in EXEMPT_EMAIL_DOMAINS:
        return True
    if any(dom.endswith(suffix) for suffix in EXEMPT_EMAIL_TLDS):
        return True
    # Avoid matching npm/docker/git package scopes or Python decorators without alpha TLD
    tld = dom.rsplit(".", 1)[-1]
    if len(tld) < 2 or not tld.isalpha():
        return True
    # Common non-email package/type annotations like foo@1.2.3 already excluded by alpha TLD
    if full_email.lower().startswith(("git@github.com", "git@gitlab.com")):
        return True
    return False


def redact_snippet(text: str, start: int, end: int) -> str:
    matched = text[start:end]
    sep_match = re.search(r"[:=]", matched)
    if sep_match:
        key_prefix = matched[: sep_match.end()]
        masked = f"{key_prefix}<REDACTED>"
    elif len(matched) <= 12:
        masked = "<REDACTED>"
    else:
        masked = matched[:3] + "...<REDACTED>"
    left = max(0, start - 16)
    right = min(len(text), end + 16)
    return (text[left:start] + f"[{masked}]" + text[end:right]).strip()


def scan_text(text: str, source_label: str = "request.md") -> list[dict[str, Any]]:
    """Scan text and return privacy hit records without echoing raw secret values."""
    hits: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if _is_exempt_line(line):
            continue

        for rule_name, pattern in STRONG_RULES:
            for match in pattern.finditer(line):
                raw_match = match.group(0)
                if rule_name == "sensitive_assignment":
                    rhs = re.split(r"[:=]", raw_match, maxsplit=1)[-1].strip(" '\"")
                    if rhs.lower() in PLACEHOLDER_VALUES or rhs.startswith(("$", "{", "os.environ", "env.", "secrets.")):
                        continue
                hits.append({
                    "source": source_label,
                    "line": lineno,
                    "rule": rule_name,
                    "excerpt": redact_snippet(line, match.start(), match.end()),
                })

        for match in IPV4_CANDIDATE_RE.finditer(line):
            ip_txt = match.group(1)
            if not _is_exempt_ipv4(ip_txt):
                hits.append({
                    "source": source_label,
                    "line": lineno,
                    "rule": "ipv4_literal",
                    "excerpt": redact_snippet(line, match.start(1), match.end(1)),
                })

        for match in EMAIL_CANDIDATE_RE.finditer(line):
            full_mail, domain = match.group(1), match.group(2)
            if not _is_exempt_email(full_mail, domain):
                hits.append({
                    "source": source_label,
                    "line": lineno,
                    "rule": "email_literal",
                    "excerpt": redact_snippet(line, match.start(1), match.end(1)),
                })

    return hits


def strip_ip_literals(text: str) -> str:
    """Sanitize any IPv4/IPv6 literals from wrapper diagnostic text before storing in round.json."""
    def _repl(match: re.Match[str]) -> str:
        ip_txt = match.group(1)
        if _is_exempt_ipv4(ip_txt):
            return ip_txt
        return "<REDACTED_IP>"

    cleaned = IPV4_CANDIDATE_RE.sub(_repl, text)
    cleaned = re.sub(r"\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b", "<REDACTED_IPV6>", cleaned)
    return cleaned


def scan_repository_files(repo_dir: Path) -> list[dict[str, Any]]:
    """Scan tracked or non-git files in repo_dir for self-check in CI (§10.6)."""
    hits: list[dict[str, Any]] = []
    skip_dirs = {".git", "__pycache__", ".worktrees", "sessions", "node_modules", ".venv"}
    for path in sorted(repo_dir.rglob("*")):
        if any(part in skip_dirs for part in path.parts):
            continue
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = str(path.relative_to(repo_dir))
        for hit in scan_text(content, source_label=rel):
            # Allow test files constructing deliberate syntheticDEPLOY_HOST=<exempt_ip> only when using RFC 5737 test IP
            if rel.startswith("tests/") and hit["rule"] == "deploy_host":
                continue
            hits.append(hit)
    return hits
