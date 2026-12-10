import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import triage
from app.agents.signals import ALL_SIGNALS, classify_events, classify_log_lines
from app.agents.triage_agent import CORROBORATED, SIGNAL_CAUSES, build_incident
from app.llm.facts import facts_from_incident
from app.tools.argocd_client import ArgoCDClient
from config.settings import Settings

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
REVISION = "a" * 40
ARGO = "https://argocd.example"


def application(health="Degraded"):
    return {
        "spec": {"source": {"repoURL": "https://github.com/org/repo.git", "targetRevision": REVISION}},
        "status": {"sync": {"status": "Synced", "revision": REVISION}, "health": {"status": health},
                   "reconciledAt": (NOW - timedelta(minutes=2)).isoformat(), "resources": [],
                   "summary": {"images": ["registry.example/app@sha256:" + "c" * 64]}},
    }


def pod(name="web-1", message="", status="Degraded", uid="uid-1"):
    return {"kind": "Pod", "name": name, "namespace": "argocd-observed", "uid": uid,
            "health": {"status": status, **({"message": message} if message else {})}}


def event(reason, message, kind="Warning", count=1, name="web-1", stamp=None):
    return {"type": kind, "reason": reason, "message": message, "count": count,
            "lastTimestamp": (stamp or NOW - timedelta(minutes=1)).isoformat(),
            "involvedObject": {"kind": "Pod", "name": name}}


def report(*signals, status="observed", latest=None, source="events", reason=None):
    body = {"status": status, "signals": list(signals), "latest": latest or (NOW - timedelta(minutes=1)).isoformat()}
    if reason:
        body["reason"] = reason
    return {"pods": 1, source: body}


def incident(signals=None, tree_message="", health="Degraded"):
    return build_incident("helix-staging", application(health), argocd_url=ARGO, now=NOW,
                          expected_revision=REVISION, tree={"nodes": [pod(message=tree_message)]}, signals=signals)


def codes(items):
    return {item["code"] for item in items}


# ---- classification: codes only, never the text ----


@pytest.mark.parametrize("reason,message,expected", [
    ("Failed", 'Failed to pull image "registry/app@sha256:0": rpc error: code = NotFound desc = not found', "image_not_found"),
    ("Failed", "Failed to pull image: unauthorized: authentication required", "image_pull_unauthorized"),
    ("BackOff", 'Back-off pulling image "registry/app:1"', "image_pull_backoff"),
    ("BackOff", "Back-off restarting failed container web in pod web-1", "container_crash_loop"),
    ("OOMKilling", "Memory cgroup out of memory: Killed process 1", "container_oom_killed"),
    ("Unhealthy", "Readiness probe failed: HTTP probe failed with statuscode: 503", "probe_failed"),
    ("FailedScheduling", "0/3 nodes are available: 3 Insufficient memory.", "scheduling_failed"),
    ("FailedMount", "MountVolume.SetUp failed for volume data", "volume_mount_failed"),
    ("Failed", 'Error: configmap "settings" not found', "container_config_missing"),
    ("FailedCreate", "pods is forbidden: exceeded quota: compute", "quota_exceeded"),
])
def test_events_become_one_code_each(reason, message, expected):
    (found,) = classify_events([event(reason, message)])
    assert (found["code"], found["source"], found["object"]) == (expected, "events", "Pod/web-1")


def test_only_warning_events_count_counts_add_up_and_no_text_is_kept():
    secret_looking = "Failed to pull image: unauthorized token=abc123 password=hunter2"
    found = classify_events([
        event("Pulling", "Pulling image", kind="Normal"), event("Failed", secret_looking, count=3),
        event("Failed", secret_looking, count=2), event("Failed", "something unrelated happened"), "not an event"])
    assert [(item["code"], item["count"]) for item in found] == [("image_pull_unauthorized", 5)]
    assert "hunter2" not in json.dumps(found) and "message" not in found[0]


