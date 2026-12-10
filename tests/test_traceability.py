import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError
from sqlalchemy import delete, select

from app.agents.query_agent import QueryError, QueryRequest, execute_query
from app.gitlab_poller import poll_build_jobs_once, poll_once
from app.llm.models import QueryIntentOutput
from app.main import app, settings as api_settings
from app.storage.db import create_database
from app.storage.inbox import enqueue
from app.storage.migrate import migrate
from app.storage.models import (
    AuditEvent, BundleApproval, InboxEvent, ReleaseBundle, TraceBuild, TraceDeployment, TraceFix, TraceImage,
    TraceMergeRequest, TraceMrTicket, TraceTag,
)
from app.supervisor.graph import build_graph
from app.tools.gitlab_client import GitLabClient, IncompleteDiffError
from app.tools.harbor_client import HarborClient
from app.traceability import index_build, index_image_publication, index_merge_request
from app.worker import process_one
from config.settings import Settings, get_settings


BUILD_SHA = "a" * 40
FIX_SHA = "b" * 40
DIGEST = "sha256:" + "c" * 64
MR_HEAD_SHA = "e" * 40
MR_CHANGES = [
    {"old_path": "deployment/values-prod.yaml", "new_path": "deployment/values-prod.yaml",
     "diff": "@@ -1,2 +1,2 @@\n-tag: 1\n+tag: 2\n unchanged\n"},
    {"old_path": "app/service.py", "new_path": "app/service.py", "diff": "--- a\n+++ b\n+print(1)\n+print(2)\n"},
]
SQUASH_SHA = "f" * 40
IMAGE_DIGEST = "sha256:" + "d" * 64
BUNDLE_FP = "7" * 64
DEPLOY_CONFIG_SHA = "1" * 40


def test_harbor_password_file_takes_precedence_and_rejects_invalid_values(tmp_path, monkeypatch):
    password_file = tmp_path / "harbor-password"
    password_file.write_text("reader-password\n", encoding="utf-8")
    monkeypatch.setenv("GITOPS_HARBOR_PASSWORD", "old-password")
    monkeypatch.setenv("GITOPS_HARBOR_PASSWORD_FILE", str(password_file))
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.harbor_password == "reader-password"
        assert "reader-password" not in repr(settings)
        password_file.write_text(" invalid ", encoding="utf-8")
        get_settings.cache_clear()
        with pytest.raises(RuntimeError, match="Harbor password"):
            get_settings()
        password_file.unlink()
        get_settings.cache_clear()
        with pytest.raises(FileNotFoundError):
            get_settings()
    finally:
        get_settings.cache_clear()


@pytest.fixture
def database(tmp_path):
    url = f"sqlite:///{tmp_path / 'trace.db'}"
    migrate(url)
    engine, factory = create_database(url)
    yield factory
    engine.dispose()


@pytest.fixture
def settings():
    return Settings(
        gitlab_url="https://gitlab.example", gitlab_token="token", gitlab_poll_project="team/chart",
        harbor_url="https://harbor.example", harbor_username="user", harbor_password="password",
        traceability_enabled=True, traceability_build_jobs="publish_chart",
        traceability_deploy_jobs="deploy_release_emea", traceability_jira_prefixes="GVH",
        traceability_harbor_project="charts", traceability_harbor_repository="repo/chart",
        traceability_image_jobs="publish_image", traceability_image_repository="charts/agentic-gitops-staging",
        traceability_github_repository="GiddyGiddy/agentic-gitOps-accelerator",
        query_enabled=True, query_secret="query-only", query_applications="viseca-prod",
        query_projects="team/chart", argocd_url="https://argo.example", argocd_token="argo-token",
    )


@pytest.fixture
def upstream(monkeypatch):
    data = {
        "job": {"id": 42, "status": "success", "name": "publish_chart",
                "ref": "release/VN1", "commit": {"id": BUILD_SHA},
                "pipeline": {"id": 100, "sha": BUILD_SHA},
                "artifacts_expire_at": "2027-12-07T00:00:00Z"},
        "manifest": {
            "schema_version": 1, "commit_sha": BUILD_SHA,
            "chart": {"name": "app", "version": "260801.5", "harbor_project": "charts",
                      "harbor_repository": "repo/chart", "tag": "260801.5", "digest": DIGEST},
            "fixes": [{"commit_sha": FIX_SHA, "patch_paths": ["chart-patch-files/GVH1797/patch.yaml"]}],
        },
        "digest": DIGEST, "ancestor": FIX_SHA, "calls": [], "tags": [],
        "mr": {
            "iid": 412, "project_id": 12, "state": "merged",
            "title": "GVH1797: payment rounding fix", "description": "Also implements GVH1801",
            "source_branch": "feature/GVH1797-payment", "target_branch": "master",
            "sha": MR_HEAD_SHA, "merge_commit_sha": None, "squash_commit_sha": SQUASH_SHA,
            "merged_at": "2026-12-01T10:00:00Z",
        },
        "mr_commits": [{"id": MR_HEAD_SHA, "message": "GVH1797 adjust payment rounding"}],
        "approvals": {"approved_by": [{"user": {"username": "reviewer"}}]},
        "image_job": {"id": 77, "status": "success", "name": "publish_image",
                      "ref": "main", "commit": {"id": SQUASH_SHA},
                      "pipeline": {"id": 200, "sha": SQUASH_SHA},
                      "artifacts_expire_at": "2027-12-07T00:00:00Z"},
        "image_manifest": {
            "schema_version": 1, "commit_sha": SQUASH_SHA,
            "github": {"repository": "GiddyGiddy/agentic-gitOps-accelerator",
                       "run_id": 45654910389, "run_attempt": 1},
            "image": {"source": "example.azurecr.io/agentic-gitops-staging",
                      "destination": "harbor.example/charts/agentic-gitops-staging",
                      "tag": f"git-{SQUASH_SHA[:12]}", "digest": IMAGE_DIGEST},
        },
        "image_digest": IMAGE_DIGEST,
    }

    class GitLab:
        def __init__(self, *args):
            pass

        def project_id(self, project):
            assert project == "team/chart"
            return 12

        def job(self, project, job):
            assert project == 12
            if job == 77:
                return data["image_job"]
            if job == 88:
                return {"id": 88, "status": "success", "name": "deploy_release_emea"}
            if job == 89:
                return {"id": 89, "status": "success", "name": "some_other_job"}
            assert job == 42
            return data["job"]

        def artifact_file(self, project, job, path, *, max_bytes):
            assert max_bytes == 65536
            if path == "image-provenance.json":
                assert (project, job) == (12, 77)
                return json.dumps(data["image_manifest"]).encode()
            assert (project, job, path) == (12, 42, "gitops-provenance.json")
            return json.dumps(data["manifest"]).encode()

        def merge_base(self, project, first, second):
            assert (project, first, second) == (12, FIX_SHA, BUILD_SHA)
            return data["ancestor"]

        def commit(self, project, revision):
            return {"id": revision, "message": "GVH1797 - Automated Chart Patch"}

        def repository_file(self, project, path, ref):
            data["calls"].append((project, path, ref))
            return b"patch content is not sent to the model"

        def merge_request(self, project, iid):
            assert (project, iid) == (12, 412)
            return data["mr"]

        def merge_request_commits(self, project, iid):
            assert (project, iid) == (12, 412)
            return data["mr_commits"]

        def merge_request_approvals(self, project, iid):
            assert (project, iid) == (12, 412)
            return data["approvals"]

        def changes(self, project, iid):
            assert (project, iid) == (12, 412)
            if data.get("changes") == "incomplete":
                raise IncompleteDiffError("incomplete")
            return data.get("changes", MR_CHANGES)

        def release_tags(self, project):            return [tag for tag in data["tags"] if tag["name"].startswith("REL/")]

        def hotfix_tags(self, project):
            return [tag for tag in data["tags"] if tag["name"].startswith("HOT/")]

        def close(self):
            pass

    class Harbor:
        def __init__(self, *args):
            pass

        def artifact(self, project, repository, tag):
            if repository == "agentic-gitops-staging":
                assert (project, tag) == ("charts", data["image_manifest"]["image"]["tag"])
                return {"digest": data["image_digest"]}
            assert (project, repository, tag) == ("charts", "repo/chart", "260801.5")
            return {"digest": data["digest"]}

        def close(self):
            pass

    monkeypatch.setattr("app.traceability.GitLabClient", GitLab)
    monkeypatch.setattr("app.traceability.HarborClient", Harbor)
    monkeypatch.setattr("app.agents.query_agent.GitLabClient", GitLab)
    return data


