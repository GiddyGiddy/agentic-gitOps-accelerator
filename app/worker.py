import argparse
import logging
import time
from pathlib import Path

import yaml
from langgraph.checkpoint.postgres import PostgresSaver
from langsmith import tracing_context
from sqlalchemy import select, text
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.agents.reconciliation_agent import application_is_healthy, parse_deploy_csv
from app.agents.routing_agent import routing_findings
from app.deployment_evidence import evaluate_deployment_claims, fetch_deployment_evidence
from app.llm.advisory import generate_advisory
from app.llm.models import AdvisoryInput, FindingCategory
from app.mcp.client import ReadOnlyMCPClient
from app.storage.db import create_database
from app.storage.models import (
    Approval, AuditEvent, InboxEvent, OutboxAction, Release, TraceDeployment, TraceTag, utcnow,
)
from app.supervisor.graph import build_graph
from app.supervisor.guardrails import PolicyViolation, require_approver
from app.tools.argocd_client import ArgoCDClient
from app.tools.gitlab_client import GitLabClient, IncompleteDiffError
from app.traceability import SHA, build_job_names, image_job_names, index_build, index_image_publication, index_merge_request
from app.triage import poll_triage, triage_application
from config.settings import Settings, get_settings

logger = logging.getLogger(__name__)


