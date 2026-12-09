"""Deployment triage: turn an Argo CD application observation into a structured incident.

Everything here is deterministic and read-only. The incident separates what was observed,
what is only a *possible* cause, and what is missing. A cause is called confirmed only when
two independent sources agree; Argo CD metadata alone never proves why a workload is unhealthy
(for example, why an image pull failed). No model is involved and nothing is written to Git or
to the cluster.
"""

from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote, urlsplit

from typing_extensions import NotRequired, TypedDict

from app.risk import RiskAssessment, assess_incident_risk

STALE_AFTER = timedelta(minutes=30)
MAX_TEXT = 240

State = Literal["healthy", "out_of_sync", "degraded", "progressing", "missing", "unknown"]
FetchError = Literal["not_found", "forbidden", "unreachable"]

LIMITATIONS = (
    "Argo CD metadata shows symptoms, not proof of cause; possible causes are hypotheses to check.",
    "Kubernetes events and registry state were not collected, so image pull failures cannot be explained from here.",
    "This incident is a point-in-time observation; it changes nothing in Git or the cluster.",
)

PULL_FAILURES = ("imagepullbackoff", "errimagepull", "invalidimagename", "errimageneverpull")


class Evidence(TypedDict):
    kind: str
    status: Literal["observed", "stale", "missing"]
    observed_at: str | None
    detail: str
    links: list[str]


class Cause(TypedDict):
    code: str
    summary: str
    basis: str


class Action(TypedDict):
    code: str
    summary: str


class Incident(TypedDict):
    application: str
    state: State
    observed_at: str | None
    sync_status: str | None
    health_status: str | None
    revision: str | None
    target_revision: str | None
    evidence: list[Evidence]
    possible_causes: list[Cause]
    confirmed_causes: list[Cause]
    recommended_actions: list[Action]
    unknowns: list[str]
    limitations: list[str]
    risk: NotRequired[RiskAssessment]


def _text(value: object) -> str:
    return value[:MAX_TEXT] if isinstance(value, str) else ""


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: object) -> str | None:
    parsed = _parse_time(value)
    return parsed.isoformat() if parsed else None


def _links(argocd_url: str, name: str, repo_url: object, revision: str | None) -> list[str]:
    links: list[str] = []
    if argocd_url.startswith("https://"):
        links.append(f"{argocd_url.rstrip('/')}/applications/{quote(name, safe='')}")
    if isinstance(repo_url, str) and repo_url.startswith("https://") and revision:
        parts = urlsplit(repo_url)
        path = parts.path.removesuffix(".git").rstrip("/")
        marker = "/commit/" if parts.netloc == "github.com" else "/-/commit/"
        links.append(f"{parts.scheme}://{parts.netloc}{path}{marker}{quote(revision, safe='')}")
    return links


def _state(sync: str | None, health: str | None) -> State:
    if health == "Degraded":
        return "degraded"
    if health == "Missing":
        return "missing"
    if sync == "OutOfSync":
        return "out_of_sync"
    if health == "Progressing":
        return "progressing"
    if sync == "Synced" and health == "Healthy":
        return "healthy"
    return "unknown"


