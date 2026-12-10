import re
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from typing_extensions import NotRequired, TypedDict

from app.agents.triage_agent import Incident
from app.llm.models import QueryIntentOutput
from app.llm.providers import create_provider, validate_url
from app.risk import RiskAssessment
from app.storage.models import (
    TraceBuild, TraceDeployment, TraceFix, TraceImage, TraceMergeRequest, TraceMrTicket,
)
from app.tools.argocd_client import ArgoCDClient
from app.tools.gitlab_client import GitLabClient
from app.traceability import jira_references, validate_traceability_settings
from config.settings import Settings


TraceStage = Literal["merge_request", "source_commit", "image", "bundle", "deployment", "runtime"]
TRACE_STAGES: tuple[str, ...] = ("jira", "merge_request", "source_commit", "image", "bundle", "deployment", "runtime")
TRACE_ANCHORS = ("digest", "commit_sha", "mr_iid", "image_tag", "jira_id")


class QueryContext(BaseModel):
    """What the previous answer was about; the console echoes it so a follow-up can reuse it visibly."""
    model_config = ConfigDict(extra="forbid")
    application: str | None = Field(default=None, min_length=1, max_length=200)
    mr_iid: int | None = Field(default=None, gt=0)
    digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    commit_sha: str | None = Field(default=None, pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")

    @model_validator(mode="after")
    def at_most_one_anchor(self):
        if sum(value is not None for value in (self.mr_iid, self.digest, self.commit_sha)) > 1:
            raise ValueError("Context holds at most one trace anchor")
        return self


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=1000)
    context: QueryContext | None = None
    application: str | None = Field(default=None, min_length=1, max_length=200)
    project: str | None = Field(default=None, min_length=1, max_length=300)
    from_ref: str | None = Field(default=None, min_length=1, max_length=200)
    to_ref: str | None = Field(default=None, min_length=1, max_length=200)
    jira_id: str | None = Field(default=None, min_length=1, max_length=64)
    chart_version: str | None = Field(default=None, min_length=1, max_length=128)
    digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    commit_sha: str | None = Field(default=None, pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    mr_iid: int | None = Field(default=None, gt=0)
    image_tag: str | None = Field(default=None, min_length=1, max_length=256)
    image_repository: str | None = Field(
        default=None, max_length=300, pattern=r"^[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)+$",
    )
    intent: Literal[
        "deployed_version", "branch_comparison", "jira_fix", "release_origin", "full_traceability", "deployment_triage",
    ] | None = None
    through: TraceStage | None = None


class DeployedVersionResult(TypedDict):
    application: str
    chart_version: str | None
    unavailable_reason: str | None
    sync_status: str | None
    health_status: str | None
    comparison_revision: str | None
    reconciled_at: str | None
    reconciliation_fresh: bool
    deployment_matches_sync: bool
    last_deployment_revision: str | None
    last_deployed_at: str | None


class ComparisonChange(TypedDict):
    old_path: str | None
    new_path: str
    new_file: bool
    deleted_file: bool
    renamed_file: bool
    version_lines: list[str]
    diff_incomplete: bool
    version_lines_truncated: bool


class BranchComparisonResult(TypedDict):
    project: str
    from_ref: str
    to_ref: str
    changes: list[ComparisonChange]
    incomplete: bool


class TraceCandidate(TypedDict):
    job_id: int
    chart_name: str
    chart_version: str
    digest: str
    harbor_url: str
    harbor_project: str
    harbor_repository: str
    harbor_tag: str
    build_commit: str
    ref: str
    manifest_sha256: str
    observed_at: datetime


class JiraEvidence(TypedDict):
    build: TraceCandidate
    fix_commit: str
    patch_path: str | None


class PublishedImageEvidence(TypedDict):
    job_id: int
    commit_sha: str
    image_destination: str
    image_tag: str
    digest: str
    github_repository: str
    github_run_id: int
    github_run_attempt: int


class MergeRequestEvidence(TypedDict):
    mr_iid: int
    source_commit: str
    merge_commit: str | None
    squash_commit: str | None
    resulting_commit: str
    merged_at: str
    approval_status: str
    approvers: list[str] | None
    ticket_locations: list[str]
    published_images: list[PublishedImageEvidence]


class JiraResult(TypedDict):
    project: str
    jira_id: str
    candidates: list[JiraEvidence]
    truncated: bool
    merge_requests: list[MergeRequestEvidence]
    merge_requests_truncated: bool


class OriginCandidate(TypedDict):
    build: TraceCandidate
    origin: Literal["planned_release", "emergency_hotfix", "ambiguous", "unknown"]
    matching_tags: list[str]


class DeploymentObservation(TypedDict):
    job_id: int
    repository: str
    sync_status: str | None
    health_status: str | None
    comparison_revision: str | None
    observed_at: datetime


class OriginResult(TypedDict):
    project: str
    application: str | None
    chart_version: str
    deployment_observations: list[DeploymentObservation]
    candidates: list[OriginCandidate]
    truncated: bool
    deployment_origin: Literal["unverified"]
    current_chart_observed: bool | None
    current_state_warning: str | None


class TraceLink(TypedDict):
    link: str
    stage: str
    required: bool
    status: Literal["verified", "claimed", "unknown", "conflicting"]
    evidence: dict
    observed_at: str | None


class TraceOverall(TypedDict):
    status: Literal["verified", "claimed", "unknown", "conflicting"]
    through: str
    required_stages: list[str]
    blocking: list[dict]


class ArtifactTraceResult(TypedDict):
    project: str
    anchor: dict
    filters: dict
    outcome: Literal["resolved", "ambiguous", "not_found"]
    overall: TraceOverall
    links: list[TraceLink]
    candidates: list[dict]
    risk: NotRequired[RiskAssessment]


class ClarificationOption(TypedDict):
    intent: str
    label: str


class ClarificationResult(TypedDict):
    reason: str
    options: list[ClarificationOption]


class QueryResponse(BaseModel):
    intent: Literal[
        "deployed_version", "branch_comparison", "jira_fix", "release_origin", "full_traceability", "deployment_triage",
        "clarification",
    ]
    observed_at: datetime
    result: (
        DeployedVersionResult | BranchComparisonResult | JiraResult | OriginResult | ArtifactTraceResult | Incident
        | ClarificationResult
    )
    evidence: list[str]
    limitations: list[str]
    advisory: dict | None = None
    interpretation: str | None = None
    assumption: str | None = None
    alternatives: list[ClarificationOption] = Field(default_factory=list)


class DeployedVersionResponse(QueryResponse):
    intent: Literal["deployed_version"]
    result: DeployedVersionResult


class QueryError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(message)


KEYWORDS = {
    "which", "what", "is", "the", "a", "chart", "version", "deployed", "deployment",
    "currently", "current", "right", "now", "in", "on", "for", "of", "show", "get",
    "compare", "comparison", "diff", "changed", "changes", "change", "difference", "differences",
    "between", "and", "from", "to", "branch", "branches",
    "jira", "ticket", "fix", "package", "contained", "contains", "contain",
    "planned", "emergency", "hotfix", "release", "origin", "was",
    "trace", "traced", "traceability", "lifecycle", "chain", "provenance", "evidence", "history",
    "image", "digest", "commit", "approved", "approval", "merge", "merged", "mr", "bundle",
    "running", "runtime", "environment", "built", "shipped", "who",
    "why", "unhealthy", "healthy", "degraded", "sync", "synced", "out", "failing", "failed", "broken",
    "stuck", "problem", "health", "triage", "incident", "investigate",
    "not", "no", "dont", "do", "rollback", "roll", "delete", "promote", "update", "create",
}
REF = r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}"
COMPARE_RE = re.compile(rf"\bbetween\s+({REF})\s+and\s+({REF})(?=$|[\s?!,])", re.IGNORECASE)
VERSION_LINE = re.compile(r"^[+-]\s*(?:version|appVersion|tag):\s*\S", re.IGNORECASE)
CHART_VERSION = re.compile(r"\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")


