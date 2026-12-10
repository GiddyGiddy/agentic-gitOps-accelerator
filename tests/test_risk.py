from app.risk import RUBRIC_VERSION, age_bucket, assess_incident_risk, assess_trace_risk, environment_class


def link(name, status, required=True):
    return {"link": name, "stage": name, "required": required, "status": status}


FULL = ("merge_request", "merge_approval", "source_commit", "image_publication", "bundle", "deployment", "runtime")


def test_fully_verified_chain_is_low_risk_with_no_factors():
    risk = assess_trace_risk([link(name, "verified") for name in FULL])
    assert risk["level"] == "low" and risk["score"] == 0 and risk["factors"] == []
    assert risk["rubric_version"] == RUBRIC_VERSION and risk["calibration"] == "judgment"


def test_any_conflicting_required_link_is_high_regardless_of_score():
    links = [link(name, "verified") for name in FULL]
    links[-1] = link("runtime", "conflicting")
    risk = assess_trace_risk(links)
    assert risk["level"] == "high"
    assert [factor["code"] for factor in risk["factors"]] == ["runtime_conflicting"]


def test_unapproved_bundle_and_unknown_deployment_raise_risk_to_medium_or_higher():
    links = [link(name, "verified") for name in FULL]
    links[4] = link("bundle", "claimed")
    assert assess_trace_risk(links)["level"] == "medium"
    links[5] = link("deployment", "unknown")
    risk = assess_trace_risk(links)
    assert risk["level"] == "high" and risk["score"] == 6


def test_links_outside_the_requested_stage_are_ignored():
    links = [link("merge_request", "verified"), link("bundle", "unknown", required=False)]
    assert assess_trace_risk(links)["level"] == "low"


def test_no_resolved_chain_is_unknown_not_low():
    risk = assess_trace_risk([])
    assert risk["level"] == "unknown" and risk["unknown_inputs"]


def test_assessment_is_reproducible():
    links = [link("bundle", "claimed"), link("runtime", "unknown")]
    assert assess_trace_risk(links) == assess_trace_risk([dict(item) for item in links])


def verified():
    return [link(name, "verified") for name in FULL]


def test_production_and_unhealthy_history_and_old_evidence_each_add_a_named_factor():
    risk = assess_trace_risk(verified(), environment="production", age="old", history=["Degraded", "Healthy", "Healthy"])
    assert {factor["code"]: factor["points"] for factor in risk["factors"]} == {
        "environment_production": 1, "evidence_old": 1, "recent_deployments_unhealthy": 2}
    assert risk["level"] == "medium" and risk["inputs"] == {
        "environment": "production", "age": "old", "history": "unhealthy",
        "change_size": None, "change_areas": [], "incidents": None, "metrics": None}
    two = assess_trace_risk(verified(), history=["Degraded", "Progressing", "Healthy"])
    assert two["factors"][0]["points"] == 4 and "2 of the last 3" in two["factors"][0]["summary"]


def profile(size="small", areas=("docs",), files=1, added=3, removed=1):
    return {"complete": True, "size": size, "files": files, "lines_added": added, "lines_removed": removed,
            "areas": list(areas)}


def test_change_size_and_runtime_areas_add_named_factors_and_docs_only_changes_add_none():
    docs = assess_trace_risk(verified(), change=profile())
    assert docs["factors"] == [] and docs["level"] == "low" and docs["inputs"]["change_size"] == "small"
    big = assess_trace_risk(verified(), change=profile("large", ("deployment", "application_code"), 12, 400, 50))
    assert {f["code"]: f["points"] for f in big["factors"]} == {"change_large": 2, "change_touches_runtime_config": 1}
    assert "12 file(s), 450 line(s)" in big["factors"][0]["summary"]
    assert assess_trace_risk(verified(), change=profile("medium", ("tests",)))["score"] == 1


def test_an_unprofiled_or_incomplete_change_is_an_unknown_input_never_a_small_change():
    for change, text in ((None, "not profiled"), ({"complete": False, "size": None, "areas": []}, "incomplete diff")):
        risk = assess_trace_risk(verified(), change=change)
        assert risk["inputs"]["change_size"] is None and any(text in line for line in risk["unknown_inputs"])
        assert not any(f["code"].startswith("change_") for f in risk["factors"])


def test_recent_incidents_are_weighed_and_no_triage_records_is_unknown_not_clean():
    assert [f["code"] for f in assess_trace_risk(verified(), degraded_recently=1)["factors"]] == ["recent_incidents_some"]
    repeated = assess_trace_risk(verified(), degraded_recently=3)
    assert repeated["factors"][0]["points"] == 3 and "3 time(s)" in repeated["factors"][0]["summary"]
    assert assess_trace_risk(verified(), degraded_recently=0)["inputs"]["incidents"] == "none"
    unknown = assess_trace_risk(verified(), degraded_recently=None)
    assert unknown["inputs"]["incidents"] is None and any("incident history is unknown" in l for l in unknown["unknown_inputs"])


def test_clean_history_adds_nothing_and_thin_history_is_disclosed_not_penalised():
    clean = assess_trace_risk(verified(), history=["Healthy"] * 3)
    assert clean["level"] == "low" and clean["inputs"]["history"] == "clean"
    thin = assess_trace_risk(verified(), history=["Healthy"])
    assert thin["level"] == "low" and any("thin" in line for line in thin["unknown_inputs"])


def test_change_size_is_reported_as_an_unknown_input_never_guessed():
    assert any("Change size" in line for line in assess_trace_risk(verified())["unknown_inputs"])


def test_environment_class_distinguishes_unconfigured_from_other():
    assert environment_class("a", frozenset()) == "unclassified"
    assert environment_class("a", frozenset({"b"})) == "other"
    assert environment_class("b", frozenset({"b"})) == "production"


def test_age_buckets():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 9, tzinfo=timezone.utc)
    assert [age_bucket(now - delta, now) for delta in (timedelta(minutes=5), timedelta(hours=5), timedelta(days=3))] == [
        "fresh", "recent", "old"]
    assert age_bucket(None) is None


def test_production_raises_an_unhealthy_incident_but_not_a_healthy_one():
    assert assess_incident_risk(incident("healthy"), environment="production")["level"] == "low"
    assert assess_incident_risk(incident("out_of_sync"), environment="production")["score"] == 3


def incident(state, confirmed=(), evidence=(), unknowns=()):
    return {"state": state, "confirmed_causes": list(confirmed), "evidence": list(evidence), "unknowns": list(unknowns)}


def test_incident_risk_levels():
    assert assess_incident_risk(incident("healthy"))["level"] == "low"
    assert assess_incident_risk(incident("out_of_sync"))["level"] == "medium"
    assert assess_incident_risk(incident("degraded"))["level"] == "high"
    confirmed = [{"code": "revision_mismatch", "summary": "Argo is on another revision"}]
    assert assess_incident_risk(incident("out_of_sync", confirmed))["level"] == "high"


def test_incident_without_any_observation_is_unknown_and_stale_evidence_is_disclosed():
    missing = assess_incident_risk(incident("unknown", evidence=[{"status": "missing"}], unknowns=["Argo unreachable"]))
    assert missing["level"] == "unknown" and missing["unknown_inputs"] == ["Argo unreachable"]
    stale = assess_incident_risk(incident("healthy", evidence=[{"status": "stale"}]))
    assert stale["level"] == "low" and "stale" in stale["unknown_inputs"][0]