def use_model(monkeypatch, intent):
    class Provider:
        def classify_query(self, keywords, slots=()):
            return QueryIntentOutput(intent=intent)

        def close(self):
            pass

    monkeypatch.setattr("app.agents.query_agent.create_provider", lambda settings: Provider())


def test_index_validates_and_deduplicates_evidence(database, settings, upstream):
    with database.begin() as session:
        first = index_build(session, settings, 12, 42)
        assert first.chart_version == "260801.5"
        assert first.digest == DIGEST
        assert index_build(session, settings, 12, 42).id == first.id
    with database() as session:
        assert len(session.scalars(select(TraceBuild)).all()) == 1
        fixes = session.scalars(select(TraceFix)).all()
        assert {(fix.jira_id, fix.commit_sha, fix.evidence_path) for fix in fixes} == {
            ("GVH1797", FIX_SHA, ""), ("GVH1797", FIX_SHA, "chart-patch-files/GVH1797/patch.yaml"),
        }
    assert upstream["calls"][0] == (12, "chart-patch-files/GVH1797/patch.yaml", BUILD_SHA)


@pytest.mark.parametrize("failure", ["different_commit", "not_ancestor", "moved_tag", "unauthorized_registry",
                                      "unsafe_path", "unknown_field", "wrong_job", "digest_as_tag", "too_many_patches"])
def test_invalid_or_conflicting_provenance_never_indexes(database, settings, upstream, failure):
    if failure == "different_commit":
        upstream["manifest"]["commit_sha"] = "d" * 40
    elif failure == "not_ancestor":
        upstream["ancestor"] = "d" * 40
    elif failure == "moved_tag":
        upstream["digest"] = "sha256:" + "d" * 64
    elif failure == "unauthorized_registry":
        upstream["manifest"]["chart"]["harbor_repository"] = "other"
    elif failure == "unsafe_path":
        upstream["manifest"]["fixes"][0]["patch_paths"] = ["chart-patch-files/../secrets"]
    elif failure == "unknown_field":
        upstream["manifest"]["shell_command"] = "unsafe"
    elif failure == "digest_as_tag":
        upstream["manifest"]["chart"]["tag"] = DIGEST
    elif failure == "too_many_patches":
        upstream["manifest"]["fixes"] = [
            {"commit_sha": f"{number:040x}",
             "patch_paths": [f"chart-patch-files/GVH1797/{index}.yaml" for index in range(20)]}
            for number in range(3)
        ]
    else:
        upstream["job"]["name"] = "different"
    with pytest.raises(ValueError):
        with database.begin() as session:
            index_build(session, settings, 12, 42)
    with database() as session:
        assert session.scalars(select(TraceBuild)).all() == []
        assert session.scalars(select(TraceFix)).all() == []


def test_conflicting_second_manifest_preserves_original_record(database, settings, upstream):
    with database.begin() as session:
        index_build(session, settings, 12, 42)
    upstream["manifest"]["chart"]["name"] = "other"
    with pytest.raises(ValueError, match="conflicts"):
        with database.begin() as session:
            index_build(session, settings, 12, 42)
    with database() as session:
        assert session.scalar(select(TraceBuild)).chart_name == "app"


def test_jira_query_returns_authorized_candidates_and_no_false_absence(database, settings, upstream, monkeypatch):
    with database.begin() as session:
        index_build(session, settings, 12, 42)
    use_model(monkeypatch, "jira_fix")
    response = execute_query(settings, QueryRequest(question="Which chart package contained Jira fix GVH1797?"), database)
    assert response.result["jira_id"] == "GVH1797"
    assert len(response.result["candidates"]) == 2
    assert response.result["candidates"][0]["build"]["digest"] == DIGEST
    assert any("/-/commit/" in link for link in response.evidence)
    assert any("/-/jobs/42" in link for link in response.evidence)
    missing = execute_query(settings, QueryRequest(question="Which package contained fix GVH9999?"), database)
    assert missing.result["candidates"] == []
    assert "missing results do not prove absence" in missing.limitations[1]
    with pytest.raises(QueryError) as error:
        execute_query(settings, QueryRequest(question="Which package contained fix GVH1797?", project="team/other"), database)
    assert error.value.status_code == 403
    with pytest.raises(QueryError):
        execute_query(settings, QueryRequest(question="Which package contained fix GVH1797 and GVH1798?"), database)


def test_origin_reports_conflict_without_claiming_deployment_provenance(database, settings, upstream, monkeypatch):
    with database.begin() as session:
        index_build(session, settings, 12, 42)
    upstream["tags"] = [{"name": "HOT/260801.5", "commit": {"id": BUILD_SHA}}]
    use_model(monkeypatch, "release_origin")
    response = execute_query(settings, QueryRequest(
        question="Was this chart a planned release or an emergency hotfix?", chart_version="260801.5",
    ), database)
    assert response.result["candidates"][0]["origin"] == "ambiguous"
    assert response.result["deployment_origin"] == "unverified"
    upstream["tags"][0]["commit"]["id"] = "d" * 40
    moved = execute_query(settings, QueryRequest(question="Was this chart a planned release?",
                                                chart_version="260801.5"), database)
    assert moved.result["candidates"][0]["origin"] == "planned_release"
    assert moved.result["candidates"][0]["matching_tags"] == []


def test_origin_resolves_application_locally_and_never_uses_unauthorized_application(
    database, settings, upstream, monkeypatch
):
    with database.begin() as session:
        index_build(session, settings, 12, 42)
    use_model(monkeypatch, "release_origin")

    class Argo:
        def __init__(self, *args):
            pass

        def application(self, name):
            stamp = datetime.now(timezone.utc).isoformat()
            source = {"repoURL": "https://charts.example", "chart": "app"}
            return {"spec": {"source": source}, "status": {
                "reconciledAt": stamp, "sync": {"status": "Synced", "revision": "260801.5"},
                "health": {"status": "Healthy"},
                "history": [{"source": source, "revision": "260801.5", "deployedAt": stamp}],
            }}

        def close(self):
            pass

    monkeypatch.setattr("app.agents.query_agent.ArgoCDClient", Argo)
    result = execute_query(settings, QueryRequest(
        question="Was viseca-prod a planned release or emergency hotfix?",
    ), database).result
    assert result["application"] == "viseca-prod"
    assert result["chart_version"] == "260801.5"
    assert result["current_chart_observed"] is True
    assert result["deployment_origin"] == "unverified"
    with pytest.raises(QueryError) as error:
        execute_query(settings, QueryRequest(question="Was this a planned release?",
                                             application="other", chart_version="260801.5"), database)
    assert error.value.status_code == 403


def test_authenticated_query_endpoint_reads_index(database, settings, upstream, monkeypatch):
    with database.begin() as session:
        index_build(session, settings, 12, 42)
    use_model(monkeypatch, "jira_fix")
    for field in (
        "query_enabled", "query_secret", "query_applications", "query_projects", "gitlab_url",
        "gitlab_token", "gitlab_poll_project", "harbor_url", "harbor_username", "harbor_password",
        "traceability_enabled", "traceability_build_jobs", "traceability_deploy_jobs",
        "traceability_jira_prefixes", "traceability_harbor_project", "traceability_harbor_repository",
    ):
        monkeypatch.setattr(api_settings, field, getattr(settings, field))
    monkeypatch.setattr(app.state, "sessions", database, raising=False)
    client = TestClient(app, raise_server_exceptions=False)
    payload = {"question": "Which chart contains fix GVH1797?"}
    assert client.post("/queries", json=payload).status_code == 401
    response = client.post("/queries", json=payload, headers={"X-Query-Secret": "query-only"})
    assert response.status_code == 200
    assert response.json()["result"]["candidates"][0]["build"]["digest"] == DIGEST
    assert any("harbor.example" in link for link in response.json()["evidence"])