def _allowlist(value: str) -> set[str]:
    return {item.strip() for item in value.split(",") if item.strip()}


def _keywords(question: str) -> list[str]:
    without_paths = re.sub(r"\b[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+", " ", question)
    return sorted({word for word in re.findall(r"[a-z]+", without_paths.lower()) if word in KEYWORDS})


def _ref_valid(ref: str) -> bool:
    return bool(
        re.fullmatch(REF, ref) and not any(part in ref for part in ("..", "//", "@{"))
        and not ref.endswith(("/", ".", ".lock"))
        and not any(part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))
    )


INTENT_LABELS = {
    "deployed_version": "Which chart version is deployed?",
    "deployment_triage": "Why is the application unhealthy?",
    "full_traceability": "Trace the change through its lifecycle",
    "branch_comparison": "Compare two branches or tags",
    "jira_fix": "Which chart contains a Jira fix?",
    "release_origin": "Was it a planned release or hotfix?",
}
# An intent is offered only when the question holds an identifier it can act on; others need no slot.
INTENT_SLOTS = {
    "deployed_version": {"APPLICATION"},
    "deployment_triage": {"APPLICATION"},
    "full_traceability": {"APPLICATION", "MERGE_REQUEST", "COMMIT_SHA", "DIGEST", "JIRA"},
}


def _feasible(intent: str, slots: tuple[str, ...]) -> bool:
    needs = INTENT_SLOTS.get(intent)
    return not needs or bool(needs & set(slots))


def _slots(settings: Settings, question: str, request: "QueryRequest | None" = None) -> tuple[str, ...]:
    from app.agents.trace_query import detect_slots
    found = set(detect_slots(settings, question, _allowlist(settings.query_applications)))
    if request is not None:
        for field, slot in (("application", "APPLICATION"), ("mr_iid", "MERGE_REQUEST"), ("commit_sha", "COMMIT_SHA"),
                            ("digest", "DIGEST"), ("jira_id", "JIRA")):
            if getattr(request, field) is not None:
                found.add(slot)
    return tuple(sorted(found))


def _model_choice(
    settings: Settings, question: str, request: "QueryRequest | None" = None,
) -> tuple[QueryIntentOutput, tuple[str, ...]]:
    keywords = _keywords(question)
    slots = _slots(settings, question, request)
    if (
        re.search(r"\b(?:don't|do not|never)\b", question, re.IGNORECASE)
        or set(keywords) & {"not", "no", "dont", "rollback", "roll", "delete", "promote", "update", "create"}
    ):
        raise QueryError(422, "Question is unsupported or ambiguous")
    if not keywords:
        if not slots:
            raise QueryError(422, "Question is unsupported or ambiguous")
        return QueryIntentOutput(intent="unsupported"), slots
    if settings.llm_provider != "azure_openai":
        raise QueryError(503, "Query routing requires an Azure OpenAI provider")
    provider = create_provider(settings)
    try:
        return provider.classify_query(keywords, slots) if slots else provider.classify_query(keywords), slots
    finally:
        provider.close()


