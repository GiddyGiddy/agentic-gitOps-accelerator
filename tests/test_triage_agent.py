import copy
import itertools
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError
from sqlalchemy import select

from app.agents.query_agent import QueryError, QueryRequest, _keywords, execute_query
from app.agents.triage_agent import build_incident
from app.llm.models import QueryIntentOutput
from app.storage.db import create_database
from app.storage.inbox import enqueue
from app.storage.migrate import migrate
from app.storage.models import AuditEvent, BundleApproval, InboxEvent, ReleaseBundle
from app.supervisor.graph import build_graph
from app.triage import incident_signature, poll_triage
from app.worker import process_one
from config.settings import Settings

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
REVISION = "a" * 40
OTHER = "b" * 40
DIGEST_IMAGE = "registry.example/app@sha256:" + "c" * 64
ARGO = "https://argocd.example"


def application(sync="Synced", health="Healthy", revision=REVISION, age_minutes=2, **status):
    reconciled = (NOW - timedelta(minutes=age_minutes)).isoformat()
    base = {
        "spec": {"source": {"repoURL": "https://github.com/org/repo.git", "targetRevision": REVISION}},
        "status": {
            "sync": {"status": sync, "revision": revision}, "health": {"status": health},
            "reconciledAt": reconciled, "resources": [], "summary": {"images": [DIGEST_IMAGE]},
        },
    }
    base["status"].update(status)
    return base


def incident(app, **kwargs):
    kwargs.setdefault("argocd_url", ARGO)
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("expected_revision", REVISION)
    kwargs.setdefault("tree", {"nodes": []})
    return build_incident("helix-staging", app, **kwargs)


def codes(items):
    return {item["code"] for item in items}


def test_healthy_application_has_no_causes_or_actions():
    result = incident(application())
    assert result["state"] == "healthy"
    assert not (result["possible_causes"] or result["confirmed_causes"] or result["recommended_actions"])
    assert result["unknowns"] == []
    assert result["evidence"][0]["status"] == "observed"
    assert result["evidence"][0]["links"] == [
        f"{ARGO}/applications/helix-staging", f"https://github.com/org/repo/commit/{REVISION}",
    ]


def test_out_of_sync_is_a_possible_cause_and_a_revision_mismatch_is_confirmed_only_with_two_sources():
    drifted = incident(application(sync="OutOfSync", revision=OTHER))
    assert drifted["state"] == "out_of_sync"
    assert "live_state_differs" in codes(drifted["possible_causes"])
    assert codes(drifted["confirmed_causes"]) == {"revision_differs_from_approved"}
    assert "review_argo_conditions" in codes(drifted["recommended_actions"])
    # Without a declared revision there is only one source, so nothing may be confirmed.
    single = incident(application(sync="OutOfSync", revision=OTHER), expected_revision=None)
    assert single["confirmed_causes"] == []
    assert any("No approved configuration revision" in item for item in single["unknowns"])


def test_degraded_image_pull_is_possible_never_confirmed_and_states_its_limits():
    app = application(
        health="Degraded",
        resources=[{"kind": "Pod", "name": "web-1", "health": {"status": "Degraded", "message": "ImagePullBackOff: back-off"}}],
        summary={"images": ["registry.example/app:latest"]},
    )
    result = incident(app, rollback_available=True)
    assert result["state"] == "degraded"
    assert codes(result["possible_causes"]) == {"image_pull_failure", "image_referenced_by_tag"}
    assert result["confirmed_causes"] == []
    assert codes(result["recommended_actions"]) == {"inspect_image_reference", "review_draft_rollback"}
    assert any("cannot be explained" in item for item in result["limitations"])
    assert any(item["kind"] == "argocd_resource" and "web-1" in item["detail"] for item in result["evidence"])


def test_draft_rollback_is_only_suggested_when_an_approved_bundle_exists():
    degraded = application(health="Degraded")
    assert "review_draft_rollback" not in codes(incident(degraded)["recommended_actions"])
    assert "review_draft_rollback" in codes(incident(degraded, rollback_available=True)["recommended_actions"])
    assert "review_draft_rollback" not in codes(incident(application(), rollback_available=True)["recommended_actions"])


