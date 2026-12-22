"""Local redaction pre-check for user free text (P0-D).

Truncation is NOT redaction: a 200-character excerpt can still carry an API
key, a phone number, an email or a labeled student ID. This module detects
high-risk structured patterns in user free text and replaces them with typed
markers BEFORE the text reaches the model provider, the persisted workspace
or exported evidence.

Honest scope: this is structured-secret risk mitigation. It cannot recognize
arbitrary confidential research prose, and it never claims to. Public
experience mode additionally relies on synthetic data plus input length caps.
"""

import re

# Ordered: specific patterns first, generic secret-looking runs last.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # Provider-style API keys and similar prefixed tokens.
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    # Labeled secrets (both English and Chinese labels).
    (
        "labeled_secret",
        re.compile(
            r"(?:api[_-]?key|access[_-]?token|secret|password|passwd|pwd|"
            r"密码|口令|密钥|令牌)\s*[:=：]\s*\S{6,}",
            re.IGNORECASE,
        ),
    ),
    # Chinese mainland mobile numbers.
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    # Emails.
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    # Explicitly labeled student/employee IDs.
    (
        "student_id",
        re.compile(
            r"(?:学号|student[_-]?id|工号|employee[_-]?id)\s*[:=：]?\s*[A-Za-z0-9]{5,}",
            re.IGNORECASE,
        ),
    ),
    # Long hex/base64-looking runs (keys, tokens, hashes-as-secrets).
    ("long_secret", re.compile(r"\b[A-Fa-f0-9]{32,}\b|\b[A-Za-z0-9+/]{40,}={0,2}\b")),
]


def redact(text: str) -> tuple[str, list[str]]:
    """Return (redacted_text, kinds_found), preserving length sanity.

    Every replacement is a typed marker so downstream consumers can see that
    content was removed, never silently drop characters.
    """
    found: list[str] = []

    def _sub(kind: str, match: re.Match[str]) -> str:
        found.append(kind)
        return f"[已脱敏:{kind}]"

    result = text
    for kind, pattern in _PATTERNS:
        result = pattern.sub(lambda m, k=kind: _sub(k, m), result)
    return result, sorted(set(found))


def has_sensitive_content(text: str) -> bool:
    return bool(redact(text)[1])