def _model_intent(settings: Settings, question: str) -> str:
    return _model_choice(settings, question)[0].intent


FOLLOW_UP = re.compile(r"(?:\b(?:it|its|it's|that|this|those|same|then|also)\b|^\s*and\b)", re.IGNORECASE)
STAGE_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("merge_request", re.compile(r"\b(?:mr|merge|merged|approved|approval|approvals)\b", re.IGNORECASE)),
    ("source_commit", re.compile(r"\bcommit\b", re.IGNORECASE)),
    ("image", re.compile(r"\b(?:image|digest|built|build)\b", re.IGNORECASE)),
    ("bundle", re.compile(r"\bbundle\b", re.IGNORECASE)),
    ("deployment", re.compile(r"\b(?:deployed|deployment)\b", re.IGNORECASE)),
    ("runtime", re.compile(r"\b(?:running|runtime)\b", re.IGNORECASE)),
)


ANCHOR_LABELS = {"mr_iid": "merge request", "digest": "image digest", "commit_sha": "commit"}
HEALTH_WORDS = {"why", "unhealthy", "healthy", "degraded", "sync", "synced", "out", "failing", "failed", "broken",
                "stuck", "problem", "health", "triage", "incident", "investigate"}


def apply_context(settings: Settings, request: "QueryRequest") -> tuple["QueryRequest", str | None]:
    """Reuse what the previous answer was about for a follow-up, deterministically and visibly.

    Only a question that names nothing itself and reads as a follow-up ("and its bundle?") inherits
    context, and the caller is told exactly what was reused. Selectors are never invented.
    """
    context = request.context
    intent = request.intent
    if (
        context is None or (intent is not None and intent not in INTENT_SLOTS)
        or not FOLLOW_UP.search(request.question)
        or any(getattr(request, name) is not None for name in (*TRACE_ANCHORS, "application"))
        or _slots(settings, request.question)
    ):
        return request, None
    anchors = {name: getattr(context, name) for name in ("mr_iid", "digest", "commit_sha")
               if getattr(context, name) is not None}
    # A health question that happens to say "running" or "deployed" is still a triage question.
    health = bool(set(_keywords(request.question)) & HEALTH_WORDS)
    stages = [] if health else [name for name, pattern in STAGE_WORDS if pattern.search(request.question)]
    trace_ok = intent in (None, "full_traceability")
    updates: dict = {}
    if trace_ok and anchors and (stages or intent == "full_traceability"):
        updates = {**anchors, "intent": "full_traceability"}
        if stages:
            updates["through"] = stages[-1]
        if context.application:
            updates["application"] = context.application
        reused = ", ".join(f"{ANCHOR_LABELS[name]} {value}" for name, value in anchors.items())
    elif context.application:
        updates = {"application": context.application}
        if stages and trace_ok:
            updates.update(through=stages[-1], intent="full_traceability")
        reused = f"application {context.application}"
    else:
        return request, None
    return (request.model_copy(update=updates),
            f"Assumed {reused} from your previous answer. Name something else to change it.")


def _resolve_intent(settings: Settings, request: "QueryRequest") -> tuple[str, "QueryResponse | None"]:
    """Pick the handler for a question the model has to classify; may return a clarification instead."""
    choice, slots = _model_choice(settings, request.question, request)
    intent = choice.intent
    if intent == "unsupported" and not _keywords(request.question):
        options = [name for name in INTENT_SLOTS if _feasible(name, slots)]
        return intent, _clarify(options, "The question names something but not what to find out about it")
    if choice.alternative and intent != "unsupported" and choice.alternative != intent:
        options = [name for name in (intent, choice.alternative) if _feasible(name, slots)]
        if len(options) == 2:
            return intent, _clarify(options, "The question could mean either of these")
        if not options:
            raise QueryError(422, "Question is unsupported or ambiguous")
        intent = options[0]
    return intent, None


def _clarify(intents: list[str], reason: str) -> QueryResponse:
    options = [{"intent": intent, "label": INTENT_LABELS[intent]} for intent in intents]
    return QueryResponse(
        intent="clarification", observed_at=datetime.now(timezone.utc),
        result={"reason": reason, "options": options}, evidence=[],
        limitations=["Nothing was looked up. Choose an option and the same question is answered with that reading."],
    )


def _application(request: QueryRequest, allowed: set[str]) -> str:
    if request.application:
        if request.application not in allowed:
            raise QueryError(403, "Application is not authorized")
        return request.application
    matches = [
        name for name in allowed
        if re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w./-])", request.question)
    ]
    if len(matches) != 1:
        raise QueryError(422, "Specify exactly one authorized application")
    return matches[0]


def _project(request: QueryRequest, allowed: set[str]) -> str:
    if request.project:
        if request.project not in allowed:
            raise QueryError(403, "Project is not authorized")
        return request.project
    if len(allowed) != 1:
        raise QueryError(422, "Specify exactly one authorized project")
    return next(iter(allowed))