@pytest.mark.parametrize(
    ("app", "error", "fragment"),
    [
        (None, None, "no status"),
        ({}, None, "no status"),
        ({"spec": {}}, None, "no status"),
        (None, "forbidden", "not authorized"),
        (None, "not_found", "no such application"),
        (None, "unreachable", "could not be reached"),
    ],
)
def test_missing_or_inaccessible_evidence_is_unknown_not_healthy(app, error, fragment):
    result = incident(app, fetch_error=error)
    assert result["state"] == "unknown"
    assert result["evidence"][0]["status"] == "missing"
    assert fragment in result["unknowns"][0]
    assert not (result["possible_causes"] or result["confirmed_causes"])
    assert codes(result["recommended_actions"]) == {"refresh_evidence"}


def test_stale_and_untimed_observations_are_flagged_instead_of_trusted():
    stale = incident(application(age_minutes=90))
    assert stale["evidence"][0]["status"] == "stale"
    assert any("older than 30 minutes" in item for item in stale["unknowns"])
    untimed = application()
    del untimed["status"]["reconciledAt"]
    assert any("last reconciled" in item for item in incident(untimed)["unknowns"])
    no_tree = incident(application(), tree=None)
    assert any("resource tree was not collected" in item for item in no_tree["unknowns"])


def test_argo_reported_errors_missing_resources_and_failed_syncs_are_possible_causes():
    app = application(
        health="Missing", conditions=[{"type": "ComparisonError", "message": "rpc error", "lastTransitionTime": NOW.isoformat()}],
        operationState={"phase": "Failed", "message": "sync failed", "finishedAt": NOW.isoformat()},
    )
    result = incident(app)
    assert result["state"] == "missing"
    assert codes(result["possible_causes"]) == {"argocd_reported_error", "sync_operation_failed", "resources_absent"}
    assert result["confirmed_causes"] == []
    assert len(result["recommended_actions"]) == len({item["code"] for item in result["recommended_actions"]})


def test_progressing_application_asks_to_wait_and_untrusted_text_is_bounded():
    assert codes(incident(application(health="Progressing"))["recommended_actions"]) == {"wait_and_recheck"}
    noisy = application(
        health="Degraded",
        resources=[{"kind": "Pod", "name": "p", "health": {"status": "Degraded", "message": "x" * 5000}}],
    )
    assert all(len(item["detail"]) < 400 for item in incident(noisy)["evidence"])


def test_building_an_incident_never_mutates_its_input():
    app = application(sync="OutOfSync", health="Degraded", revision=OTHER)
    before = copy.deepcopy(app)
    incident(app)
    assert app == before


def test_links_are_only_built_from_https_sources():
    app = application()
    app["spec"]["source"]["repoURL"] = "http://insecure.example/repo.git"
    links = incident(app, argocd_url="http://argocd.example")["evidence"][0]["links"]
    assert links == []
    gitlab = application()
    gitlab["spec"]["source"]["repoURL"] = "https://gitlab.example/group/repo.git"
    assert incident(gitlab)["evidence"][0]["links"][-1] == f"https://gitlab.example/group/repo/-/commit/{REVISION}"


# ---- worker integration: the incident is recorded read-only in the audit ledger ----


@pytest.fixture
def triage_env(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'triage.db'}"
    migrate(url)
    engine, factory = create_database(url)
    settings = Settings(database_url=url, triage_enabled=True, query_applications="helix-staging",
                        argocd_url=ARGO, argocd_token="reader-token")
    served = {"application": None, "error": None, "calls": [], "tree": {"nodes": []}, "tree_error": False}

    class FakeArgo:
        def __init__(self, *args):
            pass

        def application(self, name):
            served["calls"].append(name)
            if served["error"]:
                response = httpx.Response(served["error"], request=httpx.Request("GET", ARGO))
                raise httpx.HTTPStatusError("failed", request=response.request, response=response)
            return served["application"]

        def resource_tree(self, name):
            if served["tree_error"]:
                raise httpx.ConnectError("tree unavailable")
            return served["tree"]

        def close(self):
            pass

    def forbidden(*args, **kwargs):
        raise AssertionError("triage must not touch GitLab or any write path")

    monkeypatch.setattr("app.triage.ArgoCDClient", FakeArgo)
    monkeypatch.setattr("app.worker.GitLabClient", forbidden)
    yield settings, factory, served
    engine.dispose()


