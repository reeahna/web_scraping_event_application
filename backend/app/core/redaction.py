"""Redact short-lived secrets (a request recipe's per-run token) from anything
that leaves the process: log lines and error-monitoring events.

A run registers its token for as long as it is in use (`ephemeral_secret`).
While registered, every log record that passes the app's log handler and every
Sentry event and breadcrumb has that value replaced with `REDACTED`. Breadcrumbs
are scrubbed when recorded, so a breadcrumb still held after the run ends was
already clean. Nothing here is persisted: the registry is an in-memory set.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

REDACTED = "[redacted]"
# Never register something short enough to match ordinary text.
_MIN_SECRET_LENGTH = 8

_lock = threading.Lock()
_active: dict[str, int] = {}


@contextmanager
def ephemeral_secret(value: str) -> Iterator[None]:
    """Redact `value` everywhere this module reaches while the block runs."""
    if not value or len(value) < _MIN_SECRET_LENGTH:
        yield
        return
    with _lock:
        _active[value] = _active.get(value, 0) + 1
    try:
        yield
    finally:
        with _lock:
            remaining = _active.get(value, 0) - 1
            if remaining > 0:
                _active[value] = remaining
            else:
                _active.pop(value, None)


def active_secret_count() -> int:
    with _lock:
        return len(_active)


def redact_text(text: str) -> str:
    with _lock:
        secrets = list(_active)
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, REDACTED)
    return text


def redact_data(node: Any) -> Any:
    """`node` (plain JSON-like data) with every registered secret replaced in
    every string, keys included."""
    with _lock:
        if not _active:
            return node
    if isinstance(node, str):
        return redact_text(node)
    if isinstance(node, dict):
        return {redact_data(k): redact_data(v) for k, v in node.items()}
    if isinstance(node, list):
        return [redact_data(item) for item in node]
    if isinstance(node, tuple):
        return tuple(redact_data(item) for item in node)
    return node


class RedactingFilter(logging.Filter):
    """Rewrites a record's message so no registered secret reaches a handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        with _lock:
            if not _active:
                return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string must not drop the record
            return True
        redacted = redact_text(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        # Exception text (message and traceback) is formatted from exc_info
        # unless exc_text is already set, so set it, redacted.
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True