def _refs(request: QueryRequest) -> tuple[str, str]:
    from_ref, to_ref = request.from_ref, request.to_ref
    if not from_ref and not to_ref:
        match = COMPARE_RE.search(request.question)
        if match:
            from_ref, to_ref = match.groups()
    if not from_ref or not to_ref or not _ref_valid(from_ref) or not _ref_valid(to_ref):
        raise QueryError(422, "Specify valid from_ref and to_ref, or use 'between <ref> and <ref>'")
    return from_ref, to_ref


def _project_from_repo(repo_url: str, settings: Settings, allowed: set[str]) -> str | None:
    repo = urlsplit(repo_url)
    base = urlsplit(settings.gitlab_url)
    if (
        repo.scheme != "https" or repo.username or repo.password or repo.query or repo.fragment
        or (repo.scheme, repo.netloc) != (base.scheme, base.netloc)
    ):
        return None
    base_path = base.path.rstrip("/")
    if base_path and not repo.path.startswith(base_path + "/"):
        return None
    path = repo.path[len(base_path):].strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return path if path in allowed else None


def _version_from_git(source: dict, revision: str, settings: Settings, projects: set[str]) -> tuple[str | None, str | None]:
    repo_url, path = source.get("repoURL"), source.get("path")
    if not isinstance(repo_url, str) or not isinstance(path, str) or not re.fullmatch(r"[a-fA-F0-9]{40,64}", revision):
        return None, None
    project = _project_from_repo(repo_url, settings, projects)
    if not project or path.startswith("/") or (
        path != "." and any(part in ("", ".", "..") for part in path.split("/"))
    ):
        return None, None
    file_path = "Chart.yaml" if path == "." else f"{path}/Chart.yaml"
    gitlab = GitLabClient(settings.gitlab_url, settings.gitlab_token)
    try:
        try:
            content = gitlab.repository_file(project, file_path, revision)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None, None
            raise
    finally:
        gitlab.close()
    document = yaml.load(content, Loader=yaml.BaseLoader)
    version = document.get("version") if isinstance(document, dict) else None
    if not isinstance(version, str) or not CHART_VERSION.fullmatch(version):
        return None, None
    link = f"{settings.gitlab_url.rstrip('/')}/{quote(project, safe='/')}/-/blob/{revision}/{quote(file_path, safe='/')}"
    return version, link


def _deployed_version(settings: Settings, application: str, projects: set[str],
                      *, app_data: dict | None = None) -> DeployedVersionResponse:
    app = app_data
    if app is None:
        client = ArgoCDClient(
            settings.argocd_url, settings.argocd_token, settings.argocd_ca_cert_file
        )
        try:
            app = client.application(application)
        finally:
            client.close()
    if not isinstance(app, dict):
        raise ValueError("Invalid Argo CD application")
    spec, status = app.get("spec"), app.get("status")
    if not isinstance(spec, dict) or not isinstance(status, dict):
        raise ValueError("Invalid Argo CD application")
    sync = status.get("sync") if isinstance(status.get("sync"), dict) else {}
    health = status.get("health") if isinstance(status.get("health"), dict) else {}
    history = status.get("history")
    source = spec.get("source")
    multi_source = bool(spec.get("sources"))
    observed_at = datetime.now(timezone.utc)
    reconciled_at = status.get("reconciledAt")
    fresh = False
    if isinstance(reconciled_at, str):
        try:
            reconciled_time = datetime.fromisoformat(reconciled_at.replace("Z", "+00:00"))
            if reconciled_time.utcoffset() is not None:
                age = observed_at - reconciled_time
                fresh = timedelta(0) <= age <= timedelta(minutes=5)
        except ValueError:
            pass
    version = None
    chart_link = None
    reason = "No unambiguous successful deployment history matching the current synced revision"
    history_entry = None
    if isinstance(history, list) and history:
        dated = []
        invalid_history = False
        for item in history:
            if not isinstance(item, dict) or not isinstance(item.get("deployedAt"), str):
                invalid_history = True
                continue
            try:
                timestamp = datetime.fromisoformat(item["deployedAt"].replace("Z", "+00:00"))
                if timestamp.utcoffset() is not None:
                    dated.append((timestamp, item))
                else:
                    invalid_history = True
            except ValueError:
                invalid_history = True
        dated.sort(key=lambda pair: pair[0], reverse=True)
        if not invalid_history and dated and (len(dated) == 1 or dated[0][0] != dated[1][0]):
            history_entry = dated[0][1]
    history_source = history_entry.get("source") if history_entry else None
    revision = history_entry.get("revision") if history_entry else None
    deployment_matches_sync = bool(
        not multi_source and fresh and sync.get("status") == "Synced"
        and isinstance(source, dict) and isinstance(history_source, dict)
        and isinstance(revision, str) and revision and revision == sync.get("revision")
        and isinstance(source.get("repoURL"), str) and source["repoURL"]
        and history_source.get("repoURL") == source.get("repoURL")
        and history_source.get("chart") == source.get("chart")
        and history_source.get("path") == source.get("path")
    )
    if multi_source:
        reason = "Multi-source applications are not supported for chart version resolution"
    elif not fresh:
        reason = "Argo CD reconciliation time is missing, invalid, in the future, or more than five minutes old"
    elif deployment_matches_sync and isinstance(history_source, dict) and isinstance(revision, str):
        if (
            isinstance(history_source.get("chart"), str) and history_source["chart"]
            and CHART_VERSION.fullmatch(revision)
        ):
            version = revision
        elif history_source.get("path"):
            version, chart_link = _version_from_git(history_source, revision, settings, projects)
        reason = "" if version else "Chart version could not be resolved from the authorized GitLab source"
    evidence = (
        [f"{settings.argocd_link_base}/applications/{quote(application, safe='')}"] if settings.argocd_link_base else []
    )
    if chart_link:
        evidence.append(chart_link)
    return DeployedVersionResponse(
        intent="deployed_version", observed_at=observed_at,
        result={
            "application": application, "chart_version": version, "unavailable_reason": reason or None,
            "sync_status": sync.get("status"), "health_status": health.get("status"),
            "comparison_revision": sync.get("revision"),
            "reconciled_at": reconciled_at, "reconciliation_fresh": fresh,
            "deployment_matches_sync": deployment_matches_sync,
            "last_deployment_revision": history_entry.get("revision") if history_entry else None,
            "last_deployed_at": history_entry.get("deployedAt") if history_entry else None,
        },
        evidence=evidence,
        limitations=[
            "Argo CD history and sync are not independent proof of the live workload version.",
            "Desired target revisions and Git commit SHAs are not chart versions.",
        ],
    )