def test_model_never_receives_jira_identifier_or_repository(monkeypatch, settings):
    from app.agents.query_agent import _model_intent
    captured = []
    original = httpx.Client

    class MockClient(original):
        def __init__(self, **kwargs):
            def handle(request):
                captured.append(request)
                return httpx.Response(200, json={
                    "id": "test", "object": "chat.completion", "created": 1, "model": "test",
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": '{"intent":"jira_fix"}'}}],
                })
            super().__init__(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("app.llm.providers.httpx.Client", MockClient)
    settings.llm_azure_endpoint = "https://example.openai.azure.com"
    settings.llm_azure_auth = "api_key"
    settings.llm_azure_api_key = "api-secret"
    settings.llm_model = "deployment"
    assert _model_intent(settings, "Which chart in team/chart contains Jira fix GVH1797?") == "jira_fix"
    body = captured[0].content.decode()
    assert all(value not in body for value in ("GVH1797", "team/chart", "api-secret"))


def test_job_and_hotfix_poll_baselines_and_processing(database, settings, upstream):
    class Poller:
        def __init__(self):
            self.jobs = [{"id": 40, "name": "publish_chart", "status": "success"}]
            self.tags = []

        def project_id(self, project):
            return 12

        def recent_successful_jobs(self, project):
            return self.jobs

        def merge_requests(self, project):
            return []

        def release_tags(self, project):
            return []

        def hotfix_tags(self, project):
            return self.tags

    poller = Poller()
    assert poll_build_jobs_once(database, settings, poller) == 0
    assert poll_once(database, settings, poller) == 0
    poller.jobs.append({"id": 42, "name": "publish_chart", "status": "success"})
    poller.jobs.append({"id": 43, "name": "deploy_release_emea", "status": "success"})
    poller.tags.append({"name": "HOT/260801.5", "commit": {"id": BUILD_SHA}})
    assert poll_build_jobs_once(database, settings, poller) == 2
    assert poll_once(database, settings, poller) == 1
    with database() as session:
        events = session.scalars(select(InboxEvent).order_by(InboxEvent.id)).all()
        assert [event.kind for event in events] == ["build", "job", "tag"]
        assert events[1].payload["build_name"] == "deploy_release_emea"
    graph = build_graph(InMemorySaver())
    assert process_one(database, graph, settings)
    with database() as session:
        assert session.scalar(select(TraceBuild)).digest == DIGEST
        job_event = session.scalar(select(InboxEvent).where(InboxEvent.kind == "job"))
        job_event.status = "rejected"
        session.commit()
    assert process_one(database, graph, settings)
    with database() as session:
        assert session.scalar(select(TraceTag)).name == "HOT/260801.5"


def test_poll_failure_does_not_advance_job_baseline(database, settings):
    class Poller:
        jobs = []

        def project_id(self, project):
            return 12

        def recent_successful_jobs(self, project):
            return self.jobs

    poller = Poller()
    assert poll_build_jobs_once(database, settings, poller) == 0
    poller.jobs = [{"id": 42, "name": "publish_chart", "status": "failed"}]
    with pytest.raises(ValueError):
        poll_build_jobs_once(database, settings, poller)
    poller.jobs[0]["status"] = "success"
    assert poll_build_jobs_once(database, settings, poller) == 1


def _missing_artifact(path):
    request = httpx.Request("GET", f"https://gitlab.example/{path}")
    return httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))


def test_deployment_event_persists_csv_claim_and_argo_observation(database, settings, upstream, monkeypatch):
    class GitLab:
        def __init__(self, *args):
            pass

        def artifact_file(self, project, job, path, *, max_bytes=None):
            if path == "gitops-deploy-evidence.json":
                raise _missing_artifact(path)
            return b"application,chart_version,repository\nviseca-prod,260801.5,repo/chart\n"

        def close(self):
            pass

    class Argo:
        def __init__(self, *args):
            pass

        def application(self, name):
            return {"spec": {"source": {"targetRevision": "main"}}, "status": {
                "sync": {"status": "OutOfSync", "revision": BUILD_SHA}, "health": {"status": "Degraded"},
            }}

        def close(self):
            pass

    monkeypatch.setattr("app.worker.GitLabClient", GitLab)
    monkeypatch.setattr("app.worker.ArgoCDClient", Argo)
    monkeypatch.setattr("app.agents.query_agent.ArgoCDClient", Argo)
    event, _ = enqueue(database, "test", "deployment", {"kind": "job", "payload": {
        "project_id": 12, "build_id": 43, "build_name": "deploy_release_emea", "build_status": "success",
    }})
    assert process_one(database, build_graph(InMemorySaver()), settings)
    with database() as session:
        assert session.get(InboxEvent, event.id).status == "completed"
        observation = session.scalar(select(TraceDeployment))
        assert (observation.application, observation.chart_version, observation.sync_status,
                observation.health_status, observation.comparison_revision) == (
                    "viseca-prod", "260801.5", "OutOfSync", "Degraded", BUILD_SHA)
        assert (observation.bundle_fingerprint, observation.bundle_status,
                observation.config_revision_match, observation.runtime_image_match) == (None, None, None, None)
        assert session.get(InboxEvent, event.id).result["deployment_evidence"] == {"status": "absent"}
    use_model(monkeypatch, "release_origin")
    response = execute_query(settings, QueryRequest(
        question="Was this deployment a planned release?", application="viseca-prod", chart_version="260801.5",
    ), database)
    assert response.result["deployment_observations"][0]["comparison_revision"] == BUILD_SHA
    assert response.result["current_chart_observed"] is False
    assert response.result["deployment_origin"] == "unverified"
    assert any("/-/jobs/43/artifacts/file/deploy_output.csv" in link for link in response.evidence)


def _deployment_fakes(monkeypatch, evidence_body, *, revision=DEPLOY_CONFIG_SHA, pod_images=None):
    class GitLab:
        def __init__(self, *args):
            pass

        def artifact_file(self, project, job, path, *, max_bytes=None):
            if path == "gitops-deploy-evidence.json":
                if evidence_body is None:
                    raise _missing_artifact(path)
                return json.dumps(evidence_body).encode()
            return b"application,chart_version,repository\nviseca-prod,260801.5,repo/chart\n"

        def close(self):
            pass

    class Argo:
        def __init__(self, *args):
            pass

        def application(self, name):
            return {"spec": {"source": {"targetRevision": "main"}}, "status": {
                "sync": {"status": "Synced", "revision": revision}, "health": {"status": "Healthy"},
            }}

        def resource_tree(self, name):
            assert name == "viseca-prod"
            return {"nodes": [{"kind": "Pod", "images": pod_images or []}, {"kind": "Deployment"}]}

        def close(self):
            pass

    monkeypatch.setattr("app.worker.GitLabClient", GitLab)
    monkeypatch.setattr("app.worker.ArgoCDClient", Argo)


def _approved_bundle(database, *, applications=("viseca-prod",), project="team/chart", image_builds=None,
                     approved=True):
    manifest = {
        "project": project,
        "chart": {"digest": DIGEST},
        "environments": [{"application": application, "config_revision": DEPLOY_CONFIG_SHA,
                          "images": [{"repository": "team/backend", "digest": IMAGE_DIGEST}]}
                         for application in applications],
    }
    if image_builds is not None:
        manifest["image_builds"] = image_builds
    with database.begin() as session:
        session.add(ReleaseBundle(fingerprint=BUNDLE_FP, created_by="manager", manifest=manifest))
        if approved:
            session.add(BundleApproval(bundle_fingerprint=BUNDLE_FP, request_id="req-1", actor="manager"))


def _evidence(**overrides):
    body = {"schema_version": 1, "bundle_fingerprint": BUNDLE_FP, "application": "viseca-prod",
            "config_revision": DEPLOY_CONFIG_SHA, "chart_digest": DIGEST, "image_digests": [IMAGE_DIGEST]}
    body.update(overrides)
    return body