def test_log_lines_become_counts_per_code_and_the_lines_are_dropped():
    lines = ["dial tcp 10.0.0.1:5432: connect: connection refused", "connection refused again", "ok",
             "open /data: permission denied token=hunter2", "Traceback (most recent call last):"]
    found = classify_log_lines(lines, "web-1")
    assert {(item["code"], item["count"]) for item in found} == {
        ("log_connection_refused", 2), ("log_permission_denied", 1), ("log_exception", 1)}
    assert "hunter2" not in json.dumps(found) and all(item["source"] == "logs" for item in found)


# ---- the incident: two sources confirm, one source only suggests ----


def test_an_image_pull_signal_is_confirmed_only_when_the_resource_tree_agrees():
    signal = {"code": "image_not_found", "source": "events", "object": "Pod/web-1", "count": 2}
    both = incident(report(signal), tree_message="ErrImagePull: not found")
    assert codes(both["confirmed_causes"]) == {"image_not_found_reported"}
    assert "registry itself was not checked" in both["confirmed_causes"][0]["basis"]
    assert both["risk"]["level"] == "high"
    only_events = incident(report(signal), tree_message="")
    assert codes(only_events["confirmed_causes"]) == set()
    assert "image_not_found_reported" in codes(only_events["possible_causes"])
    assert "inspect_image_reference" in codes(only_events["recommended_actions"])


def test_other_signals_are_possible_causes_with_a_check_to_do():
    for code, (cause, _, (action, _)) in SIGNAL_CAUSES.items():
        if code in CORROBORATED:
            continue
        result = incident(report({"code": code, "source": "events", "object": "Pod/web-1", "count": 1}))
        assert cause in codes(result["possible_causes"]) and cause not in codes(result["confirmed_causes"])
        assert action in codes(result["recommended_actions"])


def test_events_are_labelled_observed_and_their_expiry_is_disclosed_even_when_there_are_none():
    result = incident(report())
    assert [item["kind"] for item in result["evidence"]][-1] == "kubernetes_events"
    assert result["evidence"][-1]["status"] == "observed"
    assert any("about an hour" in line for line in result["unknowns"])
    assert "Kubernetes events were read" in result["limitations"][1]
    assert "registry state was not checked" in result["limitations"][1]


def test_missing_events_are_reported_as_unknown_not_as_no_problem():
    result = incident(report(status="missing", reason="The Argo CD reader credential is not authorized to read Kubernetes events"))
    assert result["evidence"][-1]["status"] == "missing"
    assert "not authorized" in result["unknowns"][-1]
    assert "cannot be explained" in result["limitations"][1]  # the original limitation stands


def test_old_events_are_marked_stale():
    old = (NOW - timedelta(hours=2)).isoformat()
    signal = {"code": "container_crash_loop", "source": "events", "object": "Pod/web-1", "count": 9}
    result = incident(report(signal, latest=old))
    assert result["evidence"][-1]["status"] == "stale"
    assert any("newest Kubernetes event is older" in line for line in result["unknowns"])


def test_log_patterns_become_one_possible_cause_that_names_only_the_codes():
    signal = {"code": "log_connection_refused", "source": "logs", "object": "Pod/web-1", "count": 4}
    result = incident(report(signal, source="logs"))
    (cause,) = [item for item in result["possible_causes"] if item["code"] == "container_log_errors"]
    assert "log_connection_refused" in cause["basis"] and "review_container_evidence" in codes(result["recommended_actions"])
    assert result["evidence"][-1]["kind"] == "container_logs"


def test_every_cause_and_signal_the_builder_can_emit_is_inside_the_fact_vocabulary():
    # a fact outside the vocabulary would silently drop the commentary for that incident
    for code in SIGNAL_CAUSES:
        for tree_message in ("", "ErrImagePull OOMKilled"):
            result = incident(report({"code": code, "source": "events", "object": "Pod/web-1", "count": 1}),
                              tree_message=tree_message)
            assert facts_from_incident(result) is not None, (code, tree_message)
    log = incident(report(*({"code": code, "source": "logs", "object": "Pod/p", "count": 1}
                            for code in ALL_SIGNALS if code.startswith("log_")), source="logs"))
    facts = facts_from_incident(log)
    assert facts is not None and "signal:log_exception" in facts.facts