def _compare(settings: Settings, project: str, from_ref: str, to_ref: str) -> QueryResponse:
    client = GitLabClient(settings.gitlab_url, settings.gitlab_token)
    try:
        data = client.compare(project, from_ref, to_ref)
    finally:
        client.close()
    diffs = data["diffs"]
    if not all(isinstance(item, dict) and isinstance(item.get("new_path"), str) for item in diffs):
        raise ValueError("Invalid GitLab comparison diff")
    incomplete = bool(data.get("compare_timeout") or data.get("overflow") or len(diffs) > 200)
    changes = []
    for item in diffs[:200]:
        partial = bool(item.get("too_large") or item.get("collapsed"))
        diff = item.get("diff")
        if not isinstance(diff, str):
            partial = True
            diff = ""
        incomplete = incomplete or partial
        matching_lines = [line for line in diff.splitlines() if VERSION_LINE.match(line)]
        version_lines = [line[:500] for line in matching_lines[:20]]
        changes.append({
            "old_path": item.get("old_path"), "new_path": item["new_path"],
            "new_file": bool(item.get("new_file")), "deleted_file": bool(item.get("deleted_file")),
            "renamed_file": bool(item.get("renamed_file")), "version_lines": version_lines,
            "diff_incomplete": partial,
            "version_lines_truncated": len(matching_lines) > 20 or any(len(line) > 500 for line in matching_lines[:20]),
        })
    link = (
        f"{settings.gitlab_url.rstrip('/')}/{quote(project, safe='/')}/-/compare/"
        f"{quote(from_ref, safe='')}...{quote(to_ref, safe='')}"
    )
    return QueryResponse(
        intent="branch_comparison", observed_at=datetime.now(timezone.utc),
        result={"project": project, "from_ref": from_ref, "to_ref": to_ref,
                "changes": changes, "incomplete": incomplete},
        evidence=[link],
        limitations=[
            "GitLab comparison limits can omit changes even when truncation is not reported.",
            "Version lines are textual hints, not a YAML-aware semantic diff.",
        ],
    )


def _index_project(settings: Settings, request: QueryRequest, projects: set[str]) -> tuple[str, int, tuple[str, ...]]:
    try:
        _, prefixes = validate_traceability_settings(settings)
    except ValueError as exc:
        raise QueryError(503, "Traceability is disabled or not fully configured") from exc
    project = _project(request, projects)
    if project != settings.gitlab_poll_project:
        raise QueryError(422, "Project is not configured for traceability indexing")
    client = GitLabClient(settings.gitlab_url, settings.gitlab_token)
    try:
        project_id = client.project_id(project)
    finally:
        client.close()
    return project, project_id, prefixes


def _candidate(build: TraceBuild) -> TraceCandidate:
    observed = build.observed_at
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    return {
        "job_id": build.job_id, "chart_name": build.chart_name, "chart_version": build.chart_version,
        "digest": build.digest, "harbor_url": build.harbor_url, "harbor_project": build.harbor_project,
        "harbor_repository": build.harbor_repository, "harbor_tag": build.harbor_tag,
        "build_commit": build.commit_sha, "ref": build.ref,
        "manifest_sha256": build.manifest_sha256, "observed_at": observed,
    }


def _build_link(settings: Settings, project: str, job_id: int) -> str:
    return f"{settings.gitlab_url.rstrip('/')}/{quote(project, safe='/')}/-/jobs/{job_id}"


def _provenance_links(settings: Settings, project: str, build: TraceBuild) -> set[str]:
    job = _build_link(settings, project, build.job_id)
    registry = (
        f"{build.harbor_url}/api/v2.0/projects/{quote(build.harbor_project, safe='')}"
        f"/repositories/{quote(quote(build.harbor_repository, safe=''), safe='')}/artifacts/{quote(build.harbor_tag, safe='')}"
    )
    return {job, f"{job}/artifacts/file/{quote(build.manifest_path, safe='/')}", registry}


