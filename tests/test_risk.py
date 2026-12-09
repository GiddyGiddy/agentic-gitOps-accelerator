from app.risk import RUBRIC_VERSION, assess_incident_risk, assess_trace_risk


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
