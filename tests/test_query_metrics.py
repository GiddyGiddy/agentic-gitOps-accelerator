from datetime import datetime, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app import query_metrics
from app.agents import query_agent
from app.agents.query_agent import QueryContext, QueryError, QueryRequest, QueryResponse, apply_context, execute_query
from app.llm.models import QueryIntentOutput
from app.risk_calibration import calibration_report
from app.storage.db import create_database
from app.storage.migrate import migrate
from app.storage.models import AuditEvent, TraceDeployment
from config.settings import Settings

MR_CONTEXT = QueryContext(mr_iid=22)


def settings(**extra):
    return Settings(
        query_enabled=True, query_secret="query-only", query_applications="viseca-prod",
        query_projects="team/chart", gitlab_url="https://gitlab.example", gitlab_token="gitlab-token",
        argocd_url="https://argo.example", argocd_token="argo-token", traceability_jira_prefixes="GVH",
        llm_azure_endpoint="https://example.openai.azure.com", llm_model="deployment",
        llm_azure_auth="api_key", llm_azure_api_key="model-token", **extra,
    )


@pytest.fixture
def factory(tmp_path):
    url = f"sqlite:///{tmp_path / 'metrics.db'}"
    migrate(url)
    return create_database(url)[1]


def stub_model(monkeypatch, mapping):
    """mapping: tuple of keywords -> QueryIntentOutput; an unknown keyword set fails the test."""
    class Provider:
        def classify_query(self, keywords, slots=()):
            return mapping[tuple(keywords)]

        def close(self):
            pass

    monkeypatch.setattr("app.agents.query_agent.create_provider", lambda _: Provider())


def trace_response():
    return QueryResponse(
        intent="full_traceability", observed_at=datetime.now(timezone.utc), evidence=[], limitations=[],
        result={"project": "team/chart", "anchor": {"field": "mr_iid", "value": 22}, "filters": {},
                "outcome": "resolved", "overall": {"status": "verified", "through": "bundle",
                                                   "required_stages": [], "blocking": []},
                "links": [], "candidates": []})


# ---- follow-up questions reuse the previous answer, visibly ----


def test_context_cannot_hold_two_trace_anchors():
    with pytest.raises(ValidationError):
        QueryContext(mr_iid=22, commit_sha="a" * 40)


def test_a_follow_up_inherits_the_previous_anchor_and_says_so():
    request, assumption = apply_context(settings(), QueryRequest(question="and its bundle?", context=MR_CONTEXT))
    assert (request.mr_iid, request.through, request.intent) == (22, "bundle", "full_traceability")
    assert assumption.startswith("Assumed merge request 22 from your previous answer")


def test_the_furthest_stage_named_wins_and_an_application_in_context_is_kept():
    context = QueryContext(mr_iid=22, application="viseca-prod")
    request, _ = apply_context(settings(), QueryRequest(question="and is it running?", context=context))
    assert (request.through, request.application) == ("runtime", "viseca-prod")


def test_an_application_context_answers_it_questions_about_that_environment():
    request, assumption = apply_context(
        settings(), QueryRequest(question="why is it unhealthy?", context=QueryContext(application="viseca-prod")))
    assert request.application == "viseca-prod" and request.intent is None and "viseca-prod" in assumption


@pytest.mark.parametrize("question", [
    "Trace MR 30 and its bundle",                  # names its own identifier
    "Which chart version is deployed?",             # not a follow-up
    "and its bundle?",                              # explicit fields win (checked below)
])
def test_context_never_overrides_what_the_question_or_request_names(question):
    request = QueryRequest(question=question, context=MR_CONTEXT, **({"mr_iid": 5} if "bundle?" in question else {}))
    same, assumption = apply_context(settings(), request)
    assert same is request and assumption is None


