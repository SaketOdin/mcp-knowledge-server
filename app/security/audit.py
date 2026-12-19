"""Audit sinks (adapters for the ``AuditSink`` port).

Every tool call and resource read produces exactly one structured JSON event: who (tenant,
client, subject, transport), what (method, tool/URI, redacted + size-capped arguments),
outcome (``ok`` | ``error`` | ``denied`` | ``rate_limited`` | ``rejected`` | ``timeout``) and how
long it took. Events are redacted *before* they reach the sink.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

from app.security.redaction import redact

MAX_ARG_CHARS = 2000


def _cap(value: Any) -> Any:
    text = json.dumps(value, default=str, ensure_ascii=False)
    if len(text) <= MAX_ARG_CHARS:
        return value
    return {"_truncated": True, "preview": text[:MAX_ARG_CHARS]}


def prepare_event(event: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(redact(dict(event)))
    if "arguments" in out:
        out["arguments"] = _cap(out["arguments"])
    return out


class JsonLinesAuditSink:
    """Writes one JSON object per line to a file or stream (stderr by default, never stdout:
    stdout carries the MCP protocol when running over stdio)."""

    def __init__(self, path: Path | None = None, stream: TextIO | None = None) -> None:
        self._lock = threading.Lock()
        self._stream: TextIO
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = path.open("a", encoding="utf-8")
        else:
            self._stream = stream or sys.stderr

    def emit(self, event: Mapping[str, Any]) -> None:
        line = json.dumps(prepare_event(event), default=str, ensure_ascii=False, sort_keys=True)
        with self._lock:
            self._stream.write(line + "\n")
            self._stream.flush()


class MemoryAuditSink:
    """Test double: keeps prepared events in memory."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, event: Mapping[str, Any]) -> None:
        self.events.append(prepare_event(event))