DELIVERIES = itertools.count()


def run_event(settings, factory, name="helix-staging"):
    event, _ = enqueue(factory, "argocd", f"e-{name}-{next(DELIVERIES)}", {"kind": "argocd", "payload": {"application": name}})
    assert process_one(factory, build_graph(InMemorySaver()), settings)
    with factory() as session:
        stored = session.get(InboxEvent, event.id)
        assert stored.status == "completed"
        audit = session.scalars(select(AuditEvent).where(AuditEvent.kind == "argocd")).all()[-1]
        return stored.result, audit.details


def test_triage_is_disabled_by_default_and_leaves_argocd_events_unchanged(triage_env):
    settings, factory, served = triage_env
    settings.triage_enabled = False
    result, audit = run_event(settings, factory)
    assert result == {"status": "recorded"} and audit == result and served["calls"] == []


def test_worker_explains_healthy_out_of_sync_degraded_and_missing_cases_without_writing(triage_env):
    settings, factory, served = triage_env
    cases = {
        "healthy": (application(), None, "healthy"),
        "out_of_sync": (application(sync="OutOfSync", revision=OTHER), None, "out_of_sync"),
        "degraded": (application(health="Degraded", resources=[
            {"kind": "Pod", "name": "p", "health": {"status": "Degraded", "message": "ErrImagePull"}}]), None, "degraded"),
        "missing_none": (None, 404, "unknown"),
        "missing_forbidden": (None, 403, "unknown"),
        "unreachable": (None, 503, "unknown"),
    }
    for label, (app, error, state) in cases.items():
        served["application"], served["error"] = app, error
        # Fresh timestamps: the fixture builds them relative to a fixed clock, so refresh them for the worker.
        if app:
            app["status"]["reconciledAt"] = datetime.now(timezone.utc).isoformat()
        result, audit = run_event(settings, factory)
        assert result["status"] == "triaged" and audit == result, label
        assert result["incident"]["state"] == state, label
    assert result["incident"]["evidence"][0]["status"] == "missing"
    assert "could not be reached" in result["incident"]["unknowns"][0]


def test_incident_uses_the_newest_approved_bundle_to_confirm_a_revision_mismatch_and_offer_rollback(triage_env):
    settings, factory, served = triage_env
    with factory.begin() as session:
        manifest = {"environments": [{"application": "helix-staging", "config_revision": REVISION, "images": []}]}
        session.add(ReleaseBundle(fingerprint="f" * 64, manifest=manifest, created_by="tester"))
        session.add(ReleaseBundle(fingerprint="e" * 64, manifest=manifest, created_by="unapproved"))
        session.flush()
        session.add(BundleApproval(bundle_fingerprint="f" * 64, request_id="ui:1", actor="approver"))
    app = application(sync="OutOfSync", revision=OTHER)
    app["status"]["reconciledAt"] = datetime.now(timezone.utc).isoformat()
    served["application"] = app
    result, _ = run_event(settings, factory)
    incident_ = result["incident"]
    assert [item["code"] for item in incident_["confirmed_causes"]] == ["revision_differs_from_approved"]
    assert "review_draft_rollback" in {item["code"] for item in incident_["recommended_actions"]}


def test_applications_outside_the_allowlist_are_never_fetched(triage_env):
    settings, factory, served = triage_env
    result, _ = run_event(settings, factory, name="other-app")
    assert result["status"] == "ignored" and served["calls"] == []


# ---- query agent: "why is X unhealthy?" ----


def query_settings():
    return Settings(
        query_enabled=True, query_secret="query-only", query_applications="viseca-prod",
        query_projects="team/chart", gitlab_url="https://gitlab.example", gitlab_token="gitlab-token",
        argocd_url=ARGO, argocd_public_url=ARGO, argocd_token="argo-token",
        llm_azure_endpoint="https://example.openai.azure.com", llm_model="deployment",
        llm_azure_auth="api_key", llm_azure_api_key="model-token",
    )