def test_deployment_evidence_records_three_distinct_claims(database, settings, upstream, monkeypatch):
    _approved_bundle(database)
    settings.traceability_runtime_images = True
    _deployment_fakes(monkeypatch, _evidence(),
                      pod_images=[f"harbor.example/team/backend@{IMAGE_DIGEST}"])
    event, _ = enqueue(database, "test", "deploy-evidenced", {"kind": "job", "payload": {
        "project_id": 12, "build_id": 43, "build_name": "deploy_release_emea", "build_status": "success",
    }})
    assert process_one(database, build_graph(InMemorySaver()), settings)
    with database() as session:
        stored = session.get(InboxEvent, event.id)
        assert stored.status == "completed"
        claims = stored.result["deployment_evidence"]
        assert (claims["bundle_status"], claims["config_revision_match"], claims["runtime_image_match"]) == (
            "approved", "match", "match")
        observation = session.scalar(select(TraceDeployment))
        assert observation.bundle_fingerprint == BUNDLE_FP
        assert observation.declared_config_revision == DEPLOY_CONFIG_SHA
        assert observation.declared_chart_digest == DIGEST
        assert observation.declared_image_digests == [IMAGE_DIGEST]
        assert (observation.bundle_status, observation.config_revision_match,
                observation.runtime_image_match) == ("approved", "match", "match")
        assert observation.runtime_images == [f"harbor.example/team/backend@{IMAGE_DIGEST}"]


def test_deployment_evidence_distinguishes_weaker_claims(database, settings, upstream, monkeypatch):
    settings.traceability_runtime_images = True
    # Unknown bundle, drifted Argo CD revision, tag-only pods: every claim degrades independently.
    _deployment_fakes(monkeypatch, _evidence(), revision="2" * 40,
                      pod_images=["harbor.example/team/backend:v1"])
    event, _ = enqueue(database, "test", "deploy-weak", {"kind": "job", "payload": {
        "project_id": 12, "build_id": 43, "build_name": "deploy_release_emea", "build_status": "success",
    }})
    assert process_one(database, build_graph(InMemorySaver()), settings)
    with database() as session:
        stored = session.get(InboxEvent, event.id)
        assert stored.status == "completed"
        claims = stored.result["deployment_evidence"]
        assert (claims["bundle_status"], claims["config_revision_match"], claims["runtime_image_match"]) == (
            "unknown", "mismatch", "unverified")


def test_conflicting_deployment_evidence_fails_the_event(database, settings, upstream, monkeypatch):
    _approved_bundle(database)
    _deployment_fakes(monkeypatch, _evidence(chart_digest="sha256:" + "9" * 64))
    event, _ = enqueue(database, "test", "deploy-conflict", {"kind": "job", "payload": {
        "project_id": 12, "build_id": 43, "build_name": "deploy_release_emea", "build_status": "success",
    }})
    assert process_one(database, build_graph(InMemorySaver()), settings)
    with database() as session:
        assert session.get(InboxEvent, event.id).status == "failed"
        assert session.scalars(select(TraceDeployment)).all() == []


TAG = f"git-{SQUASH_SHA[:12]}"
IMAGE_REPOSITORY = "charts/agentic-gitops-staging"
OTHER_IMAGE_DIGEST = "sha256:" + "8" * 64
FULL_CHAIN = {
    "jira_tickets": "claimed", "merge_request": "verified", "merge_approval": "verified",
    "source_commit": "verified", "image_publication": "verified", "chart_build": "verified",
    "bundle": "verified", "deployment": "verified", "runtime": "verified",
}


def _index_chain(database, settings, *, deployment=True, applications=("viseca-prod",), config_match="match",
                 runtime="match", declared_images=None, **bundle_options):
    with database.begin() as session:
        index_merge_request(session, settings, 7, 12, 412)
        index_image_publication(session, settings, 12, 77)
        session.add(TraceBuild(
            source="https://gitlab.example", project_id=12, project_path="team/chart", job_id=99,
            pipeline_id=1, job_name="publish_chart", commit_sha=SQUASH_SHA, ref="main",
            chart_name="helix-gitops-agents", chart_version="0.1.0-ci.1.99",
            harbor_url="https://harbor.example", harbor_project="charts", harbor_repository="chart",
            harbor_tag="0.1.0-ci.1.99", digest=DIGEST, manifest_path="gitops-provenance.json",
            manifest_sha256="1" * 64,
        ))
    _approved_bundle(database, applications=applications, **bundle_options)
    if deployment:
        with database.begin() as session:
            for application in applications:
                session.add(TraceDeployment(
                    source="https://gitlab.example", event_id=99, project_id=12, job_id=43,
                    application=application, chart_version="260801.5", repository="repo/chart",
                    artifact_path="deploy_output.csv", sync_status="Synced", health_status="Healthy",
                    comparison_revision=DEPLOY_CONFIG_SHA, bundle_fingerprint=BUNDLE_FP,
                    declared_config_revision=DEPLOY_CONFIG_SHA, declared_chart_digest=DIGEST,
                    declared_image_digests=declared_images or [IMAGE_DIGEST], evidence_sha256="0" * 64,
                    bundle_status="approved", config_revision_match=config_match,
                    runtime_images=[f"harbor.example/team/backend@{IMAGE_DIGEST}"] if runtime == "match" else [],
                    runtime_image_match=runtime,
                ))


def _trace(settings, database, **fields):
    # jira_id and application are shared with other intents, so a structured trace names its intent.
    fields.setdefault("intent", "full_traceability")
    return execute_query(settings, QueryRequest(question="trace the chain", **fields), database)


def _statuses(response):
    return {link["link"]: link["status"] for link in response.result["links"]}


def test_risk_weighs_environment_and_the_applications_recent_deployment_history(database, settings, upstream):
    _index_chain(database, settings)
    with database.begin() as session:
        for event_id, health in ((100, "Degraded"), (101, "Healthy")):
            session.add(TraceDeployment(
                source="https://gitlab.example", event_id=event_id, project_id=12, job_id=44, application="viseca-prod",
                chart_version="260801.4", repository="repo/chart", artifact_path="deploy_output.csv",
                sync_status="Synced", health_status=health, evidence_sha256="0" * 64,
            ))
    production = settings.model_copy(update={"risk_production_applications": "viseca-prod"})
    risk = _trace(production, database, digest=IMAGE_DIGEST).result["risk"]
    assert risk["inputs"] == {"environment": "production", "age": "fresh", "history": "unhealthy",
                              "change_size": "small", "change_areas": ["application_code", "values"],
                              "incidents": None, "metrics": None}
    assert {factor["code"] for factor in risk["factors"]} == {
        "environment_production", "recent_deployments_unhealthy", "change_touches_runtime_config"}
    assert risk["level"] == "medium" and risk["rubric_version"] == 3
    # without the configuration the environment is unclassified, not assumed to be anything
    assert _trace(settings, database, digest=IMAGE_DIGEST).result["risk"]["inputs"]["environment"] == "unclassified"


