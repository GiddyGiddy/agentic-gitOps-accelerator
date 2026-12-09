import pytest
from sqlalchemy import select

from app.agents.query_agent import QueryResponse
from app.llm import advisory
from app.llm.facts import FactsInput, FactsOutput, check_citations, facts_from_incident, facts_from_trace
from app.risk import assess_incident_risk, assess_trace_risk
from app.storage.db import create_database
from app.storage.migrate import migrate
from app.storage.models import AuditEvent
from config.settings import Settings

LINKS = [
    {"link": "merge_request", "stage": "merge_request", "required": True, "status": "verified"},
    {"link": "bundle", "stage": "bundle", "required": True, "status": "claimed"},
    {"link": "chart_build", "stage": "context", "required": False, "status": "verified"},
]


def trace_result():
    return {"outcome": "resolved", "anchor": {"field": "mr_iid", "value": 22}, "overall": {"status": "claimed"},
            "links": LINKS, "risk": assess_trace_risk(LINKS)}


def incident():
    value = {"application": "helix-staging", "state": "degraded", "confirmed_causes": [],
             "possible_causes": [{"code": "image_pull_failure"}], "evidence": [{"status": "stale"}], "unknowns": []}
    value["risk"] = assess_incident_risk(value)
    return value


def response(intent, result):
    return QueryResponse.model_construct(intent=intent, result=result, evidence=[], limitations=[])


def test_facts_come_from_a_closed_vocabulary_and_never_carry_free_text():
    facts = facts_from_trace(trace_result())
    assert facts.facts == ("overall:claimed", "risk:medium", "link:merge_request:verified", "link:bundle:claimed",
                           "env:unclassified")
    assert set(facts_from_incident(incident()).facts) >= {"state:degraded", "possible:image_pull_failure", "unknown:stale_evidence"}
    for bad in (("link:bundle:claimed", "link:bundle:claimed"), ("sha256:abc",), ("state:degraded",)):
        with pytest.raises(ValueError):
            FactsInput(task="traceability", facts=bad)


def statement(text="The bundle is claimed.", cites=("link:bundle:claimed",)):
    return {"text": text, "cites": list(cites)}


def test_commentary_must_cite_only_supplied_facts_per_statement_and_contain_no_identifiers():
    facts = FactsInput(task="traceability", facts=("overall:claimed", "link:bundle:claimed"))
    good = FactsOutput(summary="The bundle is claimed.", recommendations=[statement()], cites=["link:bundle:claimed"])
    assert check_citations(facts, good) is good
    with pytest.raises(ValueError):
        check_citations(facts, good.model_copy(update={"cites": ["link:runtime:verified"]}))
    with pytest.raises(ValueError):
        check_citations(facts, FactsOutput(summary="s", cites=["overall:claimed"],
                                           recommendations=[statement(cites=["link:runtime:verified"])]))
    with pytest.raises(ValueError):
        FactsOutput(summary="s", cites=["overall:claimed"], recommendations=[statement(cites=[])])
    for text in ("See https://evil.example", "Commit deadbeef1 is bad", "digest sha256 mismatch"):
        with pytest.raises(ValueError):
            FactsOutput(summary=text, recommendations=[statement()], cites=["overall:claimed"])


def test_recommendations_must_be_checks_not_actions_or_process_changes():
    for text in ("Consider increasing deployment frequency to improve history", "Deploy again to confirm",
                 "Roll back the release", "Approve the bundle", "Enable automated promotion"):
        with pytest.raises(ValueError):
            FactsOutput(summary="s", cites=["overall:claimed"], recommendations=[statement(text=text)])
    for text in ("Confirm the approved bundle matches the deployment.", "Investigate why recent deployments were unhealthy.",
                 "Check the deployment history for the environment."):
        assert FactsOutput(summary="s", cites=["overall:claimed"], recommendations=[statement(text=text)])


