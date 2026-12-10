"""Deterministic full-traceability query over the traceability index.

The chain, in lifecycle order, is:

    Jira reference -> merge request and approval -> source commit -> image digest
    -> approved bundle -> deployment -> runtime observation

Every link carries its evidence, an observation timestamp and exactly one status:

* ``verified``    independently corroborated when it was indexed or observed
* ``claimed``     declared, but not independently verified (for example Jira text
                  references, or a bundle that has no retained approval)
* ``unknown``     no evidence either way; absence of data is never reported as "no"
* ``conflicting`` observations contradict the declaration

Matching uses full commit SHAs and image digests. A tag is only meaningful inside its
repository and is resolved to a digest before anything else is joined. Every linked
record is authorized against the project, image repository and application
allowlists, and ambiguity is reported explicitly instead of being resolved silently.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.agents.query_agent import (
    TRACE_ANCHORS, TRACE_STAGES, QueryError, QueryRequest, QueryResponse, _allowlist, _build_link, _project,
)
from app.metrics import observe_metrics
from app.risk import HISTORY_WINDOW, age_bucket, assess_trace_risk, environment_class, production_applications
from app.risk_history import recent_degraded_count
from app.storage.models import (
    BundleApproval, ReleaseBundle, TraceBuild, TraceDeployment, TraceImage, TraceMergeRequest, TraceMrTicket,
)
from app.traceability import jira_references
from config.settings import Settings

DEFAULT_THROUGH = "runtime"
MAX_BUNDLES_SCANNED = 200
MAX_OTHER_BUNDLES = 5

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_FULL_SHA = re.compile(r"(?<![0-9a-zA-Z])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9a-zA-Z])")
_SHORT_SHA = re.compile(r"(?<![0-9a-zA-Z])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,39}(?![0-9a-zA-Z])")
_MERGE_REQUEST = re.compile(r"(?:\bmr\s*#?\s*|\bmerge\s+request\s*#?\s*|!)(\d{1,9})\b", re.IGNORECASE)


@dataclass
class _Ctx:
    session: Session
    settings: Settings
    source: str
    project: str
    applications: set[str]
    destinations: set[str]
    application: str | None
    destination: str | None


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return str(value)


def _link(name: str, stage: str, status: str, evidence: dict, observed_at: str | None) -> dict:
    return {"link": name, "stage": stage, "required": False, "status": status,
            "evidence": evidence, "observed_at": observed_at}


def _unknown(name: str, stage: str, reason: str | None = None) -> dict:
    return _link(name, stage, "unknown", {"reason": reason} if reason else {}, None)


def _required_stages(anchor: str, through: str) -> list[str]:
    # A Jira-anchored question is about the ticket itself, so the ticket link is required too.
    start = 0 if anchor == "jira_id" else 1
    return list(TRACE_STAGES[start:TRACE_STAGES.index(through) + 1])


def _overall(links: list[dict], anchor: str, through: str) -> dict:
    required = _required_stages(anchor, through)
    statuses: list[str] = []
    blocking: list[dict] = []
    for link in links:
        link["required"] = link["stage"] in required
        if link["required"]:
            statuses.append(link["status"])
            if link["status"] != "verified":
                blocking.append({"link": link["link"], "stage": link["stage"], "status": link["status"]})
    if "conflicting" in statuses:
        status = "conflicting"
    elif statuses and all(value == "verified" for value in statuses):
        status = "verified"
    elif "unknown" in statuses:
        status = "unknown"
    else:
        status = "claimed"
    return {"status": status, "through": through, "required_stages": required, "blocking": blocking}


def _overall_unresolved(anchor: str, through: str) -> dict:
    required = _required_stages(anchor, through)
    return {"status": "unknown", "through": through, "required_stages": required,
            "blocking": [{"link": stage, "stage": stage, "status": "unknown"} for stage in required]}


def _jira_variants(jira_id: str, prefixes: tuple[str, ...]) -> set[str]:
    # The index stores the spelling found in text (GVH1797 or GVH-1797); query both.
    for prefix in prefixes:
        if jira_id.startswith(prefix):
            digits = jira_id[len(prefix):].lstrip("-")
            return {f"{prefix}{digits}", f"{prefix}-{digits}"}
    return {jira_id}


def _jira_prefixes(settings: Settings) -> tuple[str, ...]:
    return tuple(part.strip().upper() for part in settings.traceability_jira_prefixes.split(",") if part.strip())


def _anchor(request: QueryRequest) -> str:
    anchors = [name for name in TRACE_ANCHORS if getattr(request, name) is not None]
    if len(anchors) > 1:
        raise QueryError(422, "Specify exactly one of digest, commit_sha, mr_iid, image_tag or jira_id")
    if anchors:
        anchor = anchors[0]
    elif request.application:
        anchor = "application"
    else:
        raise QueryError(
            422, "Specify one of digest, commit_sha, mr_iid, image_tag, jira_id or an environment (application)"
        )
    if anchor == "image_tag" and not request.image_repository:
        raise QueryError(
            422, "An image tag is only meaningful within its repository; also provide image_repository "
                 "(tags are mutable, the digest is the image identity)",
        )
    return anchor


def detect_slots(settings: Settings, text: str, applications: set[str]) -> tuple[str, ...]:
    """Kinds of identifiers a question contains, as fixed labels; the values never leave the process."""
    found: set[str] = set()
    without_digests = _DIGEST.sub(" ", text)
    if _DIGEST.search(text):
        found.add("DIGEST")
    if _FULL_SHA.search(without_digests):
        found.add("COMMIT_SHA")
    if _MERGE_REQUEST.search(text):
        found.add("MERGE_REQUEST")
    prefixes = _jira_prefixes(settings)
    if prefixes and jira_references(text, prefixes):
        found.add("JIRA")
    if any(re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w./-])", text) for name in applications):
        found.add("APPLICATION")
    return tuple(sorted(found))


def fill_selectors(settings: Settings, request: QueryRequest, applications: set[str]) -> QueryRequest:
    """Extract selectors from a natural-language question deterministically.

    The model never sees these values; only full SHAs, digests, merge request numbers,
    configured Jira references and authorized application names are recognized, and an
    explicit request field always wins over question text.
    """
    text = request.question
    updates: dict[str, Any] = {}

    def single(name: str, found: set, label: str) -> None:
        if getattr(request, name) is not None or not found:
            return
        if len(found) > 1:
            raise QueryError(422, f"The question names more than one {label}; specify exactly one")
        updates[name] = next(iter(found))

    digests = set(_DIGEST.findall(text))
    single("digest", digests, "image digest")
    without_digests = _DIGEST.sub(" ", text)
    single("commit_sha", set(_FULL_SHA.findall(without_digests)), "commit SHA")
    single("mr_iid", {int(value) for value in _MERGE_REQUEST.findall(text)}, "merge request")
    prefixes = _jira_prefixes(settings)
    if prefixes:
        single("jira_id", jira_references(text, prefixes), "Jira reference")
    mentioned = {
        name for name in applications
        if re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w./-])", text)
    }
    single("application", mentioned, "environment")
    if not any(getattr(request, name) is not None or name in updates for name in (*TRACE_ANCHORS, "application")):
        if _SHORT_SHA.search(without_digests):
            raise QueryError(422, "Short commit SHAs are not accepted; provide the full commit SHA")
        raise QueryError(
            422, "Specify a full commit SHA, image digest, merge request number, Jira ID or environment",
        )
    return request.model_copy(update=updates)


def _images(ctx: _Ctx, *conditions) -> list[TraceImage]:
    rows = ctx.session.scalars(
        select(TraceImage).where(
            TraceImage.source == ctx.source, TraceImage.project_path == ctx.project, *conditions,
        ).order_by(TraceImage.job_id.desc())
    ).all()
    unique: dict[tuple[str, str], TraceImage] = {}
    for row in rows:
        if row.image_destination not in ctx.destinations:
            continue
        if ctx.destination and row.image_destination != ctx.destination:
            continue
        # A republished identical artifact is one image: keep its newest publication.
        unique.setdefault((row.image_destination, row.digest), row)
    return list(unique.values())


def _merge_requests(ctx: _Ctx, *conditions) -> list[TraceMergeRequest]:
    return list(ctx.session.scalars(
        select(TraceMergeRequest).where(
            TraceMergeRequest.source == ctx.source, TraceMergeRequest.project_path == ctx.project, *conditions,
        ).order_by(TraceMergeRequest.mr_iid.desc())
    ).all())


def _mr_commits(mr: TraceMergeRequest) -> set[str]:
    return {sha for sha in (mr.squash_commit_sha, mr.merge_commit_sha, mr.source_commit_sha) if sha}


def _resulting_commit(mr: TraceMergeRequest) -> str:
    return mr.squash_commit_sha or mr.merge_commit_sha or mr.source_commit_sha


def _commit_match(commit_sha: str):
    return (
        (TraceMergeRequest.squash_commit_sha == commit_sha)
        | (TraceMergeRequest.merge_commit_sha == commit_sha)
        | (TraceMergeRequest.source_commit_sha == commit_sha)
    )


def _mr_for_image(ctx: _Ctx, image: TraceImage) -> TraceMergeRequest | None:
    if image.merge_request_id is not None:
        mr = ctx.session.get(TraceMergeRequest, image.merge_request_id)
        if mr is not None and mr.source == ctx.source and mr.project_path == ctx.project:
            return mr
        return None
    matches = _merge_requests(ctx, _commit_match(image.commit_sha))
    return matches[0] if len(matches) == 1 else None


def _bundle_envs(ctx: _Ctx, record: ReleaseBundle) -> list[dict]:
    manifest = record.manifest if isinstance(record.manifest, dict) else {}
    if manifest.get("project") != ctx.project:
        return []
    environments = [
        env for env in manifest.get("environments") or []
        if isinstance(env, dict) and env.get("application") in ctx.applications
    ]
    if ctx.application:
        environments = [env for env in environments if env.get("application") == ctx.application]
    return environments


def _env_digests(environments: list[dict]) -> set[str]:
    return {
        image.get("digest") for env in environments for image in env.get("images") or []
        if isinstance(image, dict) and isinstance(image.get("digest"), str)
    }


def _roots(ctx: _Ctx, request: QueryRequest, anchor: str) -> list[dict]:
    def from_images(images: list[TraceImage]) -> list[dict]:
        return [{"image": image, "mr": _mr_for_image(ctx, image), "bundle": None} for image in images]

    if anchor == "digest":
        return from_images(_images(ctx, TraceImage.digest == request.digest))
    if anchor == "image_tag":
        return from_images(_images(ctx, TraceImage.image_tag == request.image_tag))
    if anchor == "commit_sha":
        images = _images(ctx, TraceImage.commit_sha == request.commit_sha)
        if images:
            return from_images(images)
        return [{"image": None, "mr": mr, "bundle": None}
                for mr in _merge_requests(ctx, _commit_match(request.commit_sha))]
    if anchor in {"mr_iid", "jira_id"}:
        if anchor == "mr_iid":
            merge_requests = _merge_requests(ctx, TraceMergeRequest.mr_iid == request.mr_iid)
        else:
            variants = _jira_variants(_normalized_jira(ctx.settings, request), _jira_prefixes(ctx.settings))
            tickets = select(TraceMrTicket.merge_request_id).where(TraceMrTicket.jira_id.in_(variants))
            merge_requests = _merge_requests(ctx, TraceMergeRequest.id.in_(tickets))
        roots: list[dict] = []
        for mr in merge_requests:
            images = _images(ctx, (TraceImage.merge_request_id == mr.id) | TraceImage.commit_sha.in_(_mr_commits(mr)))
            roots.extend({"image": image, "mr": mr, "bundle": None} for image in images)
            if not images:
                roots.append({"image": None, "mr": mr, "bundle": None})
        return roots
    deployments = ctx.session.scalars(
        select(TraceDeployment).where(
            TraceDeployment.source == ctx.source, TraceDeployment.application == ctx.application,
            TraceDeployment.bundle_fingerprint.is_not(None),
        ).order_by(TraceDeployment.id.desc()).limit(50)
    ).all()
    for deployment in deployments:
        record = ctx.session.get(ReleaseBundle, deployment.bundle_fingerprint)
        environments = _bundle_envs(ctx, record) if record else []
        if not environments:
            continue
        digests = _env_digests(environments)
        images = _images(ctx, TraceImage.digest.in_(digests)) if digests else []
        if images:
            return [{"image": image, "mr": _mr_for_image(ctx, image), "bundle": record} for image in images]
        return [{"image": None, "mr": None, "bundle": record}]
    return []


def _normalized_jira(settings: Settings, request: QueryRequest) -> str:
    prefixes = _jira_prefixes(settings)
    if not prefixes:
        raise QueryError(503, "Jira prefixes are not configured for traceability")
    found = jira_references(request.jira_id or "", prefixes)
    if len(found) != 1:
        raise QueryError(422, "Specify exactly one configured Jira reference")
    return next(iter(found))


def _candidate(root: dict) -> dict:
    image, mr = root["image"], root["mr"]
    candidate: dict[str, Any] = {}
    if image is not None:
        candidate.update(
            digest=image.digest, image=image.image_destination, image_tag=image.image_tag,
            commit_sha=image.commit_sha, observed_at=_stamp(image.observed_at),
        )
    if mr is not None:
        candidate.update(mr_iid=mr.mr_iid)
        candidate.setdefault("commit_sha", _resulting_commit(mr))
        candidate.setdefault("observed_at", _stamp(mr.observed_at))
    return candidate


def _chain(ctx: _Ctx, request: QueryRequest, anchor: str, root: dict) -> tuple[list[dict], set[str], list[dict]]:
    """Build the links for one resolved root; returns (links, evidence URLs, environment candidates)."""
    settings, session = ctx.settings, ctx.session
    image, mr = root["image"], root["mr"]
    base = f"{ctx.source}/{quote(ctx.project, safe='/')}"
    links: list[dict] = []
    urls: set[str] = set()

    if mr is not None:
        tickets = session.execute(select(TraceMrTicket.jira_id, TraceMrTicket.location).where(
            TraceMrTicket.merge_request_id == mr.id).order_by(TraceMrTicket.id)).all()
        if tickets:
            evidence = {"references": [{"jira_id": jira_id, "location": location} for jira_id, location in tickets]}
            if anchor == "jira_id":
                evidence["queried"] = _normalized_jira(settings, request)
            links.append(_link("jira_tickets", "jira", "claimed", evidence, _stamp(mr.observed_at)))
        else:
            links.append(_unknown("jira_tickets", "jira", "no ticket reference is indexed for this merge request"))
        links.append(_link("merge_request", "merge_request", "verified", {
            "mr_iid": mr.mr_iid, "merged_at": mr.merged_at, "source_commit": mr.source_commit_sha,
            "merge_commit": mr.merge_commit_sha, "squash_commit": mr.squash_commit_sha,
            "resulting_commit": _resulting_commit(mr),
        }, _stamp(mr.observed_at)))
        approval_evidence = {"approval_status": mr.approval_status, "approvers": mr.approvers}
        if mr.approval_status == "approved":
            links.append(_link("merge_approval", "merge_request", "verified", approval_evidence,
                               _stamp(mr.observed_at)))
        else:
            # none_recorded and unknown both mean evidence is missing, never "not approved".
            links.append(_link("merge_approval", "merge_request", "unknown", approval_evidence,
                               _stamp(mr.observed_at)))
        urls.add(f"{base}/-/merge_requests/{mr.mr_iid}")
    else:
        links.append(_unknown("jira_tickets", "jira", "no indexed merge request is linked"))
        links.append(_unknown("merge_request", "merge_request", "no indexed merge request is linked"))
        links.append(_unknown("merge_approval", "merge_request", "no indexed merge request is linked"))

    commit_sha = image.commit_sha if image is not None else _resulting_commit(mr)
    commit_status = "verified"
    commit_evidence: dict[str, Any] = {"commit_sha": commit_sha, "project": ctx.project}
    if image is not None:
        commit_evidence["ref"] = image.ref
    if image is not None and mr is not None and image.commit_sha not in _mr_commits(mr):
        commit_status = "conflicting"
        commit_evidence["merge_request_commits"] = sorted(_mr_commits(mr))
    links.append(_link("source_commit", "source_commit", commit_status, commit_evidence,
                       _stamp((image or mr).observed_at)))
    urls.add(f"{base}/-/commit/{commit_sha}")

    if image is not None:
        links.append(_link("image_publication", "image", "verified", {
            "image": f"{image.image_destination}@{image.digest}", "image_tag": image.image_tag,
            "gitlab_job_id": image.job_id, "github_repository": image.github_repository,
            "github_run_id": image.github_run_id, "github_run_attempt": image.github_run_attempt,
            "artifacts_expire_at": image.artifacts_expire_at,
        }, _stamp(image.observed_at)))
        urls.add(_build_link(settings, ctx.project, image.job_id))
        urls.add(f"https://github.com/{quote(image.github_repository, safe='/')}"
                 f"/actions/runs/{image.github_run_id}/attempts/{image.github_run_attempt}")
    else:
        links.append(_unknown("image_publication", "image", "no indexed image publication matches"))

    build = session.scalar(select(TraceBuild).where(
        TraceBuild.source == ctx.source, TraceBuild.project_path == ctx.project, TraceBuild.commit_sha == commit_sha,
    ).order_by(TraceBuild.job_id.desc()))
    if build is not None:
        links.append(_link("chart_build", "context", "verified", {
            "chart_name": build.chart_name, "chart_version": build.chart_version, "chart_digest": build.digest,
            "gitlab_job_id": build.job_id, "artifacts_expire_at": build.artifacts_expire_at,
        }, _stamp(build.observed_at)))
        urls.add(_build_link(settings, ctx.project, build.job_id))
    else:
        links.append(_unknown("chart_build", "context", "no indexed chart build for this commit"))

    candidates: list[tuple[ReleaseBundle, list[dict]]] = []
    if root["bundle"] is not None:
        candidates = [(root["bundle"], _bundle_envs(ctx, root["bundle"]))]
    elif image is not None:
        for record in session.scalars(
            select(ReleaseBundle).order_by(ReleaseBundle.created_at.desc()).limit(MAX_BUNDLES_SCANNED)
        ):
            envs = _bundle_envs(ctx, record)
            if envs and image.digest in _env_digests(envs):
                candidates.append((record, envs))
    fingerprint = None
    environments: list[dict] = []
    if candidates:
        approvals = {record.fingerprint: session.get(BundleApproval, record.fingerprint) for record, _ in candidates}
        record, environments = next(
            ((rec, envs) for rec, envs in candidates if approvals[rec.fingerprint]), candidates[0],
        )
        approval = approvals[record.fingerprint]
        fingerprint = record.fingerprint
        evidence = {"fingerprint": fingerprint, "created_by": record.created_by,
                    "environments": sorted(env["application"] for env in environments)}
        others = [rec.fingerprint for rec, _ in candidates if rec.fingerprint != fingerprint]
        if others:
            evidence["other_fingerprints"] = others[:MAX_OTHER_BUNDLES]
        if approval:
            evidence.update(approval_request_id=approval.request_id, approved_by=approval.actor,
                            approved_at=_stamp(approval.approved_at))
        status = "verified" if approval else "claimed"
        manifest = record.manifest if isinstance(record.manifest, dict) else {}
        for reference in manifest.get("image_builds") or []:
            if (image is not None and isinstance(reference, dict) and reference.get("digest") == image.digest
                    and reference.get("commit_sha") != image.commit_sha):
                status = "conflicting"
                evidence["reference_commit_sha"] = reference.get("commit_sha")
        links.append(_link("bundle", "bundle", status, evidence, _stamp(record.created_at)))
    else:
        links.append(_unknown("bundle", "bundle", "no authorized bundle contains this image digest"))

    deployments: dict[str, TraceDeployment] = {}
    if fingerprint:
        authorized = [env["application"] for env in environments]
        for row in session.scalars(select(TraceDeployment).where(
            TraceDeployment.source == ctx.source, TraceDeployment.bundle_fingerprint == fingerprint,
            TraceDeployment.application.in_(authorized),
        ).order_by(TraceDeployment.id.desc())):
            deployments.setdefault(row.application, row)
    if len(deployments) > 1:
        reason = "the bundle is deployed to several environments; specify application"
        links.append(_unknown("deployment", "deployment", reason))
        links.append(_unknown("runtime", "runtime", reason))
        environment_candidates = [
            {"application": name, "observed_at": _stamp(row.observed_at)} for name, row in sorted(deployments.items())
        ]
        return links, urls, environment_candidates
    deployment = next(iter(deployments.values()), None)
    if deployment is None:
        links.append(_unknown("deployment", "deployment",
                              "no authorized deployment observation references this bundle" if fingerprint
                              else "no approved bundle to deploy"))
        links.append(_unknown("runtime", "runtime", "no deployment observation to attach a runtime check to"))
        return links, urls, []
    if deployment.config_revision_match == "mismatch" or (
        image is not None and deployment.declared_image_digests
        and image.digest not in deployment.declared_image_digests
    ):
        deployment_status = "conflicting"
    elif deployment.bundle_status == "approved" and deployment.config_revision_match == "match":
        deployment_status = "verified"
    else:
        deployment_status = "claimed"
    links.append(_link("deployment", "deployment", deployment_status, {
        "application": deployment.application, "bundle_fingerprint": deployment.bundle_fingerprint,
        "sync_status": deployment.sync_status, "health_status": deployment.health_status,
        "comparison_revision": deployment.comparison_revision,
        "declared_config_revision": deployment.declared_config_revision,
        "config_revision_match": deployment.config_revision_match, "bundle_status": deployment.bundle_status,
    }, _stamp(deployment.observed_at)))
    runtime_status = {"match": "verified", "mismatch": "conflicting"}.get(deployment.runtime_image_match or "", "unknown")
    links.append(_link("runtime", "runtime", runtime_status, {
        "runtime_image_match": deployment.runtime_image_match, "runtime_images": deployment.runtime_images,
    }, _stamp(deployment.observed_at)))
    return links, urls, []


def _risk_inputs(session: Session, settings: Settings, source: str, links: list[dict]) -> dict[str, Any]:
    """Change profile of the merge request and, for the deployment the chain reached, environment class,
    evidence age, recent outcomes and recent incidents."""
    inputs: dict[str, Any] = {}
    merge_request = next((link for link in links if link["link"] == "merge_request" and link["status"] != "unknown"), None)
    mr_iid = (merge_request or {}).get("evidence", {}).get("mr_iid")
    if isinstance(mr_iid, int):
        record = session.scalar(select(TraceMergeRequest).where(
            TraceMergeRequest.source == source, TraceMergeRequest.mr_iid == mr_iid,
            TraceMergeRequest.project_path == settings.gitlab_poll_project,
        ))
        if record is not None and record.change_profile:
            inputs["change"] = record.change_profile
    deployment = next((link for link in links if link["link"] == "deployment" and link["status"] != "unknown"), None)
    application = (deployment or {}).get("evidence", {}).get("application")
    if not application:
        return inputs
    observed = deployment.get("observed_at")
    history = list(session.scalars(
        select(TraceDeployment.health_status)
        .where(TraceDeployment.source == source, TraceDeployment.application == application)
        .order_by(TraceDeployment.id.desc()).limit(HISTORY_WINDOW)
    ))
    return {
        **inputs,
        "environment": environment_class(application, production_applications(settings)),
        "age": age_bucket(datetime.fromisoformat(observed)) if observed else None,
        "history": history,
        "degraded_recently": recent_degraded_count(session, application),
        "metrics": observe_metrics(settings, application),
    }


def trace_query(settings: Settings, request: QueryRequest, projects: set[str], applications: set[str],
                factory: sessionmaker[Session]) -> QueryResponse:
    project = _project(request, projects)
    if project != settings.gitlab_poll_project:
        raise QueryError(422, "Project is not configured for traceability indexing")
    if request.application and request.application not in applications:
        raise QueryError(403, "Application is not authorized")
    repositories = _allowlist(settings.bundle_image_repositories)
    if settings.traceability_image_repository:
        repositories.add(settings.traceability_image_repository)
    if request.image_repository and request.image_repository not in repositories:
        raise QueryError(403, "Image repository is not authorized")
    host = urlsplit(settings.harbor_url).hostname
    if not host:
        raise QueryError(503, "Harbor is not configured for traceability queries")
    anchor = _anchor(request)
    if anchor == "jira_id":
        _normalized_jira(settings, request)
    through = request.through or DEFAULT_THROUGH
    destinations = {f"{host}/{repository}" for repository in repositories}
    source = settings.gitlab_url.rstrip("/")
    value = request.application if anchor == "application" else getattr(request, anchor)
    filters = {"application": request.application, "image_repository": request.image_repository,
               "through": through}
    result: dict[str, Any] = {
        "project": project, "anchor": {"field": anchor, "value": value}, "filters": filters,
        "outcome": "resolved", "overall": {}, "links": [], "candidates": [],
    }
    evidence_urls: set[str] = set()
    risk_inputs: dict[str, Any] = {}
    with factory() as session:
        ctx = _Ctx(
            session=session, settings=settings, source=source, project=project, applications=applications,
            destinations=destinations, application=request.application,
            destination=f"{host}/{request.image_repository}" if request.image_repository else None,
        )
        roots = _roots(ctx, request, anchor)
        if not roots:
            result.update(outcome="not_found", overall=_overall_unresolved(anchor, through))
        elif len(roots) > 1:
            result.update(outcome="ambiguous", overall=_overall_unresolved(anchor, through),
                          candidates=[_candidate(root) for root in roots])
        else:
            links, evidence_urls, environments = _chain(ctx, request, anchor, roots[0])
            result.update(links=links, overall=_overall(links, anchor, through))
            risk_inputs = _risk_inputs(session, settings, ctx.source, links)
            if environments:
                result.update(outcome="ambiguous", candidates=environments)
    result["risk"] = assess_trace_risk(result["links"], **risk_inputs)
    return QueryResponse(
        intent="full_traceability", observed_at=datetime.now(timezone.utc), result=result,
        evidence=sorted(evidence_urls),
        limitations=[
            "Statuses reflect index observations at their recorded times: verified means independently corroborated, claimed means declared but not independently verified, unknown means no evidence either way, conflicting means observations contradict the declaration.",
            "The overall status is verified only when every link required up to the requested stage is verified; unknown or missing data is never reported as verified or as a negative answer.",
            "Jira references are text matches; verifying the ticket itself requires a Jira integration.",
            "Image tags are commit-derived and mutable; the digest is the image identity. Version tags such as v1.4.2 are not published or indexed.",
            "Runtime evidence is a point-in-time read-only observation; unknown does not prove the image was not running.",
            "Expired job artifacts prevent later re-verification even though indexed facts remain.",
        ],
    )