def test_trace_complete_chain_is_verified_from_every_selector(database, settings, upstream):
    _index_chain(database, settings)
    response = _trace(settings, database, digest=IMAGE_DIGEST)
    result = response.result
    assert response.intent == "full_traceability"
    assert (result["outcome"], result["anchor"]) == ("resolved", {"field": "digest", "value": IMAGE_DIGEST})
    assert _statuses(response) == FULL_CHAIN
    assert result["overall"]["status"] == "verified" and result["overall"]["blocking"] == []
    assert result["overall"]["required_stages"] == [
        "merge_request", "source_commit", "image", "bundle", "deployment", "runtime"]
    links = {link["link"]: link for link in result["links"]}
    assert [link["link"] for link in result["links"]] == [
        "jira_tickets", "merge_request", "merge_approval", "source_commit", "image_publication",
        "chart_build", "bundle", "deployment", "runtime"]
    assert all(link["observed_at"] for link in result["links"])
    assert links["merge_approval"]["evidence"]["approvers"] == ["reviewer"]
    assert links["merge_request"]["evidence"]["resulting_commit"] == SQUASH_SHA
    assert {(ref["jira_id"], ref["location"]) for ref in links["jira_tickets"]["evidence"]["references"]} >= {
        ("GVH1797", "title")}
    assert links["image_publication"]["evidence"]["artifacts_expire_at"] == "2027-12-07T00:00:00Z"
    assert links["bundle"]["evidence"]["approval_request_id"] == "req-1"
    assert links["jira_tickets"]["required"] is False and links["runtime"]["required"] is True
    assert any(url.endswith("/-/merge_requests/412") for url in response.evidence)
    assert any("digest is the image identity" in line for line in response.limitations)
    # every selector that identifies the chain reaches the same verified answer
    for fields in (
        {"commit_sha": SQUASH_SHA}, {"mr_iid": 412}, {"application": "viseca-prod"},
        {"image_tag": TAG, "image_repository": IMAGE_REPOSITORY},
        {"digest": IMAGE_DIGEST, "image_repository": IMAGE_REPOSITORY, "application": "viseca-prod"},
    ):
        again = _trace(settings, database, **fields)
        assert again.result["outcome"] == "resolved", fields
        assert _statuses(again) == FULL_CHAIN, fields
        assert again.result["overall"]["status"] == "verified", fields


def test_overall_verified_requires_every_link_needed_for_the_question(database, settings, upstream):
    _index_chain(database, settings, runtime="unverified")
    full = _trace(settings, database, digest=IMAGE_DIGEST)
    assert _statuses(full)["runtime"] == "unknown"
    assert full.result["overall"]["status"] == "unknown"
    assert full.result["overall"]["blocking"] == [{"link": "runtime", "stage": "runtime", "status": "unknown"}]
    # the same evidence is enough for a question that stops at the deployment
    partial = _trace(settings, database, digest=IMAGE_DIGEST, through="deployment")
    assert partial.result["overall"]["status"] == "verified"
    assert partial.result["overall"]["required_stages"][-1] == "deployment"
    assert {link["link"]: link["required"] for link in partial.result["links"]}["runtime"] is False


def test_missing_evidence_is_unknown_never_no_or_verified(database, settings, upstream):
    with database.begin() as session:
        index_image_publication(session, settings, 12, 77)
    response = _trace(settings, database, digest=IMAGE_DIGEST)
    assert response.result["outcome"] == "resolved"
    assert _statuses(response) == {
        "jira_tickets": "unknown", "merge_request": "unknown", "merge_approval": "unknown",
        "source_commit": "verified", "image_publication": "verified", "chart_build": "unknown",
        "bundle": "unknown", "deployment": "unknown", "runtime": "unknown",
    }
    assert response.result["overall"]["status"] == "unknown"
    assert {item["link"] for item in response.result["overall"]["blocking"]} >= {"merge_request", "bundle", "runtime"}
    missing = _trace(settings, database, digest="sha256:" + "0" * 64)
    assert (missing.result["outcome"], missing.result["links"], missing.result["candidates"]) == (
        "not_found", [], [])
    assert missing.result["overall"]["status"] == "unknown"
    assert any("never reported as verified" in line for line in missing.limitations)


def test_unavailable_approval_evidence_stays_unknown_not_unapproved(database, settings, upstream):
    upstream["approvals"] = None
    _index_chain(database, settings)
    response = _trace(settings, database, digest=IMAGE_DIGEST)
    approval = {link["link"]: link for link in response.result["links"]}["merge_approval"]
    assert approval["status"] == "unknown"
    assert approval["evidence"]["approval_status"] == "unknown"
    assert response.result["overall"]["status"] == "unknown"
    assert _trace(settings, database, digest=IMAGE_DIGEST, through="image").result["overall"]["status"] == "unknown"


@pytest.mark.parametrize("scenario, link", [
    ("runtime_mismatch", "runtime"), ("argo_revision_mismatch", "deployment"),
    ("declared_image_differs", "deployment"), ("bundle_reference_commit", "bundle"),
    ("merge_request_commit", "source_commit"),
])
def test_conflicting_evidence_is_reported_and_blocks_verification(database, settings, upstream, scenario, link):
    options = {
        "runtime_mismatch": {"runtime": "mismatch"}, "argo_revision_mismatch": {"config_match": "mismatch"},
        "declared_image_differs": {"declared_images": [OTHER_IMAGE_DIGEST]},
        "bundle_reference_commit": {"image_builds": [{"digest": IMAGE_DIGEST, "commit_sha": "a" * 40}]},
        "merge_request_commit": {},
    }[scenario]
    _index_chain(database, settings, **options)
    if scenario == "merge_request_commit":
        with database.begin() as session:
            session.scalar(select(TraceMergeRequest)).squash_commit_sha = "c" * 40
    response = _trace(settings, database, digest=IMAGE_DIGEST)
    assert _statuses(response)[link] == "conflicting"
    assert response.result["overall"]["status"] == "conflicting"
    assert link in {item["link"] for item in response.result["overall"]["blocking"]}


def test_unapproved_bundle_is_claimed_and_not_verified(database, settings, upstream):
    _index_chain(database, settings, approved=False)
    response = _trace(settings, database, digest=IMAGE_DIGEST)
    assert _statuses(response)["bundle"] == "claimed"
    assert response.result["overall"]["status"] == "claimed"


def test_ambiguous_selectors_list_candidates_instead_of_choosing(database, settings, upstream):
    _index_chain(database, settings)
    # a mutable tag that now names two digests
    with database.begin() as session:
        image = session.scalar(select(TraceImage))
        session.add(TraceImage(**{
            column.name: getattr(image, column.name) for column in TraceImage.__table__.columns
            if column.name != "id"
        } | {"job_id": 78, "digest": OTHER_IMAGE_DIGEST}))
    tagged = _trace(settings, database, image_tag=TAG, image_repository=IMAGE_REPOSITORY)
    assert tagged.result["outcome"] == "ambiguous"
    assert {candidate["digest"] for candidate in tagged.result["candidates"]} == {IMAGE_DIGEST, OTHER_IMAGE_DIGEST}
    assert tagged.result["links"] == [] and tagged.result["overall"]["status"] == "unknown"
    # a digest resolves it without guessing
    assert _trace(settings, database, digest=OTHER_IMAGE_DIGEST).result["outcome"] == "resolved"
    # one commit with two images, one Jira ID in two merge requests
    assert _trace(settings, database, commit_sha=SQUASH_SHA).result["outcome"] == "ambiguous"
    with database.begin() as session:
        mr = session.scalar(select(TraceMergeRequest))
        session.add(TraceMergeRequest(**{
            column.name: getattr(mr, column.name) for column in TraceMergeRequest.__table__.columns
            if column.name != "id"
        } | {"mr_iid": 413, "squash_commit_sha": "7" * 40, "source_commit_sha": "6" * 40}))
        session.flush()
        session.add(TraceMrTicket(merge_request_id=session.scalar(
            select(TraceMergeRequest.id).where(TraceMergeRequest.mr_iid == 413)), jira_id="GVH1797", location="title"))
    jira = _trace(settings, database, jira_id="GVH1797")
    assert jira.result["outcome"] == "ambiguous"
    assert {candidate["mr_iid"] for candidate in jira.result["candidates"]} == {412, 413}
    assert _trace(settings, database, mr_iid=413).result["outcome"] == "resolved"


def test_bundle_deployed_to_several_environments_requires_an_environment(database, settings, upstream):
    settings.query_applications = "viseca-prod,viseca-test"
    _index_chain(database, settings, applications=("viseca-prod", "viseca-test"))
    response = _trace(settings, database, digest=IMAGE_DIGEST)
    assert response.result["outcome"] == "ambiguous"
    assert {candidate["application"] for candidate in response.result["candidates"]} == {
        "viseca-prod", "viseca-test"}
    assert _statuses(response)["deployment"] == "unknown" and response.result["overall"]["status"] == "unknown"
    chosen = _trace(settings, database, digest=IMAGE_DIGEST, application="viseca-test")
    assert chosen.result["outcome"] == "resolved"
    assert {link["link"]: link for link in chosen.result["links"]}["deployment"]["evidence"]["application"] == "viseca-test"