def test_a_health_question_is_never_turned_into_a_trace_and_a_changed_reading_keeps_its_context():
    context = QueryContext(mr_iid=22, application="viseca-prod")
    request, _ = apply_context(settings(), QueryRequest(question="and is it running and unhealthy?", context=context))
    assert (request.application, request.intent, request.mr_iid) == ("viseca-prod", None, None)
    changed, assumption = apply_context(
        settings(), QueryRequest(question="and its bundle?", context=context, intent="deployment_triage"))
    assert changed.application == "viseca-prod" and changed.intent == "deployment_triage" and assumption


def test_a_follow_up_without_context_or_with_an_explicit_intent_is_untouched():
    for request in (QueryRequest(question="and its bundle?"),
                    QueryRequest(question="and its bundle?", context=MR_CONTEXT, intent="deployed_version")):
        assert apply_context(settings(), request) == (request, None)


def test_execute_query_runs_the_follow_up_as_a_trace_and_labels_the_assumption(monkeypatch, factory):
    seen = []

    def trace(settings_, request, *args):
        seen.append(request)
        return trace_response()

    monkeypatch.setattr("app.agents.trace_query.trace_query", trace)
    response = execute_query(settings(), QueryRequest(question="and its bundle?", context=MR_CONTEXT), factory)
    assert (seen[0].mr_iid, seen[0].through) == (22, "bundle")
    assert response.assumption and response.interpretation.endswith("(from your previous answer)")


# ---- the interpretation can be changed ----


def test_answers_offer_the_other_readings_that_have_what_they_need(monkeypatch, factory):
    monkeypatch.setattr(query_agent, "_deployed_version", lambda *a: QueryResponse(
        intent="deployed_version", observed_at=datetime.now(timezone.utc), evidence=[], limitations=[],
        result={"application": "viseca-prod", "chart_version": None, "unavailable_reason": "t", "sync_status": None,
                "health_status": None, "comparison_revision": None, "reconciled_at": None,
                "reconciliation_fresh": False, "deployment_matches_sync": False,
                "last_deployment_revision": None, "last_deployed_at": None}))
    response = execute_query(settings(), QueryRequest(question="viseca-prod?", intent="deployed_version"), factory)
    assert [item["intent"] for item in response.alternatives] == ["deployment_triage", "full_traceability"]
    monkeypatch.setattr("app.agents.trace_query.trace_query", lambda *a: trace_response())
    by_mr = execute_query(settings(), QueryRequest(question="x", mr_iid=22, intent="full_traceability"), factory)
    assert by_mr.alternatives == []  # triage and version need an application the request does not have


# ---- measurement: outcomes are logged without the question text ----


def test_outcomes_are_audited_without_the_question_or_identifiers_and_summarised(monkeypatch, factory):
    stub_model(monkeypatch, {})
    execute_query(settings(), QueryRequest(question="viseca-prod?"), factory)            # clarification
    for question in ("hello there", "Roll back viseca-prod"):                              # unsupported
        with pytest.raises(QueryError):
            execute_query(settings(), QueryRequest(question=question), factory)
    with pytest.raises(QueryError):                                                        # rejected, not unsupported
        execute_query(settings(), QueryRequest(question="x", intent="deployed_version", application="other"), factory)
    with factory() as session:
        rows = session.scalars(select(AuditEvent).where(AuditEvent.kind == "query_outcome")).all()
        assert [row.details["outcome"] for row in rows] == ["clarification", "unsupported", "unsupported", "rejected"]
        dump = str([row.details for row in rows])
        assert "viseca-prod" not in dump and "hello" not in dump and rows[0].details["slots"] == ["APPLICATION"]
        report = query_metrics.query_report(session)
    assert report["sampled"] == 4 and report["unsupported_rate"] == 0.5 and report["clarification_rate"] == 0.25
    assert dict(report["unsupported_keyword_sets"]) == {"<no keywords>": 1, "roll": 1}


# ---- the curated question set ----


