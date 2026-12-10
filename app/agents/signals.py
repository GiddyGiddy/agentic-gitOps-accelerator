"""Reduce Kubernetes events and container logs to a closed set of signal codes.

Event messages and log lines are free text that anyone who can influence a workload can write, and logs
can hold secrets. Nothing here keeps or forwards that text: events become a code, an object name and a
count; log lines become counts per code and are discarded. Only these codes can reach a model, and only
after the deterministic incident builder has decided what they mean.
"""

import re
from typing import Literal

from typing_extensions import TypedDict

EVENT_SIGNALS = (
    "image_not_found", "image_pull_unauthorized", "image_pull_backoff", "container_crash_loop",
    "container_oom_killed", "probe_failed", "scheduling_failed", "volume_mount_failed",
    "container_config_missing", "quota_exceeded",
)
LOG_SIGNALS = (
    "log_connection_refused", "log_permission_denied", "log_dns_failure", "log_out_of_memory", "log_exception",
)
ALL_SIGNALS = (*EVENT_SIGNALS, *LOG_SIGNALS)
MAX_EVENTS = 100
MAX_LOG_LINES = 200
PULL_CONTEXT = r"(?:pull|image)"

# Order matters: the first matching rule wins, so specific image-pull causes come before the generic back-off.
EVENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("image_not_found", re.compile(rf"{PULL_CONTEXT}.*(?:not found|notfound|manifest unknown)", re.IGNORECASE | re.DOTALL)),
    ("image_pull_unauthorized", re.compile(
        rf"{PULL_CONTEXT}.*(?:unauthorized|authentication required|denied|forbidden|\b40[13]\b)", re.IGNORECASE | re.DOTALL)),
    ("image_pull_backoff", re.compile(r"errimagepull|imagepullbackoff|back-?off pulling image", re.IGNORECASE)),
    ("container_oom_killed", re.compile(r"oomkill|out of memory", re.IGNORECASE)),
    ("container_crash_loop", re.compile(r"back-?off restarting failed container|crashloopbackoff", re.IGNORECASE)),
    ("container_config_missing", re.compile(
        r"createcontainerconfigerror|(?:configmap|secret) .*not found|couldn'?t find key", re.IGNORECASE)),
    ("quota_exceeded", re.compile(r"exceeded quota", re.IGNORECASE)),
    ("scheduling_failed", re.compile(r"failedscheduling|\d+/\d+ nodes are available", re.IGNORECASE)),
    ("volume_mount_failed", re.compile(r"failedmount|failedattachvolume|unable to attach or mount", re.IGNORECASE)),
    ("probe_failed", re.compile(r"probe failed|\bunhealthy\b", re.IGNORECASE)),
)
LOG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("log_connection_refused", re.compile(r"connection refused|econnrefused", re.IGNORECASE)),
    ("log_permission_denied", re.compile(r"permission denied|eacces|\bforbidden\b", re.IGNORECASE)),
    ("log_dns_failure", re.compile(
        r"no such host|name or service not known|temporary failure in name resolution", re.IGNORECASE)),
    ("log_out_of_memory", re.compile(r"out of memory|cannot allocate memory|oomkill", re.IGNORECASE)),
    ("log_exception", re.compile(
        r"traceback \(most recent call last\)|exception in thread|\bpanic:|fatal error|unhandled exception", re.IGNORECASE)),
)


class Signal(TypedDict):
    code: str
    source: Literal["events", "logs"]
    object: str
    count: int


def _object(event: dict) -> str:
    target = event.get("involvedObject") if isinstance(event.get("involvedObject"), dict) else {}
    kind, name = str(target.get("kind") or "")[:40], str(target.get("name") or "")[:120]
    return f"{kind}/{name}" if kind and name else "unknown"


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 10_000 else 1


def classify_events(events: list) -> list[Signal]:
    """Warning events only; a Normal event is progress, not a symptom. Message text is matched, never kept."""
    found: dict[tuple[str, str], int] = {}
    for event in events[:MAX_EVENTS]:
        if not isinstance(event, dict) or event.get("type") != "Warning":
            continue
        text = f"{event.get('reason') or ''} {event.get('message') or ''}"[:2000]
        for code, pattern in EVENT_RULES:
            if pattern.search(text):
                key = (code, _object(event))
                found[key] = found.get(key, 0) + _count(event.get("count"))
                break
    return [
        {"code": code, "source": "events", "object": obj, "count": count}
        for (code, obj), count in sorted(found.items())
    ]


def classify_log_lines(lines: list[str], pod: str) -> list[Signal]:
    """Counts per code for one pod's recent log lines. The lines themselves are not returned or stored."""
    counts: dict[str, int] = {}
    for line in lines[:MAX_LOG_LINES]:
        if not isinstance(line, str):
            continue
        for code, pattern in LOG_RULES:
            if pattern.search(line[:2000]):
                counts[code] = counts.get(code, 0) + 1
    return [
        {"code": code, "source": "logs", "object": f"Pod/{pod}"[:130], "count": count}
        for code, count in sorted(counts.items())
    ]


def latest_timestamp(events: list) -> str | None:
    stamps = [
        str(event.get(key)) for event in events[:MAX_EVENTS] if isinstance(event, dict)
        for key in ("lastTimestamp", "eventTime") if event.get(key)
    ]
    return max(stamps) if stamps else None
