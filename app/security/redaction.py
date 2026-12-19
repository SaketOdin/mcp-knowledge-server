"""Secrets redaction for logs and the audit trail.

Two passes: (1) values under sensitive *keys* are replaced wholesale; (2) every string is
scanned for well-known secret *shapes* (bearer tokens, JWTs, Anthropic/OpenAI/AWS/GitHub keys,
private-key blocks, ``password=...`` pairs). Applied as a structlog processor so nothing can
reach a log sink unredacted, including exceptions and third-party library messages.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"(authorization|password|passwd|secret|token|api[_-]?key|cookie|session|credential|private[_-]?key)",
    re.IGNORECASE,
)
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), REDACTED),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), f"Bearer {REDACTED}"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"), REDACTED),  # JWT
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{10,}"), REDACTED),  # Anthropic
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}"), REDACTED),  # OpenAI-style
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),  # AWS access key id
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"), REDACTED),  # GitHub
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), REDACTED),  # Slack
    (
        re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)\s*[=:]\s*[^\s,;&\"']+"),
        r"\1=" + REDACTED,
    ),
]
_MAX_DEPTH = 6


def redact_text(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            k: (REDACTED if isinstance(k, str) and _SENSITIVE_KEY.search(k) else redact(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [redact(v, depth + 1) for v in value]
    return value


def redaction_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor. Keeps the structural keys (``event``, ``level``...) readable."""
    for key in list(event_dict.keys()):
        if key in ("level", "timestamp", "logger"):
            continue
        if _SENSITIVE_KEY.search(key) and key != "event":
            event_dict[key] = REDACTED
        else:
            event_dict[key] = redact(event_dict[key])
    return event_dict