def handle_event(session: Session, item: InboxEvent, settings: Settings) -> dict:
    kind, payload = item.kind, item.payload
    result: dict = {"status": "recorded"}
    reference = kind
    if kind == "tag":
        ref = payload["ref"]
        version = ref.split("/", 3)[-1]
        project_id = int(payload["project_id"])
        reference = version
        if settings.traceability_enabled:
            sha = payload.get("checkout_sha")
            if not isinstance(sha, str) or not SHA.fullmatch(sha):
                raise ValueError("Tag event lacks a valid commit SHA")
            session.add(TraceTag(source=settings.gitlab_url.rstrip("/"), project_id=project_id,
                                 event_id=item.id, name=ref.removeprefix("refs/tags/"), commit_sha=sha))
        if ref.startswith("refs/tags/HOT/"):
            result = {"status": "hotfix_tag_observed", "tag": version}
        else:
            release = session.get(Release, version)
            if release and release.project_id != project_id:
                raise PolicyViolation("Release version already belongs to another project")
            if not release:
                session.add(Release(version=version, project_id=project_id))
            result = {"status": "release_recorded", "release": version}
    elif kind == "build":
        build = index_build(session, settings, int(payload["project_id"]), int(payload["job_id"]))
        reference = f"{build.project_id}:{build.job_id}"
        result = {"status": "build_indexed", "chart_version": build.chart_version, "digest": build.digest}
    elif kind == "merge_request":
        attrs = payload["object_attributes"]
        project_id, iid = int(payload["project"]["id"]), int(attrs["iid"])
        reference = f"{project_id}!{iid}"
        changes: list[dict] | None
        try:
            if settings.mcp_mode == "mcp":
                changes = ReadOnlyMCPClient(settings).changes(project_id, iid)
            else:
                client = GitLabClient(settings.gitlab_url, settings.gitlab_token, False)
                try:
                    changes = client.changes(project_id, iid)
                finally:
                    client.close()
        except IncompleteDiffError:
            # Routing needs the whole diff, but merge request traceability does not.
            changes = None
        if changes is None:
            findings = []
            violations = []
            result = {"status": "routing_incomplete", "violations": [],
                      "reason": "GitLab returned an incomplete diff, so routing was not evaluated"}
        else:
            rules = yaml.safe_load((Path(settings.config_dir) / "rules_catalog.yaml").read_text())
            findings = routing_findings(attrs["target_branch"], changes, rules)
            violations = [finding.message for finding in findings]
            if violations and settings.write_enabled:
                session.add(OutboxAction(
                    event_id=item.id, action_key="mr-comment", kind="gitlab_comment",
                    payload={"project_id": project_id, "iid": iid,
                             "body": "GitOps routing violations:\n" + "\n".join(violations)},
                ))
            result = {"status": "evaluated", "violations": violations}
        if settings.traceability_enabled:
            record, trace_status = index_merge_request(session, settings, item.id, project_id, iid)
            trace: dict = {"status": trace_status}
            if record is not None:
                trace["resulting_commit"] = (
                    record.squash_commit_sha or record.merge_commit_sha or record.source_commit_sha
                )
                trace["approval"] = record.approval_status
            result["merge_request_trace"] = trace
        if settings.llm_enabled and findings:
            categories = tuple(FindingCategory(value) for value in sorted({finding.category for finding in findings}))
            result["advisory"] = generate_advisory(settings, AdvisoryInput(task="routing", categories=categories))
    elif kind == "job":
        name = payload.get("build_name", "")
        if settings.traceability_enabled and name in build_job_names(settings) and payload.get("build_status") == "success":
            build = index_build(session, settings, int(payload["project_id"]), int(payload["build_id"]))
            reference = f"{build.project_id}:{build.job_id}"
            result = {"status": "build_indexed", "chart_version": build.chart_version, "digest": build.digest}
        elif settings.traceability_enabled and name in image_job_names(settings) and payload.get("build_status") == "success":
            image = index_image_publication(session, settings, int(payload["project_id"]), int(payload["build_id"]))
            reference = f"{image.project_id}:{image.job_id}"
            result = {"status": "image_indexed", "image_tag": image.image_tag, "digest": image.digest,
                      "commit_sha": image.commit_sha, "merge_request_id": image.merge_request_id}
        elif name.startswith("deploy_release_") and payload.get("build_status") == "success":
            project_id, job_id = int(payload["project_id"]), int(payload["build_id"])
            reference = f"{project_id}:{job_id}"
            evidence: tuple | None = None
            tree: dict | None = None
            if settings.mcp_mode == "mcp":
                mcp = ReadOnlyMCPClient(settings)
                deployments = parse_deploy_csv(mcp.artifact_file(project_id, job_id, settings.deploy_csv_path))
                applications = [mcp.application(entry.application) for entry in deployments]
            else:
                gitlab = GitLabClient(settings.gitlab_url, settings.gitlab_token, False)
                try:
                    deployments = parse_deploy_csv(
                        gitlab.artifact_file(project_id, job_id, settings.deploy_csv_path)
                    )
                    if settings.traceability_enabled:
                        evidence = fetch_deployment_evidence(
                            gitlab, project_id, job_id, settings.traceability_deploy_evidence_path
                        )
                finally:
                    gitlab.close()
                argocd = ArgoCDClient(
                    settings.argocd_url, settings.argocd_token, settings.argocd_ca_cert_file
                )
                try:
                    applications = [argocd.application(entry.application) for entry in deployments]
                    if evidence is not None and settings.traceability_runtime_images:
                        tree = argocd.resource_tree(evidence[0].application)
                finally:
                    argocd.close()
            checks = [
                {"application": entry.application, "chart_version": entry.chart_version,
                 "repository": entry.repository, "healthy": application_is_healthy(app, entry.chart_version)}
                for entry, app in zip(deployments, applications)
            ]
            claims: dict | None = None
            if evidence is not None:
                if evidence[0].application not in {entry.application for entry in deployments}:
                    raise ValueError("Deployment evidence names an application absent from the deployment CSV")
                claims = evaluate_deployment_claims(
                    session, evidence[0], evidence[1],
                    {entry.application: app for entry, app in zip(deployments, applications)}, tree,
                )
            if settings.traceability_enabled:
                for entry, app in zip(deployments, applications):
                    status = app.get("status", {})
                    sync, health = status.get("sync", {}), status.get("health", {})
                    evidenced = claims if claims and claims["application"] == entry.application else {}
                    session.add(TraceDeployment(
                        source=settings.gitlab_url.rstrip("/"), event_id=item.id, project_id=project_id,
                        job_id=job_id, application=entry.application, chart_version=entry.chart_version,
                        repository=entry.repository, artifact_path=settings.deploy_csv_path, sync_status=sync.get("status"),
                        health_status=health.get("status"), comparison_revision=sync.get("revision"),
                        bundle_fingerprint=evidenced.get("bundle_fingerprint"),
                        declared_config_revision=evidenced.get("declared_config_revision"),
                        declared_chart_digest=evidenced.get("declared_chart_digest"),
                        declared_image_digests=evidenced.get("declared_image_digests"),
                        evidence_sha256=evidenced.get("evidence_sha256"),
                        bundle_status=evidenced.get("bundle_status"),
                        config_revision_match=evidenced.get("config_revision_match"),
                        runtime_images=evidenced.get("runtime_images"),
                        runtime_image_match=evidenced.get("runtime_image_match"),
                    ))
            result = {"status": "reconciled", "deployments": checks,
                      "deployment_evidence": claims if claims else {"status": "absent"}}
            if settings.llm_enabled:
                category = (
                    FindingCategory.RECONCILIATION_HEALTHY if all(check["healthy"] for check in checks)
                    else FindingCategory.RECONCILIATION_UNHEALTHY
                )
                result["advisory"] = generate_advisory(
                    settings, AdvisoryInput(task="reconciliation", categories=(category,))
                )
        else:
            result = {"status": "ignored", "reason": "Not a successful deploy_release job"}
    elif kind == "approval":
        require_approver(payload["actor"], settings.approvers)
        release = session.get(Release, payload["release"])
        if release is None or release.project_id != payload["project_id"]:
            raise PolicyViolation("Unknown release for project")
        waves = yaml.safe_load((Path(settings.config_dir) / "rollout_waves.yaml").read_text())["waves"]
        if not any(wave["name"] == payload["wave"] and wave["approval_required"] for wave in waves):
            raise PolicyViolation("Unknown or non-approvable wave")
        session.add(Approval(
            request_id=payload["request_id"], release=payload["release"],
            wave=payload["wave"], actor=payload["actor"],
        ))
        reference = payload["release"]
        result = {"status": "approval_recorded", "wave": payload["wave"]}
    elif kind == "argocd":
        reference = payload["application"]
        if settings.triage_enabled:
            result = triage_application(session, settings, reference)
    else:
        raise ValueError(f"Unknown event kind: {kind}")
    session.add(AuditEvent(kind=kind, reference=reference, details=result))
    session.flush()
    return result


