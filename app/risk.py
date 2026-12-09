"""Deterministic, versioned rollout-risk rubric.

The rubric turns facts the index already holds (link statuses of a trace, or the state of a triage
incident) into a risk level with named factors. It is reproducible and testable; a model may later
narrate it but never produces or changes it.

Honesty about the numbers: the weights are engineering judgment, not calibrated against outcomes.
Every assessment says so (`calibration: "judgment"`). Calibrating them needs real deployment history,
which the index records over time (`trace_deployments`), and is deliberately left for later.
"""

from typing import Literal

from typing_extensions import TypedDict

RUBRIC_VERSION = 1
Level = Literal["low", "medium", "high", "unknown"]
HIGH_SCORE, MEDIUM_SCORE = 6, 2
INCIDENT_HIGH_SCORE, INCIDENT_MEDIUM_SCORE = 4, 2

# points for a required link by status; verified is always 0
LINK_POINTS: dict[str, dict[str, int]] = {
    "jira_tickets": {"claimed": 1, "unknown": 1, "conflicting": 5},
    "merge_request": {"claimed": 1, "unknown": 2, "conflicting": 5},
    "merge_approval": {"claimed": 2, "unknown": 2, "conflicting": 5},
    "source_commit": {"claimed": 2, "unknown": 3, "conflicting": 5},
    "image_publication": {"claimed": 2, "unknown": 3, "conflicting": 5},
    "bundle": {"claimed": 4, "unknown": 3, "conflicting": 5},
    "deployment": {"claimed": 1, "unknown": 2, "conflicting": 5},
    "runtime": {"claimed": 1, "unknown": 1, "conflicting": 5},
}
LINK_LABELS = {
    "jira_tickets": "Jira reference", "merge_request": "merge request", "merge_approval": "merge approval", "source_commit": "source commit",
    "image_publication": "image digest", "bundle": "approved bundle", "deployment": "deployment",
    "runtime": "runtime observation",
}
STATE_POINTS = {"degraded": 4, "missing": 4, "out_of_sync": 2, "unknown": 2, "progressing": 1, "healthy": 0}
CONFIRMED_CAUSE_POINTS = 5


class RiskFactor(TypedDict):
    code: str
    summary: str
    points: int


class RiskAssessment(TypedDict):
    rubric_version: int
    basis: Literal["trace", "incident"]
    level: Level
    score: int
    factors: list[RiskFactor]
    unknown_inputs: list[str]
    calibration: Literal["judgment"]
    note: str


NOTE = (
    "Advisory only: a deterministic rubric over recorded evidence, not a verdict or a gate. "
    "Weights are judgment, not calibrated against past outcomes."
)


def _assessment(basis: str, level: Level, score: int, factors: list[RiskFactor], unknown: list[str]) -> RiskAssessment:
    return {
        "rubric_version": RUBRIC_VERSION, "basis": basis, "level": level, "score": score,  # type: ignore[typeddict-item]
        "factors": factors, "unknown_inputs": unknown, "calibration": "judgment", "note": NOTE,
    }


def assess_trace_risk(links: list[dict]) -> RiskAssessment:
    """Risk of a change from the statuses of the links a question requires."""
    factors: list[RiskFactor] = []
    conflicting = False
    required = [link for link in links if link.get("required") and link.get("link") in LINK_POINTS]
    for link in required:
        status = link.get("status")
        points = LINK_POINTS[link["link"]].get(status, 0)
        conflicting = conflicting or status == "conflicting"
        if points:
            factors.append({
                "code": f"{link['link']}_{status}",
                "summary": f"The {LINK_LABELS[link['link']]} link is {status}",
                "points": points,
            })
    if not required:
        return _assessment("trace", "unknown", 0, [], ["No resolved chain was available to assess"])
    score = sum(item["points"] for item in factors)
    level: Level = "high" if conflicting or score >= HIGH_SCORE else "medium" if score >= MEDIUM_SCORE else "low"
    return _assessment("trace", level, score, factors, [])


def assess_incident_risk(incident: dict) -> RiskAssessment:
    """Severity of a triage incident from its observed state and confirmed causes."""
    unknown = list(incident.get("unknowns") or [])
    evidence = incident.get("evidence") or []
    if incident.get("state") == "unknown" and any(item.get("status") == "missing" for item in evidence):
        return _assessment("incident", "unknown", 0, [], unknown or ["No Argo CD observation was available"])
    factors: list[RiskFactor] = []
    state = incident.get("state", "unknown")
    if STATE_POINTS.get(state):
        factors.append({"code": f"state_{state}", "summary": f"The application is {state.replace('_', ' ')}",
                        "points": STATE_POINTS[state]})
    confirmed = incident.get("confirmed_causes") or []
    for cause in confirmed:
        factors.append({"code": f"confirmed_{cause.get('code')}", "summary": str(cause.get("summary", ""))[:200],
                        "points": CONFIRMED_CAUSE_POINTS})
    if any(item.get("status") == "stale" for item in evidence):
        unknown.append("The observation is stale, so the current state may differ")
    score = sum(item["points"] for item in factors)
    level: Level = "high" if confirmed or score >= INCIDENT_HIGH_SCORE else "medium" if score >= INCIDENT_MEDIUM_SCORE else "low"
    return _assessment("incident", level, score, factors, unknown)