@pytest.mark.parametrize("fields, message", [
    ({"digest": IMAGE_DIGEST, "mr_iid": 412}, "exactly one"),
    ({"commit_sha": SQUASH_SHA, "jira_id": "GVH1797"}, "exactly one"),
    ({"image_tag": TAG}, "repository"),
    ({"through": "runtime", "intent": "full_traceability"}, "Specify a full commit SHA"),
    ({"jira_id": "OTHER-1", "intent": "full_traceability"}, "configured Jira"),
])
def test_incomplete_or_conflicting_selectors_are_rejected(database, settings, upstream, fields, message):
    with pytest.raises(QueryError) as error:
        _trace(settings, database, **fields)
    assert error.value.status_code == 422 and message in error.value.message


def test_jira_anchored_trace_is_claimed_because_tickets_cannot_be_verified(database, settings, upstream):
    _index_chain(database, settings)
    for jira_id in ("GVH1797", "GVH-1797", "gvh-1797"):
        response = _trace(settings, database, jira_id=jira_id)
        assert response.result["outcome"] == "resolved", jira_id
        assert response.result["overall"]["status"] == "claimed", jira_id
        assert response.result["overall"]["required_stages"][0] == "jira"
        assert response.result["overall"]["blocking"] == [
            {"link": "jira_tickets", "stage": "jira", "status": "claimed"}]


def test_trace_authorizes_every_linked_record(database, settings, upstream):
    _index_chain(database, settings)
    for fields, status in (
        ({"project": "team/other", "digest": IMAGE_DIGEST}, 403),
        ({"application": "secret-app", "digest": IMAGE_DIGEST}, 403),
        ({"image_repository": "other/backend", "digest": IMAGE_DIGEST}, 403),
    ):
        with pytest.raises(QueryError) as error:
            _trace(settings, database, **fields)
        assert error.value.status_code == status, fields
    # an image published from another project is invisible, not merely unlinked
    with database.begin() as session:
        image = session.scalar(select(TraceImage))
        session.add(TraceImage(**{
            column.name: getattr(image, column.name) for column in TraceImage.__table__.columns
            if column.name != "id"
        } | {"job_id": 90, "project_path": "team/other", "digest": OTHER_IMAGE_DIGEST}))
    assert _trace(settings, database, digest=OTHER_IMAGE_DIGEST).result["outcome"] == "not_found"
    # an image in an unauthorized repository is invisible too
    with database.begin() as session:
        session.scalar(select(TraceImage).where(TraceImage.job_id == 90)).project_path = "team/chart"
        session.scalar(select(TraceImage).where(TraceImage.job_id == 90)).image_destination = "harbor.example/other/backend"
    assert _trace(settings, database, digest=OTHER_IMAGE_DIGEST).result["outcome"] == "not_found"


def test_unauthorized_environments_and_foreign_bundles_never_surface(database, settings, upstream):
    # a deployment to an environment this caller may not see
    _index_chain(database, settings, applications=("viseca-prod", "hidden-app"))
    response = _trace(settings, database, digest=IMAGE_DIGEST)
    assert response.result["outcome"] == "resolved"
    assert {link["link"]: link for link in response.result["links"]}["deployment"]["evidence"][
        "application"] == "viseca-prod"
    assert "hidden-app" not in json.dumps(response.model_dump(mode="json"))


def test_bundle_with_only_unauthorized_environments_or_another_project_is_unknown(database, settings, upstream):
    for index, options in enumerate(({"applications": ("hidden-app",)}, {"project": "team/other"})):
        with database.begin() as session:
            session.execute(delete(BundleApproval))
            session.execute(delete(ReleaseBundle))
            session.execute(delete(TraceDeployment))
            session.execute(delete(TraceBuild))
            session.execute(delete(TraceImage))
            session.execute(delete(TraceMrTicket))
            session.execute(delete(TraceMergeRequest))
        _index_chain(database, settings, **options)
        response = _trace(settings, database, digest=IMAGE_DIGEST)
        statuses = _statuses(response)
        assert (statuses["bundle"], statuses["deployment"], statuses["runtime"]) == ("unknown",) * 3, index
        assert "hidden-app" not in json.dumps(response.model_dump(mode="json"))
        assert response.result["overall"]["status"] == "unknown"


@pytest.mark.parametrize("question, anchor", [
    (f"Trace the lifecycle of commit {SQUASH_SHA} through its approved bundle to runtime", "commit_sha"),
    (f"Is image {IMAGE_DIGEST} running in viseca-prod?", "digest"),
    ("Show the evidence chain and approval for MR !412", "mr_iid"),
    ("Show the full lifecycle of the change for GVH1797 until it is running", "jira_id"),
])
def test_natural_language_full_traceability_extracts_selectors_deterministically(
    database, settings, upstream, monkeypatch, question, anchor
):
    _index_chain(database, settings)
    use_model(monkeypatch, "full_traceability")
    response = execute_query(settings, QueryRequest(question=question), database)
    assert response.intent == "full_traceability"
    assert response.result["anchor"]["field"] == anchor and response.result["outcome"] == "resolved"
    if anchor == "digest":
        assert response.result["filters"]["application"] == "viseca-prod"


@pytest.mark.parametrize("question, message", [
    ("Trace the lifecycle of the last release", "Specify a full commit SHA"),
    ("Trace commit 3e9f462 through approval and runtime", "Short commit SHAs"),
    (f"Trace {SQUASH_SHA} and {BUILD_SHA} through the bundle", "more than one commit SHA"),
    ("Trace MR !412 and GVH1797 through the bundle", "exactly one"),
])
def test_ambiguous_natural_language_traces_are_rejected_not_guessed(
    database, settings, upstream, monkeypatch, question, message
):
    _index_chain(database, settings)
    use_model(monkeypatch, "full_traceability")
    with pytest.raises(QueryError) as error:
        execute_query(settings, QueryRequest(question=question), database)
    assert error.value.status_code == 422 and message in error.value.message


def test_model_classification_governs_routing_and_existing_intents_are_unchanged(
    database, settings, upstream, monkeypatch
):
    _index_chain(database, settings)
    ambiguous = f"Which chart package contained fix GVH1797 for commit {SQUASH_SHA}?"
    use_model(monkeypatch, "jira_fix")
    assert execute_query(settings, QueryRequest(question=ambiguous), database).intent == "jira_fix"
    use_model(monkeypatch, "full_traceability")
    with pytest.raises(QueryError) as explicit:
        execute_query(settings, QueryRequest(question=ambiguous), database)
    assert explicit.value.status_code == 422 and "exactly one" in explicit.value.message
    unambiguous = f"Trace the full lifecycle of commit {SQUASH_SHA}"
    assert execute_query(settings, QueryRequest(question=unambiguous), database).intent == "full_traceability"
    for intent in ("unsupported", "deployed_version", "release_origin"):
        use_model(monkeypatch, intent)
        with pytest.raises(QueryError) as error:
            execute_query(settings, QueryRequest(question=ambiguous, image_repository=IMAGE_REPOSITORY), database)
        assert error.value.status_code == 422


def test_trace_selectors_are_validated_at_the_request_boundary():
    for field, value in (("digest", "sha256:abc"), ("commit_sha", "3e9f462"), ("mr_iid", 0),
                         ("image_repository", "Not A Repo"), ("through", "jira"), ("intent", "arbitrary_tool")):
        with pytest.raises(ValidationError):
            QueryRequest(question="trace", **{field: value})


def test_gitlab_build_api_uses_bounded_page_and_merge_base():
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"id": FIX_SHA})

    client = GitLabClient("https://gitlab.example", "token")
    client.client.close()
    client.client = httpx.Client(base_url="https://gitlab.example/api/v4/",
                                 transport=httpx.MockTransport(handle))
    try:
        assert client.recent_successful_jobs("team/chart") == []
        assert client.merge_base("team/chart", FIX_SHA, BUILD_SHA) == FIX_SHA
        assert calls[0].url.params["per_page"] == "100"
        assert calls[0].url.params["scope[]"] == "success"
        assert calls[1].url.params.get_list("refs[]") == [FIX_SHA, BUILD_SHA]
    finally:
        client.close()


