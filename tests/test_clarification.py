from datetime import datetime, timezone

import pytest

from app.agents import query_agent
from app.agents.query_agent import QueryError, QueryRequest, QueryResponse, execute_query
from app.llm.models import QueryIntentOutput
from config.settings import Settings

SHA = "3e9f46230f7f60ffb838f7100d03220b73dffdb0"


def settings():
    return Settings(
        query_enabled=True, query_secret="query-only", query_applications="viseca-prod",
        query_projects="team/chart", gitlab_url="https://gitlab.example", gitlab_token="gitlab-token",
        argocd_url="https://argo.example", argocd_token="argo-token",
        llm_azure_endpoint="https://example.openai.azure.com", llm_model="deployment",
        llm_azure_auth="api_key", llm_azure_api_key="model-token",
    )


def provider(monkeypatch, output=None):
    calls = []

    class Provider:
        def classify_query(self, keywords, slots=()):
            calls.append((keywords, slots))
            if output is None:
                raise AssertionError("the model must not be consulted")
            return output

        def close(self):
            pass

    monkeypatch.setattr("app.agents.query_agent.create_provider", lambda settings: Provider())
    return calls


def options(response):
    return [item["intent"] for item in response.result["options"]]


def test_a_bare_application_name_asks_what_to_find_out_without_consulting_the_model(monkeypatch):
    provider(monkeypatch)
    response = execute_query(settings(), QueryRequest(question="viseca-prod?"))
    assert response.intent == "clarification" and response.interpretation is None
    assert options(response) == ["deployed_version", "deployment_triage", "full_traceability"]
    assert response.evidence == []


def test_a_bare_commit_offers_only_the_trace(monkeypatch):
    provider(monkeypatch)
    assert options(execute_query(settings(), QueryRequest(question=SHA))) == ["full_traceability"]


def test_a_question_without_keywords_or_identifiers_is_still_rejected(monkeypatch):
    provider(monkeypatch)
    with pytest.raises(QueryError) as error:
        execute_query(settings(), QueryRequest(question="hello there"))
    assert error.value.status_code == 422


def test_two_plausible_readings_become_buttons_and_the_model_only_saw_slot_types(monkeypatch):
    calls = provider(monkeypatch, QueryIntentOutput(intent="deployed_version", alternative="deployment_triage"))
    response = execute_query(settings(), QueryRequest(question="Is viseca-prod deployed and healthy?"))
    assert options(response) == ["deployed_version", "deployment_triage"]
    assert calls[0][1] == ("APPLICATION",)
    assert "viseca-prod" not in str(calls)


def test_an_alternative_that_needs_an_identifier_the_question_lacks_is_dropped_not_guessed(monkeypatch):
    provider(monkeypatch, QueryIntentOutput(intent="branch_comparison", alternative="deployment_triage"))
    monkeypatch.setattr(query_agent, "_compare", lambda *args: QueryResponse(
        intent="branch_comparison", observed_at=datetime.now(timezone.utc),
        result={"project": "team/chart", "from_ref": "a", "to_ref": "b", "changes": [], "incomplete": False},
        evidence=[], limitations=[]))
    response = execute_query(settings(), QueryRequest(question="What changed between a and b, or is it unhealthy?"))
    assert response.intent == "branch_comparison"
    assert "keywords" in response.interpretation


def test_an_explicit_intent_skips_the_model_and_is_shown_as_the_users_choice(monkeypatch):
    provider(monkeypatch)
    seen = []

    def deployed(settings_, application, projects):
        seen.append(application)
        return QueryResponse(
            intent="deployed_version", observed_at=datetime.now(timezone.utc), evidence=[], limitations=[],
            result={"application": application, "chart_version": None, "unavailable_reason": "test",
                    "sync_status": None, "health_status": None, "comparison_revision": None,
                    "reconciled_at": None, "reconciliation_fresh": False, "deployment_matches_sync": False,
                    "last_deployment_revision": None, "last_deployed_at": None})

    monkeypatch.setattr(query_agent, "_deployed_version", deployed)
    response = execute_query(settings(), QueryRequest(question="viseca-prod?", intent="deployed_version"))
    assert seen == ["viseca-prod"]
    assert response.interpretation == "Understood as: Which chart version is deployed? (from your selection)"