def process_one(factory: sessionmaker[Session], graph, settings: Settings) -> bool:
    with factory() as session:
        with session.begin():
            earlier = aliased(InboxEvent)
            blocked = select(earlier.id).where(
                earlier.thread_id == InboxEvent.thread_id, earlier.id < InboxEvent.id,
                earlier.status.not_in(("completed", "rejected")),
            ).exists()
            item = session.scalar(
                select(InboxEvent).where(InboxEvent.status == "pending", ~blocked)
                .order_by(InboxEvent.id).with_for_update(skip_locked=True).limit(1)
            )
            if item is None:
                return False
            if session.get_bind().dialect.name == "postgresql":
                acquired = session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:thread, 0))"),
                    {"thread": item.thread_id},
                )
                if not acquired:
                    return False
            item.attempts += 1
            try:
                with session.begin_nested():
                    result = handle_event(session, item, settings)
                    with tracing_context(enabled=False):
                        graph.invoke(
                            {"kind": item.kind, "payload": item.payload,
                             "event_id": item.id, "result": result},
                            {"configurable": {"thread_id": item.thread_id}},
                            durability="sync",
                        )
                item.result = result
                item.status = "completed"
                item.completed_at = utcnow()
                item.error = None
            except Exception as exc:
                logger.exception("Event %s failed; operator retry required", item.id)
                item.status = "failed"
                item.error = f"Processing failed ({type(exc).__name__}); consult worker logs"
            return True