def classify_as(monkeypatch, intent):
    class Provider:
        def classify_query(self, keywords, slots=()):
            Provider.keywords = keywords
            if intent is None:
                raise AssertionError("the model must not be consulted")
            return QueryIntentOutput(intent=intent)

        def close(self):
            pass

    monkeypatch.setattr("app.agents.query_agent.create_provider", lambda settings: Provider())
    return Provider


def serve(monkeypatch, app=None, status=None):
    class Argo:
        def __init__(self, *args):
            pass

        def application(self, name):
            assert name == "viseca-prod"
            if status:
                response = httpx.Response(status, request=httpx.Request("GET", ARGO))
                raise httpx.HTTPStatusError("failed", request=response.request, response=response)
            return app

        def resource_tree(self, name):
            return {"nodes": []}

        def close(self):
            pass

    monkeypatch.setattr("app.triage.ArgoCDClient", Argo)
    monkeypatch.setattr("app.agents.query_agent.GitLabClient", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("triage must not use GitLab")))


def fresh(**kwargs):
    app = application(**kwargs)
    app["status"]["reconciledAt"] = datetime.now(timezone.utc).isoformat()
    return app


def test_without_a_public_argo_url_no_unreachable_link_is_offered(monkeypatch):
    classify_as(monkeypatch, "deployment_triage")
    serve(monkeypatch, fresh())
    quiet = query_settings().model_copy(update={"argocd_public_url": ""})
    response = execute_query(quiet, QueryRequest(question="Why is viseca-prod unhealthy?"))
    assert all("argo" not in link for link in response.evidence)
    assert any(link.startswith("https://github.com/") for link in response.evidence)
    http_only = quiet.model_copy(update={"argocd_public_url": "http://argo.example"})
    assert http_only.argocd_link_base == ""


def test_natural_language_triage_explains_a_degraded_application_and_the_model_sees_only_keywords(monkeypatch):
    provider = classify_as(monkeypatch, "deployment_triage")
    serve(monkeypatch, fresh(health="Degraded", resources=[
        {"kind": "Pod", "name": "web", "health": {"status": "Degraded", "message": "ImagePullBackOff"}}]))
    response = execute_query(query_settings(), QueryRequest(question="Why is viseca-prod unhealthy?"))
    assert provider.keywords == ["is", "unhealthy", "why"]
    assert response.intent == "deployment_triage"
    incident_ = response.result
    assert incident_["state"] == "degraded" and incident_["confirmed_causes"] == []
    assert "image_pull_failure" in {item["code"] for item in incident_["possible_causes"]}
    assert response.evidence[0] == f"{ARGO}/applications/viseca-prod"
    assert all(link.startswith("https://") for link in response.evidence)
    assert any("cannot be explained" in line for line in response.limitations)


def test_structured_triage_intent_never_consults_the_model_and_handles_missing_evidence(monkeypatch):
    classify_as(monkeypatch, None)
    serve(monkeypatch, status=403)
    response = execute_query(query_settings(), QueryRequest(question="triage", intent="deployment_triage",
                                                             application="viseca-prod"))
    assert response.result["state"] == "unknown"
    assert "not authorized" in response.result["unknowns"][0]


def test_triage_rejects_unauthorized_ambiguous_and_mixed_selector_requests(monkeypatch):
    classify_as(monkeypatch, "deployment_triage")
    serve(monkeypatch, fresh())
    settings = query_settings()
    with pytest.raises(QueryError) as denied:
        execute_query(settings, QueryRequest(question="Why is other-app unhealthy?", application="other-app"))
    assert denied.value.status_code == 403
    with pytest.raises(QueryError) as unnamed:
        execute_query(settings, QueryRequest(question="Why is it unhealthy?"))
    assert unnamed.value.status_code == 422
    for extra in ({"digest": "sha256:" + "a" * 64}, {"mr_iid": 5}, {"jira_id": "AGA-1"}, {"project": "team/chart"}):
        with pytest.raises(QueryError) as mixed:
            execute_query(settings, QueryRequest(question="Why is viseca-prod unhealthy?", intent="deployment_triage",
                                                 application="viseca-prod", **extra))
        assert mixed.value.status_code == 422


