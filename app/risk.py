"""Deterministic, versioned rollout-risk rubric.

The rubric turns facts the index already holds (link statuses of a trace, or the state of a triage
incident) into a risk level with named factors. It is reproducible and testable; a model may later
narrate it but never produces or changes it.

Honesty about the numbers: the weights are engineering judgment, not calibrated against outcomes.
Every assessment says so (`calibration: "judgment"`). `app/risk_calibration.py` reports, from the
deployments the index records (`trace_deployments`), how often deployments with a given evidence
profile ended unhealthy, and says when there is too little data; it never changes the weights itself.

Version 2 added the environment class, the recent deployment history of the application and the age
of the deployment observation. Version 3 adds the size and file areas of the change (profiled from the
merge request diff when it is indexed) and how often the application was seen degraded recently (from
the audited triage incidents). A change whose size was never profiled, or whose diff GitLab reported as
incomplete, is listed as an unknown input rather than guessed, and an application with no triage
records has unknown incident history, not a clean one.
"""

from datetime import datetime, timedelta, timezone
from typing import Literal

from typing_extensions import TypedDict

from app.agents.diff_profile import RUNTIME_AREAS

RUBRIC_VERSION = 3
Level = Literal["low", "medium", "high", "unknown"]
HIGH_SCORE, MEDIUM_SCORE = 6, 2
INCIDENT_HIGH_SCORE, INCIDENT_MEDIUM_SCORE = 4, 2
HISTORY_WINDOW = 3
INCIDENT_WINDOW = timedelta(days=7)
FRESH_AGE, RECENT_AGE = timedelta(hours=1), timedelta(hours=24)
PRODUCTION_POINTS, OLD_EVIDENCE_POINTS = 1, 1
HISTORY_POINTS = {1: 2, 2: 4}  # unhealthy deployments among the last HISTORY_WINDOW; two or more caps at 4
SIZE_POINTS = {"small": 0, "medium": 1, "large": 2}
RUNTIME_AREA_POINTS = 1  # the change touches deployment manifests, values, chart or CI
INCIDENT_POINTS = {"some": 2, "repeated": 3}
METRIC_POINTS = {"elevated": 1, "high": 3}
METRIC_LABELS = {"error_rate": "error rate", "latency": "p95 latency", "restarts": "container restarts"}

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


class RiskInputs(TypedDict):
    environment: Literal["production", "other", "unclassified"]
    age: Literal["fresh", "recent", "old"] | None
    history: Literal["clean", "unhealthy", "thin"] | None
    change_size: Literal["small", "medium", "large"] | None
    change_areas: list[str]
    incidents: Literal["none", "some", "repeated"] | None
    metrics: dict[str, str] | None


class RiskAssessment(TypedDict):
    rubric_version: int
    basis: Literal["trace", "incident"]
    level: Level
    score: int
    factors: list[RiskFactor]
    unknown_inputs: list[str]
    inputs: RiskInputs
    calibration: Literal["judgment"]
    note: str


NOTE = (
    "Advisory only: a deterministic rubric over recorded evidence, not a verdict or a gate. "
    "Weights are judgment, not calibrated against past outcomes."
)
SIZE_UNKNOWN = "Change size was not profiled for this merge request, so it is not weighed"


def production_applications(settings) -> frozenset[str]:
    return frozenset(item.strip() for item in settings.risk_production_applications.split(",") if item.strip())


def environment_class(application: str | None, production_applications: set[str] | frozenset[str] = frozenset()) -> str:
    """Environment class from the configured production list; an unlisted name is unclassified, not 'other'."""
    if not application or not production_applications:
        return "unclassified"
    return "production" if application in production_applications else "other"


def age_bucket(observed_at: datetime | None, now: datetime | None = None) -> str | None:
    if observed_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    stamp = observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=timezone.utc)
    age = now - stamp
    return "fresh" if age < FRESH_AGE else "recent" if age < RECENT_AGE else "old"


def history_bucket(health: list[str | None] | None) -> str | None:
    """Outcome of the most recent deployments: any non-Healthy among the last few is 'unhealthy'."""
    if health is None:
        return None
    recent = health[:HISTORY_WINDOW]
    if any(value not in (None, "Healthy") for value in recent):
        return "unhealthy"
    return "thin" if len(recent) < HISTORY_WINDOW else "clean"


def incident_bucket(degraded_recently: int | None) -> str | None:
    """None means no triage records exist for the application, which is unknown, not 'none'."""
    if degraded_recently is None:
        return None
    return "none" if degraded_recently == 0 else "some" if degraded_recently == 1 else "repeated"


def _assessment(basis: str, level: Level, score: int, factors: list[RiskFactor], unknown: list[str],
                inputs: RiskInputs) -> RiskAssessment:
    return {
        "rubric_version": RUBRIC_VERSION, "basis": basis, "level": level, "score": score,  # type: ignore[typeddict-item]
        "factors": factors, "unknown_inputs": unknown, "inputs": inputs, "calibration": "judgment", "note": NOTE,
    }


