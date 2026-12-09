"""Read-only deployment triage service shared by the worker, the poll loop and the query agent."""

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.agents.triage_agent import Incident, build_incident
from app.mcp.client import ReadOnlyMCPClient
from app.risk import environment_class, production_applications
from app.storage.models import AuditEvent, BundleApproval, ReleaseBundle
from app.tools.argocd_client import ArgoCDClient
from app.traceability import SHA
from config.settings import Settings


def triage_applications(settings: Settings) -> set[str]:
    """Applications eligible for triage: the same allowlist the query agent uses."""
    return {name.strip() for name in settings.query_applications.split(",") if name.strip()}


def approved_revision(session: Session, application: str) -> str | None:
    """Configuration revision of the newest approved bundle for the application, if any."""
    rows = session.execute(
        select(ReleaseBundle).join(BundleApproval, BundleApproval.bundle_fingerprint == ReleaseBundle.fingerprint)
        .order_by(ReleaseBundle.created_at.desc()).limit(50)
    ).scalars()
    for bundle in rows:
        manifest = bundle.manifest if isinstance(bundle.manifest, dict) else {}
        for environment in manifest.get("environments") or []:
            if isinstance(environment, dict) and environment.get("application") == application:
                revision = environment.get("config_revision")
                if isinstance(revision, str) and SHA.fullmatch(revision):
                    return revision
    return None


def observe_application(settings: Settings, application: str) -> tuple[dict | None, dict | None, str | None]:
    """Read one application and its resource tree with the read-only credential.

    HTTP failures never raise: a failed application read is returned as an error code, and a missing
    tree (MCP mode has no tree tool, or the read failed) is None so the incident reports it as unknown.
    """
    try:
        if settings.mcp_mode == "mcp":
            return ReadOnlyMCPClient(settings).application(application), None, None
        argocd = ArgoCDClient(settings.argocd_url, settings.argocd_token, settings.argocd_ca_cert_file)
        try:
            observed = argocd.application(application)
            try:
                tree = argocd.resource_tree(application)
            except (httpx.HTTPError, ValueError):
                tree = None
            return observed, tree, None
        finally:
            argocd.close()
    except httpx.HTTPStatusError as exc:
        return None, None, {404: "not_found", 401: "forbidden", 403: "forbidden"}.get(exc.response.status_code, "unreachable")
    except httpx.HTTPError:
        return None, None, "unreachable"


def incident_for(session: Session | None, settings: Settings, application: str) -> Incident:
    observed, tree, error = observe_application(settings, application)
    revision = approved_revision(session, application) if session is not None else None
    return build_incident(
        application, observed, argocd_url=settings.argocd_url, fetch_error=error, tree=tree,
        expected_revision=revision, rollback_available=revision is not None,
        environment=environment_class(application, production_applications(settings)),
    )

def triage_application(session: Session, settings: Settings, application: str) -> dict:
    """Observe one allowlisted application and describe its health as an incident."""
    if application not in triage_applications(settings):
        return {"status": "ignored", "reason": "Application is not allowlisted for triage"}
    return {"status": "triaged", "incident": incident_for(session, settings, application)}


def incident_signature(incident: Incident) -> list:
    """Stable summary used to record a polled incident only when something meaningful changed."""
    return [
        incident["state"], incident["sync_status"], incident["health_status"], incident["revision"],
        sorted(item["code"] for item in incident["possible_causes"]),
        sorted(item["code"] for item in incident["confirmed_causes"]),
        sorted(incident["unknowns"]),
    ]


def poll_triage(factory: sessionmaker[Session], settings: Settings) -> int:
    """Triage every allowlisted application and audit only the ones whose incident changed."""
    recorded = 0
    for application in sorted(triage_applications(settings)):
        with factory.begin() as session:
            incident = incident_for(session, settings, application)
            previous = session.scalars(
                select(AuditEvent).where(AuditEvent.kind == "triage", AuditEvent.reference == application)
                .order_by(AuditEvent.id.desc()).limit(1)
            ).first()
            if previous is not None and incident_signature(previous.details["incident"]) == incident_signature(incident):
                continue
            session.add(AuditEvent(kind="triage", reference=application,
                                   details={"status": "triaged", "incident": incident}))
            recorded += 1
    return recorded