def _jira_query(settings: Settings, request: QueryRequest, projects: set[str], factory: sessionmaker[Session]) -> QueryResponse:
    project, project_id, prefixes = _index_project(settings, request, projects)
    found = jira_references(request.jira_id or request.question, prefixes)
    if len(found) != 1 or (request.jira_id and request.jira_id.upper() not in found):
        raise QueryError(422, "Specify exactly one configured Jira reference")
    jira_id = next(iter(found))
    with factory() as session:
        rows = session.execute(
            select(TraceBuild, TraceFix).join(TraceFix, TraceFix.build_id == TraceBuild.id)
            .where(TraceBuild.source == settings.gitlab_url.rstrip("/"),
                   TraceBuild.project_id == project_id, TraceFix.jira_id == jira_id)
            .order_by(TraceBuild.observed_at.desc(), TraceBuild.id.desc(), TraceFix.id)
            .limit(101)
        ).all()
        merge_requests = session.scalars(
            select(TraceMergeRequest)
            .where(TraceMergeRequest.source == settings.gitlab_url.rstrip("/"),
                   TraceMergeRequest.project_id == project_id,
                   TraceMergeRequest.id.in_(
                       select(TraceMrTicket.merge_request_id).where(TraceMrTicket.jira_id == jira_id)))
            .order_by(TraceMergeRequest.mr_iid.desc()).limit(21)
        ).all()
        mr_locations = {
            record.id: list(session.scalars(
                select(TraceMrTicket.location).where(
                    TraceMrTicket.merge_request_id == record.id, TraceMrTicket.jira_id == jira_id,
                ).order_by(TraceMrTicket.id)
            ).all())
            for record in merge_requests[:20]
        }
        mr_images = {
            record.id: list(session.scalars(
                select(TraceImage).where(
                    TraceImage.source == settings.gitlab_url.rstrip("/"),
                    TraceImage.project_id == project_id, TraceImage.merge_request_id == record.id,
                ).order_by(TraceImage.job_id).limit(10)
            ).all())
            for record in merge_requests[:20]
        }
    evidence: set[str] = set()
    candidates: list[JiraEvidence] = []
    root = f"{settings.gitlab_url.rstrip('/')}/{quote(project, safe='/')}"
    for build, fix in rows[:100]:
        candidates.append({"build": _candidate(build), "fix_commit": fix.commit_sha,
                           "patch_path": fix.evidence_path or None})
        evidence.update(_provenance_links(settings, project, build))
        evidence.add(f"{root}/-/commit/{fix.commit_sha}")
        if fix.evidence_path:
            evidence.add(f"{root}/-/blob/{build.commit_sha}/{quote(fix.evidence_path, safe='/')}")
    mr_evidence: list[MergeRequestEvidence] = []
    for record in merge_requests[:20]:
        images: list[PublishedImageEvidence] = []
        for image in mr_images[record.id]:
            images.append({
                "job_id": image.job_id, "commit_sha": image.commit_sha,
                "image_destination": image.image_destination, "image_tag": image.image_tag,
                "digest": image.digest, "github_repository": image.github_repository,
                "github_run_id": image.github_run_id, "github_run_attempt": image.github_run_attempt,
            })
            evidence.add(_build_link(settings, project, image.job_id))
            evidence.add(
                f"https://github.com/{quote(image.github_repository, safe='/')}"
                f"/actions/runs/{image.github_run_id}/attempts/{image.github_run_attempt}"
            )
        mr_evidence.append({
            "mr_iid": record.mr_iid, "source_commit": record.source_commit_sha,
            "merge_commit": record.merge_commit_sha, "squash_commit": record.squash_commit_sha,
            "resulting_commit": (
                record.squash_commit_sha or record.merge_commit_sha or record.source_commit_sha
            ),
            "merged_at": record.merged_at, "approval_status": record.approval_status,
            "approvers": record.approvers, "ticket_locations": mr_locations[record.id],
            "published_images": images,
        })
        evidence.add(f"{root}/-/merge_requests/{record.mr_iid}")
    return QueryResponse(
        intent="jira_fix", observed_at=datetime.now(timezone.utc),
        result={"project": project, "jira_id": jira_id, "candidates": candidates, "truncated": len(rows) > 100,
                "merge_requests": mr_evidence, "merge_requests_truncated": len(merge_requests) > 20},
        evidence=sorted(evidence),
        limitations=[
            "Candidates are based on CI manifest claims and Git ancestry; they do not prove the fix is packaged or effective.",
            "Only explicitly listed fix commits and configured Jira prefixes are indexed; missing results do not prove absence.",
            "Harbor tag-to-digest verification reflects the index observation time; tags may move later.",
            "Merge request ticket references are text matches and approval evidence may be unknown; verifying the ticket itself requires a Jira integration.",
            "Published images are linked through the merge request's resulting commit at indexing time; the digest is the image identity, and image tags are commit-derived, not release versions.",
        ],
    )