def test_harbor_nested_repository_is_double_encoded():
    client = HarborClient("https://harbor.example", "user", "password")
    client.client.close()
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"digest": DIGEST})

    client.client = httpx.Client(base_url="https://harbor.example/api/v2.0/",
                                 transport=httpx.MockTransport(handle))
    try:
        assert client.artifact("charts", "repo/chart", "260801.5")["digest"] == DIGEST
        assert b"/repositories/repo%252Fchart/artifacts/260801.5" in seen[0].url.raw_path
    finally:
        client.close()


def test_explicit_backfill_is_durable_and_idempotent(database, settings, upstream, monkeypatch):
    from app import traceability
    settings.database_url = str(database.kw["bind"].url)
    monkeypatch.setattr(traceability, "get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["traceability", "--job-id", "42", "--job-id", "42",
                                     "--mr-iid", "412", "--image-job-id", "77", "--deploy-job-id", "88"])
    traceability.main()
    traceability.main()
    with database() as session:
        events = session.scalars(
            select(InboxEvent).where(InboxEvent.source == "trace_backfill").order_by(InboxEvent.id)
        ).all()
        assert [event.kind for event in events] == ["build", "merge_request", "job", "job"]
        assert events[0].payload == {"project_id": 12, "job_id": 42}
        assert events[1].payload == {
            "project": {"id": 12}, "object_attributes": {"iid": 412, "target_branch": "master"},
        }
        assert events[2].payload == {
            "project_id": 12, "build_id": 77, "build_name": "publish_image", "build_status": "success",
        }
        assert events[3].payload == {
            "project_id": 12, "build_id": 88, "build_name": "deploy_release_emea", "build_status": "success",
        }
    monkeypatch.setattr("sys.argv", ["traceability", "--deploy-job-id", "89"])
    with pytest.raises(ValueError, match="configured deployment job"):
        traceability.main()


def test_merged_mr_indexes_shas_tickets_and_approval_evidence(database, settings, upstream):
    with database.begin() as session:
        record, status = index_merge_request(session, settings, 7, 12, 412)
        assert status == "indexed"
        assert (record.project_path, record.mr_iid) == ("team/chart", 412)
        assert record.source_commit_sha == MR_HEAD_SHA
        assert record.squash_commit_sha == SQUASH_SHA
        assert record.merge_commit_sha is None
        assert record.merged_at == "2026-12-01T10:00:00+00:00"
        assert record.approval_status == "approved"
        assert record.approvers == ["reviewer"]
        again, again_status = index_merge_request(session, settings, 8, 12, 412)
        assert (again.id, again_status) == (record.id, "indexed")
    with database() as session:
        assert len(session.scalars(select(TraceMergeRequest)).all()) == 1
        tickets = session.scalars(select(TraceMrTicket)).all()
        assert {(ticket.jira_id, ticket.location) for ticket in tickets} == {
            ("GVH1797", "title"), ("GVH1801", "description"),
            ("GVH1797", "source_branch"), ("GVH1797", f"commit:{MR_HEAD_SHA}"),
        }


def test_indexing_profiles_the_diff_and_keeps_no_diff_text(database, settings, upstream):
    with database.begin() as session:
        record, _ = index_merge_request(session, settings, 7, 12, 412)
        assert record.change_profile == {
            "complete": True, "size": "small", "files": 2, "lines_added": 3, "lines_removed": 1,
            "areas": ["application_code", "values"]}
        assert "tag: 2" not in str(record.change_profile)


def test_an_incomplete_or_unreadable_diff_never_blocks_indexing_and_is_filled_in_later(database, settings, upstream):
    upstream["changes"] = "incomplete"
    with database.begin() as session:
        record, status = index_merge_request(session, settings, 7, 12, 412)
        assert status == "indexed" and record.change_profile["complete"] is False
        assert record.change_profile["size"] is None
    # a re-index never overwrites a recorded profile, but an unrecorded one is completed
    upstream["changes"] = MR_CHANGES
    with database.begin() as session:
        record, _ = index_merge_request(session, settings, 8, 12, 412)
        assert record.change_profile["complete"] is False
    with database.begin() as session:
        session.scalars(select(TraceMergeRequest)).one().change_profile = None
    with database.begin() as session:
        record, _ = index_merge_request(session, settings, 9, 12, 412)
        assert record.change_profile["size"] == "small"


def test_a_failed_diff_read_leaves_the_profile_unknown_not_an_error(database, settings, upstream, monkeypatch):
    def broken(self, project, iid):
        raise httpx.ConnectError("gitlab changes failed")

    monkeypatch.setattr("app.traceability.GitLabClient", type("G", (), {
        "__init__": lambda self, *a: None, "project_id": lambda self, p: 12,
        "merge_request": lambda self, p, i: upstream["mr"],
        "merge_request_commits": lambda self, p, i: upstream["mr_commits"],
        "merge_request_approvals": lambda self, p, i: upstream["approvals"],
        "changes": broken, "close": lambda self: None}))
    with database.begin() as session:
        record, status = index_merge_request(session, settings, 7, 12, 412)
        assert status == "indexed" and record.change_profile is None


def test_a_traced_change_is_weighed_by_its_profile_and_the_applications_recent_incidents(database, settings, upstream):
    _index_chain(database, settings)
    with database.begin() as session:
        session.add(AuditEvent(kind="triage", reference="viseca-prod",
                               details={"incident": {"state": "degraded"}}))
    risk = _trace(settings, database, digest=IMAGE_DIGEST).result["risk"]
    assert risk["inputs"]["change_size"] == "small" and risk["inputs"]["incidents"] == "some"
    assert {"change_touches_runtime_config", "recent_incidents_some"} <= {f["code"] for f in risk["factors"]}


def test_unavailable_approval_evidence_is_unknown_never_assumed(database, settings, upstream):
    upstream["approvals"] = None
    with database.begin() as session:
        record, _ = index_merge_request(session, settings, 7, 12, 412)
        assert (record.approval_status, record.approvers) == ("unknown", None)
    upstream["approvals"] = {"approved_by": []}
    with database.begin() as session:
        record, _ = index_merge_request(session, settings, 8, 12, 412)
        assert (record.approval_status, record.approvers) == ("none_recorded", [])


def test_unmerged_or_unauthorized_merge_requests_are_not_indexed(database, settings, upstream):
    upstream["mr"]["state"] = "opened"
    with database.begin() as session:
        assert index_merge_request(session, settings, 7, 12, 412) == (None, "not_merged")
        assert index_merge_request(session, settings, 7, 13, 412) == (None, "unauthorized_project")
    with database() as session:
        assert session.scalars(select(TraceMergeRequest)).all() == []
        assert session.scalars(select(TraceMrTicket)).all() == []


def test_conflicting_mr_observation_preserves_original_record(database, settings, upstream):
    with database.begin() as session:
        index_merge_request(session, settings, 7, 12, 412)
    upstream["mr"]["squash_commit_sha"] = "d" * 40
    with pytest.raises(ValueError, match="conflicts"):
        with database.begin() as session:
            index_merge_request(session, settings, 8, 12, 412)
    with database() as session:
        assert session.scalar(select(TraceMergeRequest)).squash_commit_sha == SQUASH_SHA


def test_merge_request_event_indexes_trace_through_worker(database, settings, upstream, monkeypatch):
    class WorkerGitLab:
        def __init__(self, *args):
            pass

        def changes(self, project_id, mr_iid):
            return [{"new_path": "README.md", "old_path": "README.md", "diff": "+docs\n"}]

        def close(self):
            pass

    monkeypatch.setattr("app.worker.GitLabClient", WorkerGitLab)
    event, _ = enqueue(database, "gitlab", "mr-merged", {
        "kind": "merge_request",
        "payload": {"project": {"id": 12}, "object_attributes": {"iid": 412, "target_branch": "master"}},
    })
    assert process_one(database, build_graph(InMemorySaver()), settings)
    with database() as session:
        stored = session.get(InboxEvent, event.id)
        assert stored.status == "completed"
        assert stored.result["merge_request_trace"] == {
            "status": "indexed", "resulting_commit": SQUASH_SHA, "approval": "approved",
        }
        assert session.scalar(select(TraceMergeRequest)).event_id == event.id


