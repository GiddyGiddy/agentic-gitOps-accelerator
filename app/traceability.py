import argparse
import hashlib
import re
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.diff_profile import incomplete_profile, profile_changes
from app.llm.providers import validate_url
from app.storage.db import create_database
from app.storage.inbox import enqueue
from app.storage.models import TraceBuild, TraceFix, TraceImage, TraceMergeRequest, TraceMrTicket
from app.tools.gitlab_client import GitLabClient, IncompleteDiffError
from app.tools.harbor_client import HarborClient
from config.settings import Settings, get_settings


SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
CHART_VERSION = re.compile(r"\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")
REGISTRY_PATH = re.compile(r"[a-z0-9][a-z0-9.-]*(/[a-z0-9][a-z0-9._-]*)+")
GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class ChartProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=256)
    version: str = Field(min_length=1, max_length=128)
    harbor_project: str = Field(min_length=1, max_length=256)
    harbor_repository: str = Field(min_length=1, max_length=512)
    tag: str = Field(min_length=1, max_length=256)
    digest: str = Field(min_length=1, max_length=71)


class FixProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    commit_sha: str
    patch_paths: list[str] = Field(default_factory=list, max_length=20)


class ImageProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    repository: str = Field(min_length=3, max_length=512)
    digest: str = Field(min_length=71, max_length=71)


class EnvironmentProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    application: str = Field(min_length=1, max_length=200)
    config_project: str = Field(min_length=3, max_length=300)
    config_revision: str = Field(min_length=40, max_length=64)
    images: list[ImageProvenance] = Field(min_length=1, max_length=50)


class BuildProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1, 2]
    commit_sha: str
    chart: ChartProvenance
    fixes: list[FixProvenance] = Field(max_length=50)
    environments: list[EnvironmentProvenance] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def validate_version(self):
        if self.schema_version == 1 and self.environments is not None:
            raise ValueError("Schema version 1 cannot contain environments")
        if self.schema_version == 2 and not self.environments:
            raise ValueError("Schema version 2 requires environments")
        return self


class GitHubRunProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    repository: str = Field(min_length=3, max_length=300)
    run_id: int = Field(gt=0)
    run_attempt: int = Field(gt=0)


class PublishedImageProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(min_length=3, max_length=512)
    destination: str = Field(min_length=3, max_length=512)
    tag: str = Field(min_length=1, max_length=256)
    digest: str = Field(min_length=71, max_length=71)


class ImageProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    commit_sha: str
    github: GitHubRunProvenance
    image: PublishedImageProvenance


def build_job_names(settings: Settings) -> set[str]:
    return {name.strip() for name in settings.traceability_build_jobs.split(",") if name.strip()}


def deploy_job_names(settings: Settings) -> set[str]:
    return {name.strip() for name in settings.traceability_deploy_jobs.split(",") if name.strip()}


def image_job_names(settings: Settings) -> set[str]:
    return {name.strip() for name in settings.traceability_image_jobs.split(",") if name.strip()}


def validate_traceability_settings(settings: Settings) -> tuple[set[str], tuple[str, ...]]:
    jobs = build_job_names(settings)
    deploy_jobs = deploy_job_names(settings)
    prefixes = tuple(part.strip().upper() for part in settings.traceability_jira_prefixes.split(",") if part.strip())
    if (
        not settings.traceability_enabled or not settings.gitlab_poll_project or not jobs
        or not settings.traceability_harbor_project or not settings.traceability_harbor_repository
        or not settings.traceability_manifest_path or not prefixes
        or any(not re.fullmatch(r"[A-Z][A-Z0-9]{1,14}", prefix) for prefix in prefixes)
        or jobs & deploy_jobs or any(not name.startswith("deploy_release_") for name in deploy_jobs)
    ):
        raise ValueError("Traceability is disabled or its provenance settings are incomplete")
    validate_url(settings.gitlab_url, azure=False)
    validate_url(settings.harbor_url, azure=False)
    directory = settings.traceability_patch_directory
    if not directory or directory.startswith("/") or any(part in ("", ".", "..") for part in directory.split("/")):
        raise ValueError("Invalid traceability patch directory")
    return jobs, prefixes


def jira_references(text: str, prefixes: tuple[str, ...]) -> set[str]:
    pattern = r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(prefix) for prefix in prefixes) + r")-?\d{1,10}(?![A-Za-z0-9])"
    return {match.group().upper() for match in re.finditer(pattern, text, re.IGNORECASE)}


