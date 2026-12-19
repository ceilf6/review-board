"""Privacy gate scanner (§10) with general regexes and RFC/metadata exemptions."""

from __future__ import annotations

import ipaddress
from pathlib import Path
import re
from typing import Any


EXEMPT_LINE_PATTERNS = (
    re.compile(
        r"^\s*[-*]?\s*(?:`)?(?:snapshot_sha256|effective_base_sha|base_sha|head_sha|reviewed_head_sha|snapshot_id|board_id)(?:`)?\s*:\s*"
        r"(?:`)?(?:[0-9a-fA-F]{7,64}|[0-9a-f]{8}|(?:docs|commits|worktree)-r\d{2}-[0-9a-fA-F-]+|None|null|local-worktree-only)(?:`)?\s*$"
    ),
    re.compile(r"^##\s*快照\s*:\s*(?:docs|commits|worktree)-r\d{2}-[0-9a-fA-F-]+\s*$"),
    re.compile(r"^index\s+[0-9a-fA-F]{7,64}\.\.[0-9a-fA-F]{7,64}(?:\s+\d+)?\s*$"),
    re.compile(r"^(?:commit|From)\s+[0-9a-fA-F]{40}\b"),
)

ENV_PLACEHOLDER_RE = re.compile(r"^(?:\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_:-]*\})|\{\{[^}]+\}\}|<[^>]+>)$")

STRONG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 _-]+KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("sk_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    (
        "connection_uri",
        re.compile(
            r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis(?:s)?|amqp(?:s)?)://"
            r"[^/\s:@'\"<>]+:(?!<|\$\{)[^@\s'\"<>]+@[^\s'\"<>]+"
        ),
    ),
    ("deploy_host", re.compile(r"""\bDEPLOY_HOST\s*[:=]\s*(?!<|\$\{)(?:'[^']*'|"[^"]*"|[^\s#;]+)""")),
    ("pem_path", re.compile(r"(?<![A-Za-z0-9_])(?:~|/Users/|/home/|/etc/|/var/|/root/|/opt/)[\w./-]*\.pem\b")),
    (
        "sensitive_assignment",
        re.compile(
            r"(?i)\b(?:\w*[_-])?(?:api[_-]?key|secret|token|password|passwd|auth[_-]?token|credential)[_-]?\w*"
            r"\s*[:=]\s*['\"]?[0-9a-zA-Z/+=_.$:@~%-]{12,}"
        ),
    ),
)

IPV4_CANDIDATE_RE = re.compile(r"(?<![0-9A-Za-z._-])(\d{1,3}(?:\.\d{1,3}){3})(?![0-9A-Za-z._-])")
IPV6_CANDIDATE_RE = re.compile(
    r"(?<![0-9A-Za-z:_.-])"
    r"((?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:"
    r"|:(?::[0-9A-Fa-f]{1,4}){1,7}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}"
    r"|[0-9A-Fa-f]{1,4}:(?::[0-9A-Fa-f]{1,4}){1,6}"
    r"|::(?:ffff(?::0{1,4})?:)?(?:\d{1,3}\.){3}\d{1,3})"
    r"(?![0-9A-Za-z:_.-])"
)
EMAIL_CANDIDATE_RE = re.compile(r"(?<![0-9A-Za-z._%+-])([A-Za-z0-9._%+-]{2,}@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+))(?![0-9A-Za-z_-])")