def assess_trace_risk(
    links: list[dict], *, environment: str = "unclassified", age: str | None = None,
    history: list[str | None] | None = None, change: dict | None = None,
    degraded_recently: int | None = None, metrics: dict | None = None,
) -> RiskAssessment:
    """Risk of a change from the link statuses a question requires, plus environment, age, history,
    the size and areas of the change, recent incidents of the application and its canary metrics."""
    factors: list[RiskFactor] = []
    conflicting = False
    required = [link for link in links if link.get("required") and link.get("link") in LINK_POINTS]
    bucket = history_bucket(history)
    size = change.get("size") if isinstance(change, dict) and change.get("complete") else None
    areas = list(change.get("areas") or []) if size else []
    incidents = incident_bucket(degraded_recently)
    observed_metrics = dict(metrics["buckets"]) if isinstance(metrics, dict) and metrics.get("status") == "observed" else None
    inputs: RiskInputs = {  # type: ignore[typeddict-item]
        "environment": environment, "age": age, "history": bucket,
        "change_size": size, "change_areas": areas, "incidents": incidents, "metrics": observed_metrics,
    }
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
        return _assessment("trace", "unknown", 0, [], ["No resolved chain was available to assess"], inputs)
    unknown: list[str] = []
    if size is None:
        unknown.append(
            "GitLab reported an incomplete diff, so the change size is unknown"
            if isinstance(change, dict) and not change.get("complete") else SIZE_UNKNOWN)
    else:
        if SIZE_POINTS[size]:
            factors.append({"code": f"change_{size}", "summary": f"The change is {size} "
                            f"({change.get('files', 0)} file(s), {change.get('lines_added', 0) + change.get('lines_removed', 0)} line(s))",
                            "points": SIZE_POINTS[size]})
        touched = [area for area in areas if area in RUNTIME_AREAS]
        if touched:
            factors.append({"code": "change_touches_runtime_config",
                            "summary": f"The change touches {', '.join(touched).replace('_', ' ')}",
                            "points": RUNTIME_AREA_POINTS})
    if environment == "production":
        factors.append({"code": "environment_production", "summary": "The target is a production environment",
                        "points": PRODUCTION_POINTS})
    if age == "old":
        factors.append({"code": "evidence_old", "summary": "The deployment observation is more than a day old",
                        "points": OLD_EVIDENCE_POINTS})
    if bucket == "unhealthy":
        count = sum(value not in (None, "Healthy") for value in (history or [])[:HISTORY_WINDOW])
        factors.append({
            "code": "recent_deployments_unhealthy",
            "summary": f"{count} of the last {HISTORY_WINDOW} recorded deployments of this environment were not healthy",
            "points": HISTORY_POINTS[min(count, 2)],
        })
    elif bucket == "thin":
        unknown.append(f"Fewer than {HISTORY_WINDOW} deployments are recorded for this environment, so its history is thin")
    if incidents in INCIDENT_POINTS:
        factors.append({
            "code": f"recent_incidents_{incidents}",
            "summary": f"The environment was seen degraded {degraded_recently} time(s) in the last "
                       f"{INCIDENT_WINDOW.days} days",
            "points": INCIDENT_POINTS[incidents],
        })
    elif incidents is None:
        unknown.append("No triage records exist for this environment, so its recent incident history is unknown")
    if observed_metrics:
        for name, value in observed_metrics.items():
            if METRIC_POINTS.get(value):
                factors.append({"code": f"metric_{name}_{value}",
                                "summary": f"The canary's {METRIC_LABELS.get(name, name)} is {value}",
                                "points": METRIC_POINTS[value]})
    elif isinstance(metrics, dict):
        unknown.append(f"Canary metrics could not be read: {metrics.get('reason') or 'no samples'}")
    else:
        unknown.append("No canary metrics source is configured, so runtime behaviour is not weighed")
    score = sum(item["points"] for item in factors)
    level: Level = "high" if conflicting or score >= HIGH_SCORE else "medium" if score >= MEDIUM_SCORE else "low"
    return _assessment("trace", level, score, factors, unknown, inputs)


def assess_incident_risk(incident: dict, *, environment: str = "unclassified") -> RiskAssessment:
    """Severity of a triage incident from its observed state and confirmed causes."""
    unknown = list(incident.get("unknowns") or [])
    evidence = incident.get("evidence") or []
    inputs: RiskInputs = {  # type: ignore[typeddict-item]
        "environment": environment, "age": None, "history": None,
        "change_size": None, "change_areas": [], "incidents": None, "metrics": None,
    }
    if incident.get("state") == "unknown" and any(item.get("status") == "missing" for item in evidence):
        return _assessment("incident", "unknown", 0, [], unknown or ["No Argo CD observation was available"], inputs)
    factors: list[RiskFactor] = []
    state = incident.get("state", "unknown")
    if STATE_POINTS.get(state):
        factors.append({"code": f"state_{state}", "summary": f"The application is {state.replace('_', ' ')}",
                        "points": STATE_POINTS[state]})
    confirmed = incident.get("confirmed_causes") or []
    for cause in confirmed:
        factors.append({"code": f"confirmed_{cause.get('code')}", "summary": str(cause.get("summary", ""))[:200],
                        "points": CONFIRMED_CAUSE_POINTS})
    if environment == "production" and factors:
        factors.append({"code": "environment_production", "summary": "The application is a production environment",
                        "points": PRODUCTION_POINTS})
    if any(item.get("status") == "stale" for item in evidence):
        unknown.append("The observation is stale, so the current state may differ")
    score = sum(item["points"] for item in factors)
    level: Level = "high" if confirmed or score >= INCIDENT_HIGH_SCORE else "medium" if score >= INCIDENT_MEDIUM_SCORE else "low"
    return _assessment("incident", level, score, factors, unknown, inputs)