def validate_mr_traceability_settings(settings: Settings) -> tuple[str, ...]:
    prefixes = tuple(part.strip().upper() for part in settings.traceability_jira_prefixes.split(",") if part.strip())
    if (
        not settings.traceability_enabled or not settings.gitlab_poll_project or not prefixes
        or any(not re.fullmatch(r"[A-Z][A-Z0-9]{1,14}", prefix) for prefix in prefixes)
    ):
        raise ValueError("Traceability is disabled or its merge request settings are incomplete")
    validate_url(settings.gitlab_url, azure=False)
    return prefixes


def _merged_timestamp(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Merged merge request lacks a merge timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Merge timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat()


def index_merge_request(
    session: Session, settings: Settings, event_id: int, project_id: int, iid: int
) -> tuple[TraceMergeRequest | None, str]:
    """Index a merged MR from the authorized project; returns (record, status).

    Statuses: indexed, not_merged, unauthorized_project. Approval evidence that the
    GitLab instance cannot provide is recorded as unknown, never assumed.
    """
    prefixes = validate_mr_traceability_settings(settings)
    if project_id <= 0 or iid <= 0:
        raise ValueError("Invalid merge request project or IID")
    gitlab = GitLabClient(settings.gitlab_url, settings.gitlab_token)
    try:
        if gitlab.project_id(settings.gitlab_poll_project) != project_id:
            return None, "unauthorized_project"
        mr = gitlab.merge_request(project_id, iid)
        if mr.get("iid") != iid or mr.get("project_id") != project_id:
            raise ValueError("GitLab returned a mismatched merge request")
        if mr.get("state") != "merged":
            return None, "not_merged"
        sha = mr.get("sha")
        source_branch, target_branch = mr.get("source_branch"), mr.get("target_branch")
        title, description = mr.get("title") or "", mr.get("description") or ""
        if (
            not isinstance(sha, str) or not SHA.fullmatch(sha)
            or not isinstance(source_branch, str) or not source_branch or len(source_branch) > 256
            or not isinstance(target_branch, str) or not target_branch or len(target_branch) > 256
            or not isinstance(title, str) or len(title) > 10000
            or not isinstance(description, str) or len(description) > 100000
        ):
            raise ValueError("GitLab returned invalid merge request attributes")
        # A squash or merge commit differs from the MR's own source head; record every SHA.
        merge_sha, squash_sha = mr.get("merge_commit_sha"), mr.get("squash_commit_sha")
        for value in (merge_sha, squash_sha):
            if value is not None and (not isinstance(value, str) or not SHA.fullmatch(value)):
                raise ValueError("GitLab returned an invalid merge or squash commit SHA")
        merged_at = _merged_timestamp(mr.get("merged_at"))
        references: set[tuple[str, str]] = set()
        for text_value, location in ((title, "title"), (description, "description"),
                                     (source_branch, "source_branch")):
            for jira_id in jira_references(text_value, prefixes):
                references.add((jira_id, location))
        for commit in gitlab.merge_request_commits(project_id, iid):
            commit_sha, message = commit.get("id"), commit.get("message")
            if (
                not isinstance(commit_sha, str) or not SHA.fullmatch(commit_sha)
                or not isinstance(message, str) or len(message) > 100000
            ):
                raise ValueError("GitLab returned an invalid merge request commit")
            for jira_id in jira_references(message, prefixes):
                references.add((jira_id, f"commit:{commit_sha}"))
        approvals = gitlab.merge_request_approvals(project_id, iid)
        try:
            profile: dict | None = profile_changes(gitlab.changes(project_id, iid))
        except IncompleteDiffError:
            profile = incomplete_profile()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            # The size is only advisory input; a failed read leaves it unknown and never blocks indexing.
            profile = None
    finally:
        gitlab.close()

    approvers: list[str] | None
    if approvals is None:
        approval_status, approvers = "unknown", None
    else:
        approved_by = approvals.get("approved_by")
        if not isinstance(approved_by, list) or len(approved_by) > 100:
            raise ValueError("GitLab returned invalid approval evidence")
        names = set()
        for entry in approved_by:
            user = entry.get("user") if isinstance(entry, dict) else None
            username = user.get("username") if isinstance(user, dict) else None
            if not isinstance(username, str) or not username or len(username) > 255:
                raise ValueError("GitLab returned invalid approval evidence")
            names.add(username)
        approvers = sorted(names)
        approval_status = "approved" if approvers else "none_recorded"

    values = {
        "project_path": settings.gitlab_poll_project, "mr_iid": iid,
        "source_branch": source_branch, "target_branch": target_branch,
        "source_commit_sha": sha, "merge_commit_sha": merge_sha, "squash_commit_sha": squash_sha,
        "merged_at": merged_at,
    }
    source = settings.gitlab_url.rstrip("/")
    record = session.scalar(select(TraceMergeRequest).where(
        TraceMergeRequest.source == source, TraceMergeRequest.project_id == project_id,
        TraceMergeRequest.mr_iid == iid,
    ))
    if record:
        if any(getattr(record, key) != value for key, value in values.items()):
            raise ValueError("Existing merge request provenance conflicts with the current observation")
        if record.approval_status == "unknown" and approval_status != "unknown":
            record.approval_status = approval_status
            record.approvers = approvers
        if record.change_profile is None and profile is not None:
            record.change_profile = profile
    else:
        record = TraceMergeRequest(source=source, project_id=project_id, event_id=event_id,
                                   approval_status=approval_status, approvers=approvers,
                                   change_profile=profile, **values)
        session.add(record)
        session.flush()
    existing = set(session.execute(select(TraceMrTicket.jira_id, TraceMrTicket.location).where(
        TraceMrTicket.merge_request_id == record.id,
    )).all())
    for jira_id, location in references - existing:
        session.add(TraceMrTicket(merge_request_id=record.id, jira_id=jira_id, location=location))
    session.flush()
    return record, "indexed"


def validate_image_traceability_settings(settings: Settings) -> set[str]:
    jobs = image_job_names(settings)
    if (
        not settings.traceability_enabled or not settings.gitlab_poll_project or not jobs
        or jobs & (build_job_names(settings) | deploy_job_names(settings))
        or not REGISTRY_PATH.fullmatch(settings.traceability_image_repository or "")
        or not GITHUB_REPOSITORY.fullmatch(settings.traceability_github_repository or "")
    ):
        raise ValueError("Traceability is disabled or its image publication settings are incomplete")
    path = settings.traceability_image_provenance_path
    if not path or path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("Invalid image provenance artifact path")
    validate_url(settings.gitlab_url, azure=False)
    validate_url(settings.harbor_url, azure=False)
    return jobs


def _linked_merge_request(session: Session, source: str, project_id: int, commit_sha: str) -> int | None:
    """Resolve the one merged MR whose resulting commit is this build commit, if unambiguous."""
    rows = session.scalars(select(TraceMergeRequest).where(
        TraceMergeRequest.source == source, TraceMergeRequest.project_id == project_id,
        (TraceMergeRequest.squash_commit_sha == commit_sha)
        | (TraceMergeRequest.merge_commit_sha == commit_sha)
        | (TraceMergeRequest.source_commit_sha == commit_sha),
    ).limit(2)).all()
    return rows[0].id if len(rows) == 1 else None


def index_image_publication(session: Session, settings: Settings, project_id: int, job_id: int) -> TraceImage:
    """Index a verified image publication from the publish job's provenance artifact.

    GitHub run metadata is validated for authorization and consistency with the
    GitLab-observed commit; the cryptographic artifact validation happened in the
    publish job. Harbor must resolve the published tag to the claimed digest.
    """
    jobs = validate_image_traceability_settings(settings)
    if project_id <= 0 or job_id <= 0:
        raise ValueError("Invalid image publication project or job ID")
    gitlab = GitLabClient(settings.gitlab_url, settings.gitlab_token)
    try:
        if gitlab.project_id(settings.gitlab_poll_project) != project_id:
            raise ValueError("Image publication project does not match configured project")
        job = gitlab.job(project_id, job_id)
        commit = job.get("commit")
        pipeline = job.get("pipeline")
        ref = job.get("ref")
        if (
            job.get("id") != job_id or job.get("status") != "success" or job.get("name") not in jobs
            or not isinstance(commit, dict) or not isinstance(commit.get("id"), str)
            or not SHA.fullmatch(commit["id"]) or not isinstance(pipeline, dict)
            or type(pipeline.get("id")) is not int or pipeline["id"] <= 0
            or pipeline.get("sha", commit["id"]) != commit["id"]
            or not isinstance(ref, str) or not ref or len(ref) > 256
        ):
            raise ValueError("Image publication job has invalid or unauthorized provenance")
        raw = gitlab.artifact_file(project_id, job_id, settings.traceability_image_provenance_path, max_bytes=65536)
    finally:
        gitlab.close()
    manifest = ImageProvenance.model_validate_json(raw)
    harbor_host = urlsplit(settings.harbor_url).hostname or ""
    image = manifest.image
    if (
        manifest.commit_sha != commit["id"] or not SHA.fullmatch(manifest.commit_sha)
        or manifest.github.repository != settings.traceability_github_repository
        or not REGISTRY_PATH.fullmatch(image.source)
        or image.destination != f"{harbor_host}/{settings.traceability_image_repository}"
        or image.tag != f"git-{manifest.commit_sha[:12]}" or not TAG.fullmatch(image.tag)
        or not DIGEST.fullmatch(image.digest)
    ):
        raise ValueError("Image provenance conflicts with the job or authorized publication target")

    harbor = HarborClient(settings.harbor_url, settings.harbor_username, settings.harbor_password)
    try:
        harbor_project, _, harbor_repository = settings.traceability_image_repository.partition("/")
        artifact = harbor.artifact(harbor_project, harbor_repository, image.tag)
    finally:
        harbor.close()
    if not isinstance(artifact, dict) or artifact.get("digest") != image.digest:
        raise ValueError("Harbor tag does not resolve to the image provenance digest")

    source = settings.gitlab_url.rstrip("/")
    values = {
        "project_path": settings.gitlab_poll_project, "pipeline_id": pipeline["id"],
        "job_name": job["name"], "commit_sha": manifest.commit_sha, "ref": ref,
        "github_repository": manifest.github.repository, "github_run_id": manifest.github.run_id,
        "github_run_attempt": manifest.github.run_attempt, "image_source": image.source,
        "image_destination": image.destination, "image_tag": image.tag, "digest": image.digest,
        "provenance_path": settings.traceability_image_provenance_path,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
    }
    merge_request_id = _linked_merge_request(session, source, project_id, manifest.commit_sha)
    record = session.scalar(select(TraceImage).where(
        TraceImage.source == source, TraceImage.project_id == project_id, TraceImage.job_id == job_id,
    ))
    if record:
        if any(getattr(record, key) != value for key, value in values.items()):
            raise ValueError("Existing image provenance conflicts with the current observation")
        if record.merge_request_id is None and merge_request_id is not None:
            record.merge_request_id = merge_request_id
    else:
        record = TraceImage(source=source, project_id=project_id, job_id=job_id,
                            merge_request_id=merge_request_id, **values)
        session.add(record)
    expiry = job.get("artifacts_expire_at")
    record.artifacts_expire_at = expiry[:64] if isinstance(expiry, str) and expiry else None
    session.flush()
    return record


def index_build(session: Session, settings: Settings, project_id: int, job_id: int) -> TraceBuild:
    jobs, prefixes = validate_traceability_settings(settings)
    if project_id <= 0 or job_id <= 0:
        raise ValueError("Invalid build project or job ID")
    gitlab = GitLabClient(settings.gitlab_url, settings.gitlab_token)
    try:
        if gitlab.project_id(settings.gitlab_poll_project) != project_id:
            raise ValueError("Build project does not match configured project")
        job = gitlab.job(project_id, job_id)
        commit = job.get("commit")
        pipeline = job.get("pipeline")
        ref = job.get("ref")
        if (
            job.get("id") != job_id or job.get("status") != "success" or job.get("name") not in jobs
            or not isinstance(commit, dict) or not isinstance(commit.get("id"), str)
            or not SHA.fullmatch(commit["id"]) or not isinstance(pipeline, dict)
            or type(pipeline.get("id")) is not int or pipeline["id"] <= 0
            or pipeline.get("sha", commit["id"]) != commit["id"]
            or not isinstance(ref, str) or not ref or len(ref) > 256
        ):
            raise ValueError("Build job has invalid or unauthorized provenance")
        raw = gitlab.artifact_file(project_id, job_id, settings.traceability_manifest_path, max_bytes=65536)
        manifest = BuildProvenance.model_validate_json(raw)
        chart = manifest.chart
        if (
            manifest.commit_sha != commit["id"] or not SHA.fullmatch(manifest.commit_sha)
            or not CHART_VERSION.fullmatch(chart.version) or not DIGEST.fullmatch(chart.digest)
            or not TAG.fullmatch(chart.tag)
            or chart.harbor_project != settings.traceability_harbor_project
            or chart.harbor_repository != settings.traceability_harbor_repository
            or sum(len(fix.patch_paths) for fix in manifest.fixes) > 50
        ):
            raise ValueError("Manifest conflicts with job or authorized chart registry")
        references: set[tuple[str, str, str]] = set()
        seen: set[str] = set()
        for fix in manifest.fixes:
            sha = fix.commit_sha
            if not SHA.fullmatch(sha) or sha in seen:
                raise ValueError("Manifest has an invalid or duplicate fix commit")
            seen.add(sha)
            if gitlab.merge_base(project_id, sha, manifest.commit_sha) != sha:
                raise ValueError("A fix commit is not an ancestor of the build commit")
            fix_commit = gitlab.commit(project_id, sha)
            if (
                fix_commit.get("id") != sha or not isinstance(fix_commit.get("message"), str)
                or len(fix_commit["message"]) > 100000
            ):
                raise ValueError("GitLab returned an invalid fix commit")
            for jira_id in jira_references(fix_commit["message"], prefixes):
                references.add((jira_id, sha, ""))
            for path in fix.patch_paths:
                if (
                    not isinstance(path, str) or len(path) > 512
                    or not path.startswith(settings.traceability_patch_directory.rstrip("/") + "/")
                    or any(part in ("", ".", "..") for part in path.split("/"))
                ):
                    raise ValueError("Manifest contains an invalid patch path")
                gitlab.repository_file(project_id, path, manifest.commit_sha)
                for jira_id in jira_references(path, prefixes):
                    references.add((jira_id, sha, path))
    finally:
        gitlab.close()

    harbor = HarborClient(settings.harbor_url, settings.harbor_username, settings.harbor_password)
    try:
        artifact = harbor.artifact(chart.harbor_project, chart.harbor_repository, chart.tag)
    finally:
        harbor.close()
    if not isinstance(artifact, dict) or artifact.get("digest") != chart.digest:
        raise ValueError("Harbor tag does not resolve to the manifest digest")

    values = {
        "project_path": settings.gitlab_poll_project, "pipeline_id": pipeline["id"],
        "job_name": job["name"], "commit_sha": manifest.commit_sha, "ref": ref,
        "chart_name": chart.name, "chart_version": chart.version, "harbor_url": settings.harbor_url.rstrip("/"),
        "harbor_project": chart.harbor_project, "harbor_repository": chart.harbor_repository,
        "harbor_tag": chart.tag, "digest": chart.digest, "manifest_path": settings.traceability_manifest_path,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
    }
    source = settings.gitlab_url.rstrip("/")
    build = session.scalar(select(TraceBuild).where(
        TraceBuild.source == source, TraceBuild.project_id == project_id, TraceBuild.job_id == job_id,
    ))
    if build:
        if any(getattr(build, key) != value for key, value in values.items()):
            raise ValueError("Existing build provenance conflicts with the current observation")
    else:
        build = TraceBuild(source=source, project_id=project_id, job_id=job_id, **values)
        session.add(build)
        session.flush()
    expiry = job.get("artifacts_expire_at")
    build.artifacts_expire_at = expiry[:64] if isinstance(expiry, str) and expiry else None
    existing = set(session.execute(select(TraceFix.jira_id, TraceFix.commit_sha, TraceFix.evidence_path).where(
        TraceFix.build_id == build.id,
    )).all())
    for jira_id, sha, path in references - existing:
        session.add(TraceFix(build_id=build.id, jira_id=jira_id, commit_sha=sha, evidence_path=path))
    session.flush()
    return build


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enqueue explicit GitLab build jobs, image publications or merged merge requests for traceability backfill"
    )
    parser.add_argument("--job-id", action="append", type=int, default=[])
    parser.add_argument("--mr-iid", action="append", type=int, default=[])
    parser.add_argument("--image-job-id", action="append", type=int, default=[])
    parser.add_argument("--deploy-job-id", action="append", type=int, default=[])
    args = parser.parse_args()
    settings = get_settings()
    if not args.job_id and not args.mr_iid and not args.image_job_id and not args.deploy_job_id:
        parser.error("Provide at least one --job-id, --mr-iid, --image-job-id or --deploy-job-id")
    if len(args.job_id) > 100 or any(job <= 0 for job in args.job_id):
        parser.error("Provide at most 100 positive job IDs")
    if len(args.mr_iid) > 100 or any(iid <= 0 for iid in args.mr_iid):
        parser.error("Provide at most 100 positive merge request IIDs")
    if len(args.image_job_id) > 100 or any(job <= 0 for job in args.image_job_id):
        parser.error("Provide at most 100 positive image job IDs")
    if len(args.deploy_job_id) > 100 or any(job <= 0 for job in args.deploy_job_id):
        parser.error("Provide at most 100 positive deployment job IDs")
    if args.job_id:
        validate_traceability_settings(settings)
    if args.mr_iid:
        validate_mr_traceability_settings(settings)
    image_jobs = validate_image_traceability_settings(settings) if args.image_job_id else set()
    deploy_jobs = deploy_job_names(settings)
    if args.deploy_job_id and not (settings.traceability_enabled and deploy_jobs):
        parser.error("Deployment backfill requires traceability and GITOPS_TRACEABILITY_DEPLOY_JOBS")
    client = GitLabClient(settings.gitlab_url, settings.gitlab_token)
    try:
        project_id = client.project_id(settings.gitlab_poll_project)
        targets: dict[int, str] = {}
        for iid in sorted(set(args.mr_iid)):
            mr = client.merge_request(project_id, iid)
            target = mr.get("target_branch")
            if mr.get("iid") != iid or not isinstance(target, str) or not target or len(target) > 256:
                raise ValueError("GitLab returned an invalid merge request for backfill")
            targets[iid] = target
        image_names: dict[int, str] = {}
        for job_id in sorted(set(args.image_job_id)):
            job = client.job(project_id, job_id)
            if job.get("id") != job_id or job.get("status") != "success" or job.get("name") not in image_jobs:
                raise ValueError("Image backfill requires a successful, configured image publication job")
            image_names[job_id] = job["name"]
        deploy_names: dict[int, str] = {}
        for job_id in sorted(set(args.deploy_job_id)):
            job = client.job(project_id, job_id)
            if job.get("id") != job_id or job.get("status") != "success" or job.get("name") not in deploy_jobs:
                raise ValueError("Deployment backfill requires a successful, configured deployment job")
            deploy_names[job_id] = job["name"]
    finally:
        client.close()
    engine, factory = create_database(settings.database_url)
    try:
        source = settings.gitlab_url.rstrip("/")
        for job_id in sorted(set(args.job_id)):
            identity = hashlib.sha256(f"{source}\n{project_id}\n{job_id}".encode()).hexdigest()
            item, duplicate = enqueue(factory, "trace_backfill", identity, {
                "kind": "build", "payload": {"project_id": project_id, "job_id": job_id},
            })
            print(f"job={job_id} event={item.id} duplicate={duplicate} status={item.status}")
        for iid, target in targets.items():
            identity = hashlib.sha256(f"{source}\n{project_id}\nmr\n{iid}".encode()).hexdigest()
            item, duplicate = enqueue(factory, "trace_backfill", identity, {
                "kind": "merge_request",
                "payload": {"project": {"id": project_id},
                            "object_attributes": {"iid": iid, "target_branch": target}},
            })
            print(f"mr={iid} event={item.id} duplicate={duplicate} status={item.status}")
        for job_id, name in image_names.items():
            identity = hashlib.sha256(f"{source}\n{project_id}\nimage\n{job_id}".encode()).hexdigest()
            item, duplicate = enqueue(factory, "trace_backfill", identity, {
                "kind": "job",
                "payload": {"project_id": project_id, "build_id": job_id,
                            "build_name": name, "build_status": "success"},
            })
            print(f"image-job={job_id} event={item.id} duplicate={duplicate} status={item.status}")
        for job_id, name in deploy_names.items():
            identity = hashlib.sha256(f"{source}\n{project_id}\ndeploy\n{job_id}".encode()).hexdigest()
            item, duplicate = enqueue(factory, "trace_backfill", identity, {
                "kind": "job",
                "payload": {"project_id": project_id, "build_id": job_id,
                            "build_name": name, "build_status": "success"},
            })
            print(f"deploy-job={job_id} event={item.id} duplicate={duplicate} status={item.status}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