EXEMPT_IPV4_NETS = (
    ipaddress.ip_network("0.0.0.0/32"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("255.255.255.255/32"),
)

EXEMPT_IPV6_NETS = (
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("ff00::/8"),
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


def _is_exempt_ipv6(ip_str: str) -> bool:
    # Avoid treating 2-part C++/Rust identifiers like `dead::beef` as IPv6 literals
    if "::" in ip_str and ip_str.count(":") == 2:
        lhs, rhs = ip_str.split("::", 1)
        if lhs and rhs and lhs.isalpha() and rhs.isalpha():
            return True
    try:
        addr = ipaddress.IPv6Address(ip_str)
    except ipaddress.AddressValueError:
        return True
    if addr.ipv4_mapped is not None:
        return _is_exempt_ipv4(str(addr.ipv4_mapped))
    if addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_private or addr.is_multicast:
        return True
    return any(addr in net for net in EXEMPT_IPV6_NETS)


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
    left = max(0, start - 16)
    if sep_match:
        key_prefix = matched[: sep_match.end()]
        # Mask the entire RHS of key=value / key: value lines so trailing secret segments never leak
        return (text[left:start] + f"[{key_prefix}<REDACTED>]").strip()
    if len(matched) <= 12:
        masked = "<REDACTED>"
    else:
        masked = matched[:3] + "...<REDACTED>"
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
                    if line[match.end() :].lstrip().startswith("("):
                        # Function/constructor call like `secret = make_ticket(...)`, not a hardcoded credential
                        continue
                    rhs = re.split(r"[:=]", raw_match, maxsplit=1)[-1].strip(" '\"")
                    if (
                        rhs.lower() in PLACEHOLDER_VALUES
                        or ENV_PLACEHOLDER_RE.fullmatch(rhs)
                        or rhs.startswith(("os.environ", "env.", "secrets."))
                    ):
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

        for match in IPV6_CANDIDATE_RE.finditer(line):
            ip6_txt = match.group(1)
            if not _is_exempt_ipv6(ip6_txt):
                hits.append({
                    "source": source_label,
                    "line": lineno,
                    "rule": "ipv6_literal",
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
    """Sanitize any non-exempt IPv4/IPv6 literals from wrapper diagnostic text before storing in round.json."""
    def _repl_v4(match: re.Match[str]) -> str:
        ip_txt = match.group(1)
        return ip_txt if _is_exempt_ipv4(ip_txt) else "<REDACTED_IP>"

    def _repl_v6(match: re.Match[str]) -> str:
        ip6_txt = match.group(1)
        return ip6_txt if _is_exempt_ipv6(ip6_txt) else "<REDACTED_IPV6>"

    cleaned = IPV4_CANDIDATE_RE.sub(_repl_v4, text)
    cleaned = IPV6_CANDIDATE_RE.sub(_repl_v6, cleaned)
    return cleaned


MIN_REDACT_LITERAL_LEN = 4
PEM_BLOCK_RE = re.compile(r"-----BEGIN [A-Z0-9 _-]+KEY-----[\s\S]*?(?:-----END [A-Z0-9 _-]+KEY-----|$)")


def mask_literals(text: str, literals: list[str] | tuple[str, ...] | set[str] | None) -> str:
    """Replace only the given secret literals (longest first); leaves IPs and other content untouched."""
    cleaned = text
    for lit in sorted({str(x) for x in (literals or []) if x and len(str(x)) >= MIN_REDACT_LITERAL_LEN}, key=len, reverse=True):
        cleaned = cleaned.replace(lit, "<REDACTED>")
    return cleaned


def redact_text(text: str, extra_literals: list[str] | tuple[str, ...] | set[str] | None = None) -> str:
    """Mask known secret literals, full PEM blocks, strong secret patterns, and non-exempt IP literals in diagnostic text."""
    if not text:
        return text
    cleaned = mask_literals(text, extra_literals)
    cleaned = PEM_BLOCK_RE.sub("<REDACTED:private_key>", cleaned)
    for rule_name, pattern in STRONG_RULES:
        cleaned = pattern.sub(f"<REDACTED:{rule_name}>", cleaned)
    return strip_ip_literals(cleaned)


def _iter_repo_scan_candidates(repo_resolved: Path) -> list[Path]:
    """Use `git ls-files --cached --others --exclude-standard` inside unignored Git worktrees; fall back to `rglob`."""
    import subprocess

    try:
        inside = subprocess.run(
            ["git", "-C", str(repo_resolved), "rev-parse", "--is-inside-work-tree"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if inside.returncode == 0:
            # If the target directory itself is gitignored (e.g. `self-scan <ignored_subdir>`), fall back to `rglob`.
            self_ignored = subprocess.run(
                ["git", "-C", str(repo_resolved), "check-ignore", "-q", "."],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if self_ignored.returncode != 0:
                listed = subprocess.run(
                    ["git", "-C", str(repo_resolved), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "."],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                if listed.returncode == 0:
                    rels = {raw.decode("utf-8", "surrogateescape") for raw in listed.stdout.split(b"\x00") if raw}
                    return sorted(repo_resolved / rel for rel in rels)
    except OSError:
        pass
    return sorted(repo_resolved.rglob("*"))


def scan_repository_files(repo_dir: Path) -> list[dict[str, Any]]:
    """Scan tracked and unignored untracked files in repo_dir for self-check in CI (§10.6)."""
    hits: list[dict[str, Any]] = []
    skip_dirs = {".git", "__pycache__", ".worktrees", "sessions", "node_modules", ".venv"}
    repo_resolved = repo_dir.resolve()
    for path in _iter_repo_scan_candidates(repo_resolved):
        rel_parts = path.relative_to(repo_resolved).parts
        if any(part in skip_dirs for part in rel_parts):
            continue
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = str(path.relative_to(repo_resolved))
        for hit in scan_text(content, source_label=rel):
            hits.append(hit)
    return hits
