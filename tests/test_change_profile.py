from datetime import datetime, timedelta, timezone

import pytest

from app.agents.diff_profile import area_of, profile_changes, size_bucket
from app.llm.facts import facts_from_trace
from app.risk import assess_trace_risk
from app.risk_history import recent_degraded_count
from app.storage.db import create_database
from app.storage.migrate import migrate
from app.storage.models import AuditEvent


@pytest.mark.parametrize("path,area", [
    (".gitlab-ci.yml", "ci"), (".github/workflows/ci.yml", "ci"), ("Dockerfile", "ci"),
    ("deploy/helm/chart/values-prod.yaml", "values"), ("charts/app/Chart.yaml", "chart"),
    ("deployment/web.yaml", "deployment"), ("deploy/helm/x/templates/svc.yaml", "deployment"),
    ("tests/test_a.py", "tests"), ("docs/guide.md", "docs"), ("README.md", "docs"),
    ("app/main.py", "application_code"), ("assets/logo.png", "other"),
])
def test_files_map_to_one_area_with_runtime_areas_taking_precedence(path, area):
    assert area_of(path) == area


def test_size_buckets_use_files_and_lines():
    assert size_bucket(1, 10) == "small" and size_bucket(3, 50) == "small"
    assert size_bucket(4, 10) == "medium" and size_bucket(2, 300) == "medium"
    assert size_bucket(11, 10) == "large" and size_bucket(1, 301) == "large"


def test_a_profile_keeps_counts_and_areas_but_never_the_diff():
    secret = "password: hunter2"
    changes = [
        {"new_path": "deployment/values.yaml", "old_path": "deployment/values.yaml",
         "diff": f"--- a\n+++ b\n@@\n-old\n+new\n+{secret}\n context\n"},
        {"new_path": "docs/a.md", "old_path": None, "diff": "+one\n"},
        "not a change", {"new_path": None, "old_path": "removed.txt", "diff": 5},
    ]
    result = profile_changes(changes)
    assert result == {"complete": True, "size": "small", "files": 3, "lines_added": 3, "lines_removed": 1,
                      "areas": ["docs", "values"]}
    assert "hunter2" not in str(result)


# ---- indexing ----


@pytest.fixture
def factory(tmp_path):
    url = f"sqlite:///{tmp_path / 'incidents.db'}"
    migrate(url)
    return create_database(url)[1]


def triage_event(session, application, state, age=timedelta(0)):
    session.add(AuditEvent(kind="triage", reference=application,
                           details={"status": "triaged", "incident": {"state": state}},
                           created_at=datetime.now(timezone.utc) - age))


def test_recent_degraded_incidents_are_counted_within_the_window_only(factory):
    with factory.begin() as session:
        triage_event(session, "helix", "degraded", timedelta(days=10))
        triage_event(session, "helix", "healthy", timedelta(days=3))
        triage_event(session, "helix", "degraded", timedelta(days=2))
        triage_event(session, "helix", "healthy", timedelta(days=1))
        triage_event(session, "helix", "degraded", timedelta(hours=1))
        triage_event(session, "other", "degraded")
    with factory() as session:
        assert recent_degraded_count(session, "helix") == 2
        assert recent_degraded_count(session, "other") == 1


def test_one_degraded_episode_with_several_records_counts_once(factory):
    with factory.begin() as session:
        for hours, state in ((9, "healthy"), (8, "degraded"), (7, "degraded"), (6, "degraded"),
                             (5, "healthy"), (4, "degraded"), (3, "degraded")):
            triage_event(session, "helix", state, timedelta(hours=hours))
    with factory() as session:
        assert recent_degraded_count(session, "helix") == 2


def test_no_triage_records_at_all_is_unknown_not_zero(factory):
    with factory() as session:
        assert recent_degraded_count(session, "never-triaged") is None
    with factory.begin() as session:
        triage_event(session, "quiet", "healthy", timedelta(days=30))
    with factory() as session:
        assert recent_degraded_count(session, "quiet") == 0


def test_change_and_incident_facts_reach_the_model_as_codes_only():
    links = [{"link": "merge_request", "stage": "merge_request", "required": True, "status": "verified"}]
    change = {"complete": True, "size": "large", "files": 20, "lines_added": 500, "lines_removed": 5,
              "areas": ["deployment", "values"]}
    risk = assess_trace_risk(links, change=change, degraded_recently=2)
    facts = facts_from_trace({"overall": {"status": "verified"}, "links": links, "risk": risk})
    assert {"change:large", "area:deployment", "area:values", "incidents:repeated"} <= set(facts.facts)
    assert "20" not in "".join(facts.facts) and "500" not in "".join(facts.facts)