def dispatch_one(factory: sessionmaker[Session], settings: Settings) -> bool:
    if not settings.write_enabled:
        return False
    with factory.begin() as session:
        action = session.scalar(
            select(OutboxAction).where(OutboxAction.status == "pending")
            .order_by(OutboxAction.id).with_for_update(skip_locked=True).limit(1)
        )
        if action is None:
            return False
        action.status = "sending"
        action_id, kind, payload = action.id, action.kind, action.payload
    try:
        if kind != "gitlab_comment":
            raise ValueError(f"Unsupported outbox action: {kind}")
        client = GitLabClient(settings.gitlab_url, settings.gitlab_token, settings.write_enabled)
        try:
            client.comment(payload["project_id"], payload["iid"], payload["body"])
        finally:
            client.close()
    except Exception as exc:
        logger.exception("Outbox action %s has an uncertain outcome; manual reconciliation required", action_id)
        with factory.begin() as session:
            action = session.get(OutboxAction, action_id)
            if action is None:
                raise RuntimeError("Outbox action disappeared") from exc
            action.status = "uncertain"
            action.error = f"Delivery uncertain ({type(exc).__name__}); consult worker logs"
        return True
    with factory.begin() as session:
        action = session.get(OutboxAction, action_id)
        if action is None:
            raise RuntimeError("Outbox action disappeared after delivery")
        action.status = "completed"
    return True


def retry_event(factory: sessionmaker[Session], event_id: int) -> None:
    with factory.begin() as session:
        event = session.scalar(select(InboxEvent).where(InboxEvent.id == event_id).with_for_update())
        if event is None or event.status != "failed":
            raise ValueError("Only failed events may be retried")
        event.status = "pending"
        event.error = None


def reject_event(factory: sessionmaker[Session], event_id: int, reason: str) -> None:
    if not reason.strip():
        raise ValueError("A rejection reason is required")
    with factory.begin() as session:
        event = session.scalar(select(InboxEvent).where(InboxEvent.id == event_id).with_for_update())
        if event is None or event.status != "failed":
            raise ValueError("Only failed events may be rejected")
        event.status = "rejected"
        event.completed_at = utcnow()
        session.add(AuditEvent(kind="event_rejected", reference=str(event_id), details={"reason": reason}))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the durable GitOps event worker")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--retry-event", type=int, help="Requeue one failed event after investigation")
    actions.add_argument("--reject-event", type=int, help="Reject a failed event after investigation")
    parser.add_argument("--reason", help="Audit reason when rejecting an event")
    args = parser.parse_args()
    if args.reject_event is not None and not args.reason:
        parser.error("--reject-event requires --reason")
    if args.reason and args.reject_event is None:
        parser.error("--reason requires --reject-event")
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    engine, factory = create_database(settings.database_url)
    try:
        if engine.dialect.name != "postgresql":
            raise ValueError("The durable worker requires PostgreSQL")
        if args.retry_event is not None:
            retry_event(factory, args.retry_event)
            return
        if args.reject_event is not None:
            reject_event(factory, args.reject_event, args.reason)
            return
        url = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
        next_triage = 0.0
        with PostgresSaver.from_conn_string(url) as saver:
            graph = build_graph(saver)
            while True:
                did_work = process_one(factory, graph, settings)
                dispatched = dispatch_one(factory, settings)
                if settings.triage_enabled and settings.triage_poll_seconds and time.monotonic() >= next_triage:
                    next_triage = time.monotonic() + settings.triage_poll_seconds
                    try:
                        poll_triage(factory, settings)
                    except Exception:
                        logger.exception("Deployment triage poll failed; will retry on the next interval")
                if not did_work and not dispatched:
                    time.sleep(settings.worker_poll_seconds)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
