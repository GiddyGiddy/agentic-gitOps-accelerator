import json

import httpx
import pytest

from app.llm.facts import facts_from_trace
from app.metrics import QUERIES, bucket_for, observe_metrics
from app.risk import assess_trace_risk
from config.settings import Settings

LINKS = [{"link": "merge_request", "stage": "merge_request", "required": True, "status": "verified"}]


def settings(**extra):
    return Settings(metrics_url="https://prometheus.example", **extra)


def answer(value):
    result = [] if value is None else [{"metric": {}, "value": [1.0, str(value)]}]
    return {"status": "success", "data": {"resultType": "vector", "result": result}}


def client_for(handler):
    return httpx.Client(base_url="https://prometheus.example/api/v1/", transport=httpx.MockTransport(handler))


def serving(values):
    seen = []

    def handler(request):
        seen.append(request)
        query = request.url.params["query"]
        for key, value in values.items():
            if QUERIES[key].split("{")[0] in query:
                return httpx.Response(200, json=answer(value))
        return httpx.Response(200, json=answer(None))

    return handler, seen


@pytest.mark.parametrize("name,value,expected", [
    ("error_rate", 0.0, "normal"), ("error_rate", 0.01, "elevated"), ("error_rate", 0.2, "high"),
    ("latency", 0.4, "normal"), ("latency", 2.0, "high"), ("restarts", 0, "normal"), ("restarts", 3, "high"),
])
def test_values_become_coarse_buckets(name, value, expected):
    assert bucket_for(name, value) == expected


def test_nothing_is_called_when_no_source_is_configured():
    assert observe_metrics(Settings(), "helix-staging") is None


def test_fixed_queries_return_only_buckets_never_numbers():
    handler, seen = serving({"error_rate": 0.07, "latency": 0.2, "restarts": 1})
    result = observe_metrics(settings(), "helix-staging", client_for(handler))
    assert result == {"status": "observed", "reason": None,
                      "buckets": {"error_rate": "high", "latency": "normal", "restarts": "elevated"}}
    assert len(seen) == 3 and all(request.method == "GET" for request in seen)
    assert all('app="helix-staging"' in request.url.params["query"] or 'pod=~"helix-staging-' in request.url.params["query"]
               for request in seen)
    assert "0.07" not in json.dumps(result)


def test_a_hostile_application_or_label_name_is_never_substituted_into_a_query():
    handler, seen = serving({})
    for application in ('x"} or vector(1) #', "UPPER", "a b", ""):
        result = observe_metrics(settings(), application, client_for(handler))
        assert result["status"] == "missing"
    result = observe_metrics(settings(metrics_app_label='app"}'), "helix", client_for(handler))
    assert result["status"] == "missing" and seen == []


def test_unreachable_empty_and_malformed_sources_are_missing_not_healthy():
    def down(request):
        raise httpx.ConnectError("down")

    assert observe_metrics(settings(), "helix", client_for(down)) == {
        "status": "missing", "buckets": {}, "reason": "The metrics source could not be read"}
    handler, _ = serving({})
    assert "no samples" in observe_metrics(settings(), "helix", client_for(handler))["reason"]
    for body in ({"status": "error"}, {"status": "success", "data": {"result": [1, 2]}},
                 {"status": "success", "data": {"result": [{"value": ["x"]}]}}):
        result = observe_metrics(settings(), "helix", client_for(lambda r, b=body: httpx.Response(200, json=b)))
        assert result["status"] == "missing"
    nan = observe_metrics(settings(), "helix", client_for(lambda r: httpx.Response(200, json=answer("NaN"))))
    assert nan["status"] == "missing"


def test_a_plain_http_source_is_refused():
    assert observe_metrics(Settings(metrics_url="http://prometheus.example"), "helix")["status"] == "missing"


def test_metrics_add_named_factors_and_a_missing_source_is_an_unknown_input():
    elevated = {"status": "observed", "buckets": {"error_rate": "high", "latency": "elevated", "restarts": "normal"}}
    risk = assess_trace_risk(LINKS, metrics=elevated)
    assert {f["code"]: f["points"] for f in risk["factors"]} == {"metric_error_rate_high": 3, "metric_latency_elevated": 1}
    assert risk["inputs"]["metrics"] == elevated["buckets"] and risk["level"] == "medium"
    missing = assess_trace_risk(LINKS, metrics={"status": "missing", "buckets": {}, "reason": "The metrics source could not be read"})
    assert missing["inputs"]["metrics"] is None and any("could not be read" in line for line in missing["unknown_inputs"])
    assert any("No canary metrics source is configured" in line for line in assess_trace_risk(LINKS)["unknown_inputs"])


def test_metric_buckets_reach_the_model_only_as_coded_facts():
    risk = assess_trace_risk(LINKS, metrics={"status": "observed", "buckets": {"error_rate": "high"}})
    facts = facts_from_trace({"overall": {"status": "verified"}, "links": LINKS, "risk": risk})
    assert "metric:error_rate:high" in facts.facts
