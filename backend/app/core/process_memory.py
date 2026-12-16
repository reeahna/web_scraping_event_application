"""How much memory this process is using, for the hourly memory log line.

The web server and the scheduler share one Render instance, and Render's
metrics only show the container total. Each process logs its own resident size
so a slow climb can be pinned on one of them.
"""

from __future__ import annotations

from pathlib import Path

_STATUS = Path("/proc/self/status")


def current_rss_mb(status_path: Path = _STATUS) -> float | None:
    """Resident memory of this process in MB, or None where /proc is missing
    (macOS, Windows) or unreadable."""
    try:
        text = status_path.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) / 1024
    return None


def memory_log_line(component: str, rss_mb: float | None) -> str:
    if rss_mb is None:
        return f"memory {component}: rss unavailable"
    return f"memory {component}: rss={rss_mb:.0f}MB"