def test_triage_keywords_are_generic_and_existing_questions_still_route_elsewhere():
    assert _keywords("Why is viseca-prod unhealthy or out of sync?") == ["is", "of", "out", "sync", "unhealthy", "why"]
    assert not {"why", "unhealthy", "degraded", "sync"} & set(_keywords("Which chart version is deployed in viseca-prod?"))
    with pytest.raises(ValidationError):
        QueryRequest(question="x", intent="deployment_triages")


# ---- polling: record an incident only when it meaningfully changes ----

def test_poll_records_only_changed_incidents_and_never_writes_to_git_or_the_cluster(triage_env):
    settings, factory, served = triage_env
    served["application"] = application()
    served["application"]["status"]["reconciledAt"] = datetime.now(timezone.utc).isoformat()
    assert poll_triage(factory, settings) == 1
    assert poll_triage(factory, settings) == 0
    served["application"] = application(health="Degraded")
    served["application"]["status"]["reconciledAt"] = datetime.now(timezone.utc).isoformat()
    assert poll_triage(factory, settings) == 1
    with factory() as session:
        rows = session.scalars(select(AuditEvent).where(AuditEvent.kind == "triage").order_by(AuditEvent.id)).all()
    assert [row.details["incident"]["state"] for row in rows] == ["healthy", "degraded"]
    assert incident_signature(rows[0].details["incident"]) != incident_signature(rows[1].details["incident"])


def test_poll_interval_must_be_off_or_at_least_thirty_seconds():
    assert Settings(triage_poll_seconds=0).triage_poll_seconds == 0
    assert Settings(triage_poll_seconds=30).triage_poll_seconds == 30
    with pytest.raises(ValidationError):
        Settings(triage_poll_seconds=5)


# Found on the live system: while a rollout was progressing, the new pod sat in ImagePullBackOff, but the
# application object listed only the Deployment (Progressing). The failing pod is visible only in the tree.
LIVE_POD = {"kind": "Pod", "name": "canary-7f", "health": {"status": "Degraded", "message":
            'Back-off pulling image "registry.example/app@sha256:' + "0" * 64 + '": ErrImagePull: NotFound'}}


def test_a_failing_pod_in_the_resource_tree_is_not_hidden_by_a_progressing_application():
    app = application(health="Progressing", resources=[{"kind": "Deployment", "name": "canary", "health": {"status": "Progressing"}}])
    result = incident(app, tree={"nodes": [LIVE_POD, {"kind": "Pod", "name": "old", "health": {"status": "Healthy"}}]},
                      rollback_available=True)
    assert result["health_status"] == "Progressing" and result["state"] == "degraded"
    assert "image_pull_failure" in codes(result["possible_causes"]) and result["confirmed_causes"] == []
    assert "wait_and_recheck" not in codes(result["recommended_actions"])
    assert {"inspect_image_reference", "review_draft_rollback"} <= codes(result["recommended_actions"])
    kinds = [item["kind"] for item in result["evidence"]]
    assert "argocd_health_summary" in kinds and any("canary-7f" in item["detail"] for item in result["evidence"])
    # a degraded resource listed in both the application and the tree is reported once
    twice = incident(application(health="Progressing", resources=[LIVE_POD]), tree={"nodes": [LIVE_POD]})
    assert sum(1 for item in twice["evidence"] if item["kind"] == "argocd_resource") == 1


def test_a_progressing_rollout_without_unhealthy_resources_still_just_waits():
    result = incident(application(health="Progressing"), tree={"nodes": [{"kind": "Pod", "name": "p", "health": {"status": "Progressing"}}]})
    assert result["state"] == "progressing" and codes(result["recommended_actions"]) == {"wait_and_recheck"}


def test_worker_reads_the_tree_and_a_failed_tree_read_is_an_unknown_not_a_crash(triage_env):
    settings, factory, served = triage_env
    app = application(health="Progressing")
    app["status"]["reconciledAt"] = datetime.now(timezone.utc).isoformat()
    served["application"], served["tree"] = app, {"nodes": [LIVE_POD]}
    result, _ = run_event(settings, factory)
    assert result["incident"]["state"] == "degraded"
    served["tree_error"] = True
    result, _ = run_event(settings, factory)
    assert result["incident"]["state"] == "progressing"
    assert any("resource tree was not collected" in item for item in result["incident"]["unknowns"])