def _origin_query(settings: Settings, request: QueryRequest, applications: set[str], projects: set[str],
                  factory: sessionmaker[Session]) -> QueryResponse:
    project, project_id, _ = _index_project(settings, request, projects)
    mentioned = [
        name for name in applications
        if re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w./-])", request.question)
    ]
    if not request.application and len(mentioned) > 1:
        raise QueryError(422, "Specify exactly one authorized application")
    application = _application(request, applications) if request.application or mentioned else None
    chart_version = request.chart_version
    current_observed: bool | None = None
    warning = None
    evidence: set[str] = set()
    if application:
        validate_url(settings.argocd_url, azure=False)
        current = _deployed_version(settings, application, projects)
        current_version = current.result["chart_version"]
        evidence.update(current.evidence)
        current_observed = current_version is not None
        if current_version and chart_version and current_version != chart_version:
            raise QueryError(422, "Specified chart version conflicts with the current Argo CD observation")
        if current_version:
            chart_version = current_version
        else:
            warning = current.result["unavailable_reason"]
    if not chart_version or not CHART_VERSION.fullmatch(chart_version):
        raise QueryError(422, "Specify a valid chart_version or an application with a resolvable current version")
    with factory() as session:
        builds = session.scalars(
            select(TraceBuild).where(
                TraceBuild.source == settings.gitlab_url.rstrip("/"),
                TraceBuild.project_id == project_id, TraceBuild.chart_version == chart_version,
            ).order_by(TraceBuild.observed_at.desc(), TraceBuild.id.desc()).limit(101)
        ).all()
        deployments: list[TraceDeployment] = []
        if application:
            deployments = list(session.scalars(select(TraceDeployment).where(
                TraceDeployment.source == settings.gitlab_url.rstrip("/"),
                TraceDeployment.project_id == project_id, TraceDeployment.application == application,
                TraceDeployment.chart_version == chart_version,
            ).order_by(TraceDeployment.observed_at.desc(), TraceDeployment.id.desc()).limit(101)).all())
    tags: list[dict] = []
    if builds:
        client = GitLabClient(settings.gitlab_url, settings.gitlab_token)
        try:
            tags = client.release_tags(project) + client.hotfix_tags(project)
        finally:
            client.close()
    if any(not isinstance(tag.get("name"), str) or not isinstance(tag.get("commit"), dict)
           or not isinstance(tag["commit"].get("id"), str) for tag in tags):
        raise ValueError("Invalid GitLab tag observation")
    candidates: list[OriginCandidate] = []
    for build in builds[:100]:
        matching = sorted(tag["name"] for tag in tags if tag["commit"]["id"] == build.commit_sha
                          and tag["name"].startswith(("REL/", "HOT/")))
        signals = set()
        if build.ref.startswith(("release/", "REL/")) or any(tag.startswith("REL/") for tag in matching):
            signals.add("planned_release")
        if build.ref.startswith(("hotfix/", "HOT/")) or any(tag.startswith("HOT/") for tag in matching):
            signals.add("emergency_hotfix")
        origin: Literal["planned_release", "emergency_hotfix", "ambiguous", "unknown"]
        if len(signals) == 2:
            origin = "ambiguous"
        elif "planned_release" in signals:
            origin = "planned_release"
        elif "emergency_hotfix" in signals:
            origin = "emergency_hotfix"
        else:
            origin = "unknown"
        candidates.append({"build": _candidate(build), "origin": origin, "matching_tags": matching})
        evidence.update(_provenance_links(settings, project, build))
        for tag in matching:
            evidence.add(f"{settings.gitlab_url.rstrip('/')}/{quote(project, safe='/')}/-/tags/{quote(tag, safe='')}")
    observations: list[DeploymentObservation] = []
    for deployment in deployments[:100]:
        stamp = deployment.observed_at
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        observations.append({
            "job_id": deployment.job_id, "repository": deployment.repository,
            "sync_status": deployment.sync_status, "health_status": deployment.health_status,
            "comparison_revision": deployment.comparison_revision, "observed_at": stamp,
        })
        job = _build_link(settings, project, deployment.job_id)
        evidence.update({job, f"{job}/artifacts/file/{quote(deployment.artifact_path, safe='/')}"})
    return QueryResponse(
        intent="release_origin", observed_at=datetime.now(timezone.utc),
        result={"project": project, "application": application, "chart_version": chart_version,
                "deployment_observations": observations, "candidates": candidates,
                "truncated": len(builds) > 100 or len(deployments) > 100, "deployment_origin": "unverified",
                "current_chart_observed": current_observed, "current_state_warning": warning},
        evidence=sorted(evidence),
        limitations=[
            "Build origin is a candidate based on ref names and current same-commit tags; tags and refs can move.",
            "The deployment CSV has no artifact digest, so a candidate build is not proven to be the deployed package.",
            "Index and deployment history may be incomplete; a zero count does not prove absence.",
        ],
    )


def _triage_query(settings: Settings, application: str, factory: sessionmaker[Session] | None) -> QueryResponse:
    """Observe the application now, read-only, and explain it as an incident; no model builds the answer."""
    from app.triage import incident_for
    validate_url(settings.argocd_url, azure=False)
    try:
        if factory is None:
            incident = incident_for(None, settings, application)
        else:
            with factory() as session:
                incident = incident_for(session, settings, application)
    except Exception as exc:
        raise QueryError(502, "Deployment triage could not be completed") from exc
    links = [link for item in incident["evidence"] for link in item["links"]]
    return QueryResponse(
        intent="deployment_triage", observed_at=datetime.now(timezone.utc), result=incident,
        evidence=list(dict.fromkeys(links)), limitations=incident["limitations"],
    )