# ---- collection ----


class FakeArgo:
    calls: list = []
    events: dict = {}
    logs: dict = {}
    fail: dict = {}

    def __init__(self, *args):
        pass

    def resource_events(self, name, namespace, resource, uid):
        FakeArgo.calls.append(("events", resource))
        if "events" in FakeArgo.fail:
            raise FakeArgo.fail["events"]
        return FakeArgo.events.get(resource, [])

    def pod_logs(self, name, namespace, pod_name, tail_lines=50):
        FakeArgo.calls.append(("logs", pod_name, tail_lines))
        if "logs" in FakeArgo.fail:
            raise FakeArgo.fail["logs"]
        return FakeArgo.logs.get(pod_name, [])

    def close(self):
        pass


@pytest.fixture
def argo(monkeypatch):
    FakeArgo.calls, FakeArgo.events, FakeArgo.logs, FakeArgo.fail = [], {}, {}, {}
    monkeypatch.setattr(triage, "ArgoCDClient", FakeArgo)
    return FakeArgo


def settings(**extra):
    return Settings(argocd_url=ARGO, argocd_token="reader", **extra)


def status_error(code):
    return httpx.HTTPStatusError("x", request=httpx.Request("GET", ARGO), response=httpx.Response(code))


def test_only_unhealthy_pods_with_identity_are_read_and_at_most_three(argo):
    nodes = [pod(f"bad-{i}", uid=f"u{i}") for i in range(5)] + [
        pod("fine", status="Healthy"), {"kind": "Deployment", "name": "d", "health": {"status": "Degraded"}},
        {"kind": "Pod", "name": "no-uid", "namespace": "n", "health": {"status": "Degraded"}}]
    assert [item["name"] for item in triage.unhealthy_pods({"nodes": nodes})] == ["bad-0", "bad-1", "bad-2"]
    assert triage.unhealthy_pods(None) == [] and triage.unhealthy_pods({"nodes": [pod(status="Healthy")]}) == []


def test_events_are_collected_classified_and_logs_stay_off_by_default(argo):
    argo.events = {"web-1": [event("Failed", "Failed to pull image: not found", count=2)]}
    result = triage.observe_signals(settings(), "helix-staging", {"nodes": [pod()]})
    assert result["events"]["status"] == "observed"
    assert [(s["code"], s["count"]) for s in result["events"]["signals"]] == [("image_not_found", 2)]
    assert "logs" not in result and [call[0] for call in argo.calls] == ["events"]


def test_nothing_is_collected_when_nothing_is_unhealthy_or_collection_is_off(argo):
    assert triage.observe_signals(settings(), "a", {"nodes": [pod(status="Healthy")]}) is None
    assert triage.observe_signals(settings(triage_collect_events=False), "a", {"nodes": [pod()]}) is None
    assert triage.observe_signals(settings(), "a", None) is None
    assert argo.calls == []


def test_a_forbidden_or_unreachable_events_read_is_reported_missing_not_raised(argo):
    argo.fail = {"events": status_error(403)}
    result = triage.observe_signals(settings(), "a", {"nodes": [pod()]})
    assert result["events"] == {"status": "missing", "reason": "The Argo CD reader credential is not authorized to read Kubernetes events"}
    argo.fail = {"events": httpx.ConnectError("down")}
    assert "could not return" in triage.observe_signals(settings(), "a", {"nodes": [pod()]})["events"]["reason"]