def test_the_curated_question_set_is_well_formed_and_covers_every_outcome():
    cases = query_metrics.load_cases()
    expected = {case["expect"] for case in cases}
    assert expected >= {"deployed_version", "deployment_triage", "full_traceability", "branch_comparison",
                        "jira_fix", "release_origin", "clarification", "unsupported"}


def test_evaluation_measures_accuracy_clarification_and_unsupported_rates(monkeypatch):
    stub_model(monkeypatch, {
        ("chart", "deployed", "in", "is", "version", "which"): QueryIntentOutput(intent="deployed_version"),
        ("changed", "what"): QueryIntentOutput(intent="deployed_version"),
    })
    cases = [
        {"question": "Which chart version is deployed in {APP}?", "expect": "deployed_version"},
        {"question": "What changed?", "expect": "branch_comparison"},
        {"question": "{APP}?", "expect": "clarification"},
        {"question": "Roll back {APP}", "expect": "unsupported"},
        {"question": "Which chart contains {JIRA}?", "expect": "jira_fix"},
    ]
    no_jira = settings().model_copy(update={"traceability_jira_prefixes": ""})
    report = query_metrics.evaluate_questions(no_jira, cases, pace=0)
    assert report["evaluated"] == 4 and report["skipped_for_missing_configuration"] == 1
    assert report["intent_accuracy"] == 0.75 and report["clarification_rate"] == 0.25
    assert report["unsupported_rate"] == 0.25
    assert report["misses"] == [{"question": "What changed?", "expected": "branch_comparison", "got": "deployed_version"}]


# ---- calibration evidence ----


def test_evaluation_retries_a_transient_provider_failure_once_and_names_persistent_ones(monkeypatch):
    pauses = []
    monkeypatch.setattr(query_metrics.time, "sleep", pauses.append)
    calls = {"n": 0}

    class Provider:
        def classify_query(self, keywords, slots=()):
            calls["n"] += 1
            if keywords == ["changed", "what"] or calls["n"] > 1:
                raise RuntimeError("rate limited")
            return QueryIntentOutput(intent="deployed_version")

        def close(self):
            pass

    monkeypatch.setattr("app.agents.query_agent.create_provider", lambda _: Provider())
    cases = [{"question": "Which chart version is deployed in {APP}?", "expect": "deployed_version"},
             {"question": "What changed?", "expect": "branch_comparison"}]
    report = query_metrics.evaluate_questions(settings(), cases)
    assert report["errors"] == 1 and report["intent_accuracy"] == 0.5
    assert report["misses"] == [{"question": "What changed?", "expected": "branch_comparison", "got": "error:RuntimeError"}]
    assert calls["n"] == 3  # one answer, then the failing question twice
    # a pause before every question after the first, and a longer one before the retry
    assert pauses == [query_metrics.EVALUATION_PACE_SECONDS, query_metrics.RETRY_PAUSE_SECONDS]


def test_calibration_reports_profiles_but_refuses_to_call_a_few_deployments_enough(factory):
    with factory.begin() as session:
        for event_id, health in enumerate(("Healthy", "Degraded", "Healthy", None), start=1):
            session.add(TraceDeployment(
                source="s", event_id=event_id, project_id=1, job_id=1, application="viseca-prod", chart_version="1",
                repository="r", artifact_path="p", sync_status="Synced", health_status=health,
                evidence_sha256="0" * 64, bundle_status="approved", config_revision_match="match",
                runtime_image_match="match"))
    with factory() as session:
        report = calibration_report(session)
    assert (report["deployments_recorded"], report["deployments_with_health"]) == (4, 3)
    assert report["ready_to_calibrate"] is False
    (profile,) = report["profiles"]
    assert (profile["n"], profile["not_healthy"], profile["enough_data"]) == (3, 1, False)
    assert report["history_factor"]["after_unhealthy"] == {"n": 1, "not_healthy_rate": 0.0}
    assert report["history_factor"]["enough_data"] is False