def _structured_triage(settings: Settings, request: QueryRequest, applications: set[str],
                       factory: sessionmaker[Session] | None) -> QueryResponse:
    if (
        request.project or request.from_ref or request.to_ref or request.jira_id or request.chart_version
        or request.image_repository or request.through
        or any(value is not None for value in (request.digest, request.commit_sha, request.mr_iid, request.image_tag))
    ):
        raise QueryError(422, "Unexpected fields for deployment triage")
    return _triage_query(settings, _application(request, applications), factory)


def execute_query(settings: Settings, request: QueryRequest,
                  factory: sessionmaker[Session] | None = None) -> QueryResponse:
    from app.query_metrics import record_outcome
    original = request
    request, assumption = apply_context(settings, request)
    try:
        response = _execute_query(settings, request, factory)
    except QueryError as exc:
        record_outcome(settings, factory, original, None, exc.status_code, exc.message)
        raise
    if response.intent != "clarification":
        if original.intent:
            basis = "your selection"
        elif assumption:
            basis = "your previous answer"
        elif any(getattr(request, name) is not None for name in TRACE_ANCHORS):
            basis = "the identifiers supplied"
        else:
            basis = "the question's keywords"
        response.interpretation = f"Understood as: {INTENT_LABELS[response.intent]} (from {basis})"
        response.assumption = assumption
        slots = _slots(settings, request.question, request)
        response.alternatives = [
            {"intent": name, "label": INTENT_LABELS[name]} for name in INTENT_SLOTS
            if name != response.intent and _feasible(name, slots)
        ]
    record_outcome(settings, factory, original, response, 200, None)
    if settings.advisory_mode != "off":
        from app.llm.advisory import commentary_for
        response.advisory = commentary_for(settings, response, factory)
    return response


def _execute_query(settings: Settings, request: QueryRequest,
                   factory: sessionmaker[Session] | None = None) -> QueryResponse:
    applications = _allowlist(settings.query_applications)
    projects = _allowlist(settings.query_projects)
    other_secrets = {
        settings.status_secret, settings.gitlab_webhook_secret,
        settings.argocd_webhook_secret, settings.teams_gateway_secret,
        settings.gitlab_token, settings.argocd_token, settings.mcp_bearer_token,
        settings.harbor_password, settings.llm_azure_api_key, settings.llm_self_hosted_api_key,
    }
    if (
        not settings.query_enabled or not settings.query_secret or not applications or not projects
        or settings.query_secret in other_secrets
    ):
        raise QueryError(503, "Query service is disabled or not fully configured")
    if request.intent == "deployment_triage":
        return _structured_triage(settings, request, applications, factory)
    if (
        request.intent == "full_traceability"
        or any(value is not None for value in (request.digest, request.commit_sha, request.mr_iid, request.image_tag))
    ):
        # Structured selectors identify the chain explicitly, so the model is never consulted.
        if factory is None:
            raise QueryError(503, "Traceability database is unavailable")
        if request.from_ref or request.to_ref or request.chart_version:
            raise QueryError(422, "Unexpected fields for traceability query")
        from app.agents.trace_query import fill_selectors, trace_query
        if not any(getattr(request, name) is not None for name in (*TRACE_ANCHORS, "application")):
            request = fill_selectors(settings, request, applications)
        return trace_query(settings, request, projects, applications, factory)
    intent = request.intent
    if intent is None:
        intent, clarification = _resolve_intent(settings, request)
        if clarification is not None:
            return clarification
    if intent != "full_traceability" and (request.image_repository or request.through):
        raise QueryError(422, "image_repository and through apply to traceability queries only")
    if intent == "full_traceability":
        if factory is None:
            raise QueryError(503, "Traceability database is unavailable")
        if request.from_ref or request.to_ref or request.chart_version:
            raise QueryError(422, "Unexpected fields for traceability query")
        from app.agents.trace_query import fill_selectors, trace_query
        return trace_query(settings, fill_selectors(settings, request, applications), projects, applications, factory)
    if intent == "deployment_triage":
        return _structured_triage(settings, request, applications, factory)
    if intent == "deployed_version":
        if request.project or request.from_ref or request.to_ref or request.jira_id or request.chart_version:
            raise QueryError(422, "Unexpected comparison fields for deployed-version query")
        validate_url(settings.argocd_url, azure=False)
        validate_url(settings.gitlab_url, azure=False)
        return _deployed_version(settings, _application(request, applications), projects)
    if intent == "branch_comparison":
        if request.application or request.jira_id or request.chart_version:
            raise QueryError(422, "Unexpected application field for comparison query")
        validate_url(settings.gitlab_url, azure=False)
        project = _project(request, projects)
        return _compare(settings, project, *_refs(request))
    if intent in {"jira_fix", "release_origin"}:
        if factory is None:
            raise QueryError(503, "Traceability database is unavailable")
        if request.from_ref or request.to_ref:
            raise QueryError(422, "Unexpected comparison fields for traceability query")
        if intent == "jira_fix":
            if request.application or request.chart_version:
                raise QueryError(422, "Unexpected fields for Jira query")
            return _jira_query(settings, request, projects, factory)
        if request.jira_id:
            raise QueryError(422, "Unexpected Jira field for release origin query")
        return _origin_query(settings, request, applications, projects, factory)
    raise QueryError(422, "Question is unsupported or ambiguous")
