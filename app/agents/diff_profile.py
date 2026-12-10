"""Profile a merge request's changes into a size bucket and file areas, without keeping any diff text.

The profile is what the risk rubric can weigh about a change: how big it is and which kinds of file it
touches. Only counts and category names leave this module, so the profile is safe to store and to turn
into typed facts. A diff that GitLab reports as incomplete is not profiled: the size stays unknown
instead of being estimated from a partial view.
"""

import re
from typing import Literal

from typing_extensions import TypedDict

Size = Literal["small", "medium", "large"]
AREAS = ("deployment", "values", "chart", "ci", "application_code", "tests", "docs", "other")
SMALL_FILES, SMALL_LINES = 3, 50
MEDIUM_FILES, MEDIUM_LINES = 10, 300
MAX_FILES = 5000

# First match wins; deployment manifests and values are listed before the generic code and docs rules.
AREA_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ci", re.compile(r"(^|/)(\.gitlab-ci\.ya?ml|\.github/|\.gitlab/|Dockerfile|Jenkinsfile)", re.IGNORECASE)),
    ("values", re.compile(r"(^|/)values[^/]*\.ya?ml$", re.IGNORECASE)),
    ("chart", re.compile(r"(^|/)(Chart\.ya?ml|Chart\.lock|requirements\.ya?ml)$", re.IGNORECASE)),
    ("deployment", re.compile(r"(^|/)(deployment|deploy|manifests?|templates|overlays|kustomize|k8s)/", re.IGNORECASE)),
    ("tests", re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|[._]test\.[a-z]+$", re.IGNORECASE)),
    ("docs", re.compile(r"(^|/)docs?/|\.(md|rst|txt)$", re.IGNORECASE)),
    ("application_code", re.compile(r"\.(py|js|ts|tsx|java|cs|go|rb|rs|kt|sh)$", re.IGNORECASE)),
)
# Areas that change what runs in an environment.
RUNTIME_AREAS = ("deployment", "values", "chart", "ci")


class ChangeProfile(TypedDict):
    complete: bool
    size: Size | None
    files: int
    lines_added: int
    lines_removed: int
    areas: list[str]


def area_of(path: str) -> str:
    for area, pattern in AREA_RULES:
        if pattern.search(path):
            return area
    return "other"


def _count_lines(diff: object) -> tuple[int, int]:
    if not isinstance(diff, str):
        return 0, 0
    added = removed = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def size_bucket(files: int, lines: int) -> Size:
    if files <= SMALL_FILES and lines <= SMALL_LINES:
        return "small"
    if files <= MEDIUM_FILES and lines <= MEDIUM_LINES:
        return "medium"
    return "large"


def profile_changes(changes: list) -> ChangeProfile:
    """Profile a complete list of GitLab change entries; only counts and area names are returned."""
    areas: set[str] = set()
    added = removed = 0
    entries = [item for item in changes[:MAX_FILES] if isinstance(item, dict)]
    for item in entries:
        path = item.get("new_path") or item.get("old_path") or ""
        areas.add(area_of(str(path)))
        plus, minus = _count_lines(item.get("diff"))
        added, removed = added + plus, removed + minus
    return {
        "complete": True, "size": size_bucket(len(entries), added + removed), "files": len(entries),
        "lines_added": added, "lines_removed": removed, "areas": sorted(areas),
    }


def incomplete_profile() -> ChangeProfile:
    return {"complete": False, "size": None, "files": 0, "lines_added": 0, "lines_removed": 0, "areas": []}