def test_new_rubric_inputs_become_typed_facts():
    risk = assess_trace_risk(LINKS, environment="production", age="old", history=["Degraded", "Healthy", "Healthy"])
    facts = facts_from_trace({**trace_result(), "risk": risk})
    assert {"env:production", "age:old", "history:unhealthy"} <= set(facts.facts)


def test_provider_sends_only_fact_codes_and_retries_once_on_an_uncited_answer(monkeypatch):
    import json

    import httpx

    from app.llm.providers import create_provider
    bodies = []
    contents = iter([
        '{"summary":"s","cites":["overall:claimed"],"recommendations":[{"text":"r","cites":["link:runtime:verified"]}]}',
        '{"summary":"s","cites":["overall:claimed"],"recommendations":[{"text":"r","cites":["overall:claimed"]}]}',
    ])

    def handle(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "t", "object": "chat.completion", "created": 1, "model": "t",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": next(contents)}}]})

    original = httpx.Client

    class MockClient(original):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("app.llm.providers.httpx.Client", MockClient)
    provider = create_provider(Settings(llm_azure_endpoint="https://example.openai.azure.com", llm_model="m",
                                        llm_azure_auth="api_key", llm_azure_api_key="k"))
    facts = FactsInput(task="traceability", facts=("overall:claimed",))
    try:
        assert provider.explain_facts(facts).cites == ["overall:claimed"]
    finally:
        provider.close()
    assert len(bodies) == 2
    assert json.loads(bodies[0]["messages"][1]["content"]) == {"facts": ["overall:claimed"], "task": "traceability"}


@pytest.fixture
def factory(tmp_path):
    url = f"sqlite:///{tmp_path / 'advisory.db'}"
    migrate(url)
    return create_database(url)[1]


def fake_model(monkeypatch, outcome):
    seen = []

    def explain(settings, facts):
        seen.append(facts)
        return outcome

    monkeypatch.setattr(advisory, "explain_facts", explain)
    return seen


GENERATED = {"status": "generated", "content": {
    "summary": "s", "cites": ["overall:claimed"], "recommendations": [{"text": "r", "cites": ["overall:claimed"]}]}}


def test_off_never_calls_the_model_and_shadow_audits_without_returning_commentary(monkeypatch, factory):
    seen = fake_model(monkeypatch, GENERATED)
    answer = response("full_traceability", trace_result())
    assert advisory.commentary_for(Settings(advisory_mode="off"), answer, factory) is None and seen == []
    assert advisory.commentary_for(Settings(advisory_mode="shadow"), answer, factory) is None
    with factory() as session:
        rows = session.scalars(select(AuditEvent).where(AuditEvent.kind == "advisory_shadow")).all()
        assert len(rows) == 1 and rows[0].reference == "mr_iid:22" and rows[0].details["risk"] == "medium"
        assert advisory.shadow_report(session)["by_status"] == {"generated": 1}


def test_visible_returns_labelled_commentary_and_failures_leave_the_answer_alone(monkeypatch, factory):
    fake_model(monkeypatch, GENERATED)
    shown = advisory.commentary_for(Settings(advisory_mode="visible"), response("deployment_triage", incident()), factory)
    assert shown["label"] == advisory.COMMENTARY_LABEL and shown["cites"] == ["overall:claimed"]
    fake_model(monkeypatch, {"status": "failed", "error": "Model commentary failed (ValueError)"})
    assert advisory.commentary_for(Settings(advisory_mode="visible"), response("deployment_triage", incident()), factory) is None
    with factory() as session:
        report = advisory.shadow_report(session)
    assert report["by_status"] == {"generated": 1, "failed": 1} and report["failure_rate"] == 0.5


def test_unresolved_traces_and_other_intents_get_no_commentary(monkeypatch, factory):
    seen = fake_model(monkeypatch, GENERATED)
    ambiguous = {**trace_result(), "outcome": "ambiguous"}
    assert advisory.commentary_for(Settings(advisory_mode="visible"), response("full_traceability", ambiguous), factory) is None
    assert seen == []
