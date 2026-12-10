"""Advisory pre-promotion check for a release bundle.

Before an approver signs a bundle, show what the rubric says about the change it carries and the
environments it targets: the merge request and image evidence, the size and areas of the change, the
environment class, that environment's recent deployments and recent incidents. It reuses the trace and
the risk rubric, so there is one definition of risk. It is shown beside the approval control and never
blocks, approves or triggers anything: approval stays an explicit human act.
"""

from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.agents.query_agent import QueryError, QueryRequest, _allowlist
from app.release_bundles import read_bundle
from app.risk import NOTE
from config.settings import Settings

ORDER = {"low": 0, "unknown": 1, "medium": 2, "high": 3}
STAGE_THROUGH = "image"  # what the change itself established; the bundle's own approval is what is being decided
MAX_CHECKS = 40


class PrecheckItem(BaseModel):
    application: str
    image_digest: str
    mr_iid: int | None
    status: str
    overall: str | None
    risk: dict | None
    reason: str | None


class PrecheckView(BaseModel):
    fingerprint: str
    approval: str
    level: str
    items: list[PrecheckItem]
    observed_at: datetime
    limitations: list[str]


def _item(settings: Settings, factory: sessionmaker[Session], project: str, application: str, build,
          mr_iid: int | None) -> PrecheckItem:
    from app.agents.trace_query import trace_query
    base = {"application": application, "image_digest": build.digest, "mr_iid": mr_iid}
    request = QueryRequest(question="Pre-promotion check", intent="full_traceability", digest=build.digest,
                           application=application, project=project, through=STAGE_THROUGH)
    try:
        response = trace_query(settings, request, _allowlist(settings.query_projects),
                               _allowlist(settings.query_applications), factory)
    except QueryError as exc:
        return PrecheckItem(**base, status="unavailable", overall=None, risk=None, reason=exc.message)
    result = response.result
    if result["outcome"] != "resolved":
        return PrecheckItem(**base, status="unavailable", overall=None, risk=None,
                            reason=f"The image digest could not be resolved to one change ({result['outcome']})")
    return PrecheckItem(**base, status="assessed", overall=result["overall"]["status"], risk=result["risk"], reason=None)


def precheck_bundle(factory: sessionmaker[Session], settings: Settings, fingerprint: str) -> PrecheckView:
    bundle = read_bundle(factory, settings, fingerprint)
    manifest = bundle.manifest
    items: list[PrecheckItem] = []
    for environment in manifest.environments:
        if not manifest.image_builds:
            items.append(PrecheckItem(
                application=environment.application, image_digest="", mr_iid=None, status="unavailable",
                overall=None, risk=None,
                reason="The bundle references no indexed image build, so the change itself cannot be assessed"))
        for build in manifest.image_builds:
            if len(items) >= MAX_CHECKS:
                break
            items.append(_item(settings, factory, manifest.project, environment.application, build,
                               build.merge_request_iid))
    levels = [item.risk["level"] if item.risk else "unknown" for item in items]
    level = max(levels, key=lambda value: ORDER[value], default="unknown")
    return PrecheckView(
        fingerprint=fingerprint, approval="approved" if bundle.approval else "pending", level=level, items=items,
        observed_at=datetime.now(timezone.utc),
        limitations=[
            NOTE,
            "The check covers the change the bundle carries and the target environment's recorded history; it "
            "does not inspect the rendered manifests or any runtime metrics.",
            "An environment outside the query allowlist, or an image that is not indexed, is reported as "
            "unavailable, never as low risk.",
        ],
    )