def test_incomplete_routing_diff_does_not_block_merge_request_indexing(database, settings, upstream, monkeypatch):
    from app.tools.gitlab_client import IncompleteDiffError

    class WorkerGitLab:
        def __init__(self, *args):
            pass

        def changes(self, project_id, mr_iid):
            raise IncompleteDiffError("GitLab returned an incomplete diff; routing cannot be validated")

        def close(self):
            pass

    monkeypatch.setattr("app.worker.GitLabClient", WorkerGitLab)
    event, _ = enqueue(database, "gitlab", "mr-merged-large", {
        "kind": "merge_request",
        "payload": {"project": {"id": 12}, "object_attributes": {"iid": 412, "target_branch": "master"}},
    })
    assert process_one(database, build_graph(InMemorySaver()), settings)
    with database() as session:
        stored = session.get(InboxEvent, event.id)
        assert stored.status == "completed"
        assert stored.result["status"] == "routing_incomplete" and stored.result["violations"] == []
        assert stored.result["merge_request_trace"]["status"] == "indexed"
        assert session.scalar(select(TraceMergeRequest)).mr_iid == 412


def test_jira_query_cites_merge_request_evidence(database, settings, upstream, monkeypatch):
    with database.begin() as session:
        index_build(session, settings, 12, 42)
        index_merge_request(session, settings, 7, 12, 412)
        index_image_publication(session, settings, 12, 77)
    use_model(monkeypatch, "jira_fix")
    response = execute_query(settings, QueryRequest(question="Which chart contains fix GVH1797?"), database)
    merge_requests = response.result["merge_requests"]
    assert len(merge_requests) == 1 and not response.result["merge_requests_truncated"]
    evidence = merge_requests[0]
    assert evidence["mr_iid"] == 412
    assert (evidence["source_commit"], evidence["merge_commit"], evidence["squash_commit"]) == (
        MR_HEAD_SHA, None, SQUASH_SHA)
    assert evidence["resulting_commit"] == SQUASH_SHA
    assert (evidence["approval_status"], evidence["approvers"]) == ("approved", ["reviewer"])
    assert set(evidence["ticket_locations"]) == {"title", "source_branch", f"commit:{MR_HEAD_SHA}"}
    image = evidence["published_images"][0]
    assert (image["job_id"], image["digest"], image["github_run_id"]) == (77, IMAGE_DIGEST, 45654910389)
    assert image["commit_sha"] == SQUASH_SHA
    assert any(link.endswith("/-/merge_requests/412") for link in response.evidence)
    assert any(link.endswith("/-/jobs/77") for link in response.evidence)
    assert any("github.com/GiddyGiddy/agentic-gitOps-accelerator/actions/runs/45654910389/attempts/1" in link
               for link in response.evidence)
    assert any("Jira integration" in line for line in response.limitations)
    assert any("digest is the image identity" in line for line in response.limitations)
    description_only = execute_query(settings, QueryRequest(question="Which chart contains fix GVH1801?"), database)
    assert description_only.result["candidates"] == []
    assert description_only.result["merge_requests"][0]["ticket_locations"] == ["description"]


def test_jira_query_never_applies_distinct_to_json_columns(database, settings, upstream, monkeypatch):
    # PostgreSQL cannot compare JSON values, so DISTINCT over merge requests (approvers) fails there.
    from sqlalchemy import event
    with database.begin() as session:
        index_build(session, settings, 12, 42)
        index_merge_request(session, settings, 7, 12, 412)
    statements: list[str] = []
    engine = database.kw["bind"]
    listener = lambda conn, cursor, statement, *args: statements.append(statement)  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        use_model(monkeypatch, "jira_fix")
        response = execute_query(settings, QueryRequest(question="Which chart contains fix GVH1797?"), database)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert response.result["merge_requests"]
    assert statements and not any("DISTINCT" in statement.upper() for statement in statements)

def test_image_publication_indexes_verified_and_links_merge_request(database, settings, upstream):
    with database.begin() as session:
        mr, _ = index_merge_request(session, settings, 7, 12, 412)
        record = index_image_publication(session, settings, 12, 77)
        assert record.digest == IMAGE_DIGEST
        assert record.image_tag == f"git-{SQUASH_SHA[:12]}"
        assert record.commit_sha == SQUASH_SHA
        assert (record.github_repository, record.github_run_id, record.github_run_attempt) == (
            "GiddyGiddy/agentic-gitOps-accelerator", 45654910389, 1)
        assert record.image_destination == "harbor.example/charts/agentic-gitops-staging"
        assert record.merge_request_id == mr.id
        assert index_image_publication(session, settings, 12, 77).id == record.id
    with database() as session:
        assert len(session.scalars(select(TraceImage)).all()) == 1


def test_image_link_upgrades_when_merge_request_is_indexed_later(database, settings, upstream):
    with database.begin() as session:
        first = index_image_publication(session, settings, 12, 77)
        assert first.merge_request_id is None
    with database.begin() as session:
        mr, _ = index_merge_request(session, settings, 7, 12, 412)
        again = index_image_publication(session, settings, 12, 77)
        assert again.merge_request_id == mr.id


@pytest.mark.parametrize("failure", ["moved_harbor_tag", "wrong_github_repo", "wrong_destination",
                                      "non_commit_tag", "commit_mismatch", "unknown_field", "wrong_job"])
def test_invalid_image_provenance_never_indexes(database, settings, upstream, failure):
    if failure == "moved_harbor_tag":
        upstream["image_digest"] = "sha256:" + "9" * 64
    elif failure == "wrong_github_repo":
        upstream["image_manifest"]["github"]["repository"] = "intruder/fork"
    elif failure == "wrong_destination":
        upstream["image_manifest"]["image"]["destination"] = "harbor.example/other/repository"
    elif failure == "non_commit_tag":
        upstream["image_manifest"]["image"]["tag"] = "v1.4.2"
    elif failure == "commit_mismatch":
        upstream["image_manifest"]["commit_sha"] = "a" * 40
    elif failure == "unknown_field":
        upstream["image_manifest"]["signature"] = "unexpected"
    else:
        upstream["image_job"]["name"] = "different"
    with pytest.raises(ValueError):
        with database.begin() as session:
            index_image_publication(session, settings, 12, 77)
    with database() as session:
        assert session.scalars(select(TraceImage)).all() == []


def test_image_publication_event_indexes_through_worker(database, settings, upstream):
    event, _ = enqueue(database, "gitlab", "image-published", {"kind": "job", "payload": {
        "project_id": 12, "build_id": 77, "build_name": "publish_image", "build_status": "success",
    }})
    assert process_one(database, build_graph(InMemorySaver()), settings)
    with database() as session:
        stored = session.get(InboxEvent, event.id)
        assert stored.status == "completed"
        assert stored.result["status"] == "image_indexed"
        assert stored.result["digest"] == IMAGE_DIGEST
        assert stored.result["commit_sha"] == SQUASH_SHA
        assert session.scalar(select(TraceImage)).job_id == 77


def test_gitlab_mr_api_reads_and_missing_approvals_return_none():
    def handle(request):
        if request.url.path.endswith("/approvals"):
            return httpx.Response(404)
        if request.url.path.endswith("/commits"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"iid": 412})

    client = GitLabClient("https://gitlab.example", "token")
    client.client.close()
    client.client = httpx.Client(base_url="https://gitlab.example/api/v4/",
                                 transport=httpx.MockTransport(handle))
    try:
        assert client.merge_request("team/chart", 412) == {"iid": 412}
        assert client.merge_request_commits("team/chart", 412) == []
        assert client.merge_request_approvals("team/chart", 412) is None
    finally:
        client.close()
