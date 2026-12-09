"""Evidence for calibrating the rubric weights, without changing them.

``trace_deployments`` records the sync and health seen after each deployment. This report groups those
deployments by the evidence profile they had and shows how often each group was not healthy, plus whether
an unhealthy previous deployment of the same application predicts an unhealthy next one (the basis of the
history factor). It refuses to call anything calibrated until there is enough data, because a handful of
staging deployments says nothing about weights.
"""

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.storage.models import TraceDeployment

MIN_PROFILE_SAMPLES = 30
MIN_TOTAL_SAMPLES = 100


def _unhealthy(health: str | None) -> bool | None:
    return None if health is None else health != "Healthy"


def _rate(unhealthy: int, total: int) -> float | None:
    return round(unhealthy / total, 3) if total else None


def calibration_report(session: Session) -> dict:
    rows = session.scalars(select(TraceDeployment).order_by(TraceDeployment.id)).all()
    observed = [row for row in rows if _unhealthy(row.health_status) is not None]

    profiles: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    after_unhealthy = [0, 0]
    after_healthy = [0, 0]
    previous: dict[tuple, bool] = {}
    for row in observed:
        bad = _unhealthy(row.health_status)
        key = (row.bundle_status, row.config_revision_match, row.runtime_image_match)
        profiles[key][0] += 1
        profiles[key][1] += bad
        series = (row.source, row.application)
        if series in previous:
            bucket = after_unhealthy if previous[series] else after_healthy
            bucket[0] += 1
            bucket[1] += bad
        previous[series] = bad

    return {
        "deployments_recorded": len(rows), "deployments_with_health": len(observed),
        "ready_to_calibrate": len(observed) >= MIN_TOTAL_SAMPLES,
        "profiles": [
            {"bundle_status": key[0], "config_revision_match": key[1], "runtime_image_match": key[2],
             "n": counts[0], "not_healthy": counts[1], "not_healthy_rate": _rate(counts[1], counts[0]),
             "enough_data": counts[0] >= MIN_PROFILE_SAMPLES}
            for key, counts in sorted(profiles.items(), key=lambda item: -item[1][0])
        ],
        "history_factor": {
            "after_unhealthy": {"n": after_unhealthy[0], "not_healthy_rate": _rate(after_unhealthy[1], after_unhealthy[0])},
            "after_healthy": {"n": after_healthy[0], "not_healthy_rate": _rate(after_healthy[1], after_healthy[0])},
            "enough_data": min(after_unhealthy[0], after_healthy[0]) >= MIN_PROFILE_SAMPLES,
        },
        "note": (
            f"Rubric weights stay judgment until at least {MIN_TOTAL_SAMPLES} deployments with a health reading exist "
            f"and each profile has {MIN_PROFILE_SAMPLES}. Small groups are shown so they are not mistaken for evidence."
        ),
    }
