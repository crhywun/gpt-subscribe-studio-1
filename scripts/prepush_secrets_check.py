#!/usr/bin/env python3
"""Fail a push when tracked content looks like real credentials.

Scans every git-tracked file (not the working tree) for payment card numbers
(with a Luhn check), private keys, live API keys, JWTs, proxy credentials and
this project's own production identifiers. Placeholders used by fixtures and
documentation are allowlisted explicitly.
"""
from __future__ import annotations

import re
import subprocess
import sys

ALLOW_FILES = {
    "scripts/plus_har_run.py",            # Stripe's public test PAN 4242...
    "apps/web/src/components/ProtocolPayPanel.tsx",
    "tests/fixtures/elements_session_live.json",
    "scripts/socks_bridge.py",                     # documented placeholder URL
    "tests/unit/test_proxy_input.py",
    "tests/unit/test_redaction.py",
    "tests/unit/test_password_relogin.py",
    "tests/unit/test_tokenize.py",
    "apps/web/tests/team-hosted.test.tsx",
    "packages/core/src/gss_core/relogin/protocol.py",  # builds the URL from variables
    "tests/unit/test_browser_identity.py",
    "tests/unit/test_identity_flow_guards.py",
    "tests/unit/test_llm_solver_browser_identity.py",
    "tests/unit/test_team_preflight_identity.py",
    "tests/unit/test_team_session_identity.py",
    "tests/unit/test_sentinel_identity.py",
}

# Evidence bundles are real captures; they must be reviewed by hand, never
# auto-classified, and are flagged separately below.
EVIDENCE_DIR = "docs/evidence/"
ALLOW_PANS = {"4242424242424242"}

PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("stripe-secret", re.compile(r"\bsk_live_[A-Za-z0-9]{16,}")),
    ("jwt", re.compile(r"\beyJhbGciOi[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}")),
    ("proxy-credential", re.compile(r"socks5h?://[^\s/@:]+:[^\s/@]+@")),
    ("password-literal", re.compile(r"(?i)\b(password|passwd|pwd)\b\s*[:=]\s*[\"'][^\"']{8,}[\"']")),
    ("prod-host", re.compile(r"\b108\.181\.2\.65\b|\bus\.cliproxy\.io\b")),
    ("card-number", re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)")),
]
SKIP_SUFFIX = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".pdf", ".zip", ".gz")


def luhn(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    checksum, parity = 0, len(digits) % 2
    for index, digit in enumerate(digits):
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], capture_output=True, check=True).stdout
    return [name for name in out.decode().split("\0") if name]


def main() -> int:
    findings: list[tuple[str, str, int, str]] = []
    warnings: list[str] = []
    for name in tracked_files():
        if name.endswith(SKIP_SUFFIX):
            continue
        try:
            text = open(name, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        if name.startswith(EVIDENCE_DIR):
            warnings.append(name)
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            for label, pattern in PATTERNS:
                match = pattern.search(line)
                if not match:
                    continue
                value = match.group(0)
                if label == "card-number":
                    digits = re.sub(r"\D", "", value)
                    if not luhn(digits) or digits in ALLOW_PANS or name in ALLOW_FILES:
                        continue
                elif name in ALLOW_FILES:
                    continue
                findings.append((label, name, line_no, value[:12] + "…"))
    for label, name, line_no, preview in findings:
        print(f"{label:18s} {name}:{line_no}  {preview}")
    for name in warnings:
        print(f"{'evidence-review':18s} {name}  (real capture - review before publishing)")
    print(f"\n{len(findings)} blocking finding(s), {len(warnings)} review item(s), "
          f"{len(tracked_files())} tracked files")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