def test_logs_are_read_only_when_enabled_and_only_classified_codes_survive(argo):
    argo.logs = {"web-1": ["connection refused to db", "password=hunter2 permission denied"]}
    result = triage.observe_signals(settings(triage_collect_logs=True, triage_log_tail_lines=20), "a", {"nodes": [pod()]})
    assert ("logs", "web-1", 20) in argo.calls
    assert {s["code"] for s in result["logs"]["signals"]} == {"log_connection_refused", "log_permission_denied"}
    assert "hunter2" not in json.dumps(result)


def test_unavailable_logs_are_missing_with_an_honest_reason(argo):
    argo.fail = {"logs": status_error(400)}
    result = triage.observe_signals(settings(triage_collect_events=False, triage_collect_logs=True), "a", {"nodes": [pod()]})
    assert result["logs"]["status"] == "missing" and "never started" in result["logs"]["reason"]


def test_a_container_with_no_log_lines_is_missing_not_clean(argo):
    # Seen live: Argo CD answers 200 with an empty stream for a pod stuck in ImagePullBackOff
    argo.logs = {"web-1": []}
    result = triage.observe_signals(settings(triage_collect_events=False, triage_collect_logs=True), "a", {"nodes": [pod()]})
    assert result["logs"]["status"] == "missing"


def test_incident_for_collects_signals_only_after_a_successful_observation(argo, monkeypatch):
    argo.events = {"web-1": [event("BackOff", "Back-off restarting failed container")]}
    monkeypatch.setattr(triage, "observe_application", lambda s, a: (application(), {"nodes": [pod()]}, None))
    result = triage.incident_for(None, settings(), "helix-staging")
    assert [s["code"] for s in result["signals"]] == ["container_crash_loop"]
    assert "container_crash_loop" in codes(result["possible_causes"])
    monkeypatch.setattr(triage, "observe_application", lambda s, a: (None, None, "unreachable"))
    argo.calls.clear()
    triage.incident_for(None, settings(), "helix-staging")
    assert argo.calls == []


def test_a_changed_signal_changes_the_polled_incident_signature(argo):
    base = incident(report())
    changed = incident(report({"code": "probe_failed", "source": "events", "object": "Pod/web-1", "count": 1}))
    assert triage.incident_signature(base) != triage.incident_signature(changed)


# ---- the Argo CD client ----


def client_for(handler):
    argo_client = ArgoCDClient(ARGO, "reader")
    argo_client.client = httpx.Client(base_url=ARGO + "/api/v1/", transport=httpx.MockTransport(handler))
    return argo_client


def test_the_client_reads_events_with_the_resource_identity_and_validates_the_shape():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"items": [event("Failed", "x")]})

    items = client_for(handler).resource_events("helix-staging", "ns", "web-1", "uid-1")
    assert len(items) == 1 and seen[0].method == "GET"
    assert dict(seen[0].url.params) == {"resourceNamespace": "ns", "resourceName": "web-1", "resourceUID": "uid-1"}
    assert client_for(lambda r: httpx.Response(200, json={})).resource_events("a", "n", "p", "u") == []
    with pytest.raises(ValueError):
        client_for(lambda r: httpx.Response(200, json={"items": "no"})).resource_events("a", "n", "p", "u")
    with pytest.raises(httpx.HTTPStatusError):
        client_for(lambda r: httpx.Response(403)).resource_events("a", "n", "p", "u")


def test_the_client_reads_a_bounded_number_of_log_lines_and_skips_garbage():
    stream = "\n".join([json.dumps({"result": {"content": f"line {i}"}}) for i in range(500)] + ["not json"])
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text=stream)

    lines = client_for(handler).pod_logs("helix-staging", "ns", "web-1", tail_lines=999)
    assert len(lines) == 200 and lines[0] == "line 0"
    params = dict(seen[0].url.params)
    assert params["tailLines"] == "200" and params["follow"] == "false" and params["podName"] == "web-1"
    assert client_for(lambda r: httpx.Response(200, text='garbage\n{"result":{"content":"ok"}}')).pod_logs("a", "n", "p") == ["ok"]