def build_incident(
    name: str, application: dict | None, *, argocd_url: str = "", now: datetime | None = None,
    fetch_error: FetchError | None = None, expected_revision: str | None = None,
    rollback_available: bool = False, stale_after: timedelta = STALE_AFTER, tree: dict | None = None,
    environment: str = "unclassified",
) -> Incident:
    """Build the incident for one application.

    `expected_revision` is the configuration commit declared by an approved bundle or deployment
    evidence; it lets a revision mismatch be confirmed from two sources. `rollback_available` is
    true only when an approved bundle exists to base a draft rollback on. `tree` is Argo CD's
    resource tree, where pod-level health appears; the application object lists only synced resources.
    """
    now = now or datetime.now(timezone.utc)
    possible: list[Cause] = []
    confirmed: list[Cause] = []
    actions: list[Action] = []
    unknowns: list[str] = []
    evidence: list[Evidence] = []

    def action(code: str, summary: str) -> None:
        if all(item["code"] != code for item in actions):
            actions.append({"code": code, "summary": summary})

    def possible_cause(code: str, summary: str, basis: str) -> None:
        possible.append({"code": code, "summary": summary, "basis": _text(basis)})

    status = application.get("status") if isinstance(application, dict) else None
    if not isinstance(application, dict) or not application or not isinstance(status, dict) or not status:
        reasons = {
            "not_found": "Argo CD reports no such application, or it is not visible to the reader credential",
            "forbidden": "The Argo CD reader credential is not authorized for this application",
            "unreachable": "Argo CD could not be reached",
        }
        reason = reasons.get(fetch_error or "", "Argo CD returned no status for the application")
        unknowns.append(reason)
        evidence.append({"kind": "argocd_application", "status": "missing", "observed_at": None,
                         "detail": reason, "links": _links(argocd_url, name, None, None)})
        action("refresh_evidence", "Check Argo CD access and that the application exists, then observe it again")
        missing: Incident = {
            "application": name, "state": "unknown", "observed_at": None, "sync_status": None,
            "health_status": None, "revision": None, "target_revision": None, "evidence": evidence,
            "possible_causes": [], "confirmed_causes": [], "recommended_actions": actions,
            "unknowns": unknowns, "limitations": list(LIMITATIONS),
        }
        missing["risk"] = assess_incident_risk(missing, environment=environment)
        return missing

    sync = _text(status.get("sync", {}).get("status")) or None
    health = _text(status.get("health", {}).get("status")) or None
    revision = _text(status.get("sync", {}).get("revision")) or None
    spec_source = application.get("spec", {}).get("source", {}) if isinstance(application.get("spec"), dict) else {}
    target = _text(spec_source.get("targetRevision")) or None
    observed = _parse_time(status.get("reconciledAt") or status.get("observedAt"))
    links = _links(argocd_url, name, spec_source.get("repoURL"), revision)

    if observed is None:
        unknowns.append("Argo CD did not report when the application was last reconciled")
        evidence_status: Literal["observed", "stale"] = "observed"
    elif now - observed > stale_after:
        evidence_status = "stale"
        unknowns.append(f"The Argo CD observation is older than {int(stale_after.total_seconds() // 60)} minutes")
    else:
        evidence_status = "observed"
    evidence.append({
        "kind": "argocd_application", "status": evidence_status,
        "observed_at": observed.isoformat() if observed else None,
        "detail": f"sync={sync or 'unknown'}, health={health or 'unknown'}, revision={revision or 'unknown'}",
        "links": links,
    })

    resources = status.get("resources") if isinstance(status.get("resources"), list) else []
    nodes = tree.get("nodes") if isinstance(tree, dict) and isinstance(tree.get("nodes"), list) else None
    if nodes is None:
        unknowns.append("The Argo CD resource tree was not collected, so pod-level health is unknown")
    unhealthy: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in [*resources, *(nodes or [])]:
        if not (isinstance(item, dict) and isinstance(item.get("health"), dict)
                and item["health"].get("status") in ("Degraded", "Missing")):
            continue
        key = (_text(item.get("kind")), _text(item.get("name")))
        if key not in seen:
            seen.add(key)
            unhealthy.append(item)
    degraded_resources = any(item["health"].get("status") == "Degraded" for item in unhealthy)
    if degraded_resources and health not in ("Degraded", "Missing"):
        evidence.append({
            "kind": "argocd_health_summary", "status": "observed", "observed_at": observed.isoformat() if observed else None,
            "detail": f"Argo CD reports application health {health or 'unknown'}, but {len(unhealthy)} resource(s) are unhealthy",
            "links": links[:1],
        })

    for item in unhealthy[:5]:
        message = _text(item["health"].get("message"))
        evidence.append({
            "kind": "argocd_resource", "status": "observed", "observed_at": observed.isoformat() if observed else None,
            "detail": f"{_text(item.get('kind'))}/{_text(item.get('name'))} is {item['health'].get('status')}"
                      + (f": {message}" if message else ""),
            "links": links[:1],
        })
        if any(token in message.lower() for token in PULL_FAILURES):
            possible_cause("image_pull_failure", "The image may be unresolvable, unauthorized or misnamed",
                           f"Argo CD resource health message on {_text(item.get('kind'))}/{_text(item.get('name'))}")
            action("inspect_image_reference", "Inspect the workload's image reference and the pull credentials")

    images = status.get("summary", {}).get("images") if isinstance(status.get("summary"), dict) else None
    if isinstance(images, list) and images:
        tag_only = [value for value in images if isinstance(value, str) and "@sha256:" not in value]
        if tag_only and (health in ("Degraded", "Missing") or degraded_resources):
            possible_cause("image_referenced_by_tag", "An image is referenced by a mutable tag, not a digest",
                           f"{len(tag_only)} of {len(images)} image reference(s) carry no digest")
            action("inspect_image_reference", "Inspect the workload's image reference and the pull credentials")

    for condition in status.get("conditions", []) if isinstance(status.get("conditions"), list) else []:
        if isinstance(condition, dict) and _text(condition.get("type")).endswith("Error"):
            kind = _text(condition.get("type"))
            evidence.append({"kind": "argocd_condition", "status": "observed",
                             "observed_at": _parse_time(condition.get("lastTransitionTime")) and
                             _parse_time(condition.get("lastTransitionTime")).isoformat(),
                             "detail": f"{kind}: {_text(condition.get('message'))}", "links": links[:1]})
            possible_cause("argocd_reported_error", f"Argo CD reports a {kind}", "status.conditions")
            action("review_argo_conditions", "Review the Argo CD conditions and the application's sync result")

    operation = status.get("operationState") if isinstance(status.get("operationState"), dict) else {}
    if operation.get("phase") in ("Failed", "Error"):
        evidence.append({"kind": "argocd_operation", "status": "observed",
                         "observed_at": _iso(operation.get("finishedAt")),
                         "detail": f"last sync {operation.get('phase')}: {_text(operation.get('message'))}", "links": links[:1]})
        possible_cause("sync_operation_failed", "The last sync operation did not complete",
                       "status.operationState")
        action("review_argo_conditions", "Review the Argo CD conditions and the application's sync result")

    if health == "Missing":
        possible_cause("resources_absent", "Resources were never created, or the destination namespace is missing",
                       "Argo CD health is Missing")
        action("review_argo_conditions", "Review the Argo CD conditions and the application's sync result")

    if sync == "OutOfSync":
        possible_cause("live_state_differs", "The live state differs from the desired state in Git",
                       "Argo CD sync status is OutOfSync")
        action("review_argo_conditions", "Review the Argo CD conditions and the application's sync result")

    if expected_revision:
        if revision and revision != expected_revision:
            confirmed.append({
                "code": "revision_differs_from_approved",
                "summary": "The revision Argo CD compared differs from the approved configuration revision",
                "basis": f"Argo CD revision {revision[:12]} against declared {expected_revision[:12]}",
            })
        elif not revision:
            unknowns.append("Argo CD reported no revision to compare with the approved configuration revision")
    else:
        unknowns.append("No approved configuration revision was supplied to compare with Argo CD")

    if health == "Progressing" and not degraded_resources and evidence_status == "observed":
        action("wait_and_recheck", "Wait and observe again; the application is still progressing")
    if rollback_available and (confirmed or health in ("Degraded", "Missing") or degraded_resources):
        action("review_draft_rollback", "Review a draft rollback to the last approved bundle (it is never applied automatically)")

    incident: Incident = {
        "application": name, "state": "degraded" if degraded_resources else _state(sync, health), "observed_at": observed.isoformat() if observed else None,
        "sync_status": sync, "health_status": health, "revision": revision, "target_revision": target,
        "evidence": evidence, "possible_causes": possible, "confirmed_causes": confirmed,
        "recommended_actions": actions, "unknowns": unknowns, "limitations": list(LIMITATIONS),
    }
    incident["risk"] = assess_incident_risk(incident, environment=environment)
    return incident
