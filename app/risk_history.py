"""Read the audited triage incidents of an application for the risk rubric."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.risk import INCIDENT_WINDOW
from app.storage.models import AuditEvent

MAX_ROWS = 500


def recent_degraded_count(session: Session, application: str, now: datetime | None = None) -> int | None:
    """How many audited triage incidents of the application were degraded within the window.

    The poller audits only incidents that changed, so this counts times the application was seen to
    become degraded, not minutes spent degraded. None means no triage record exists at all (triage was
    never running for it), which the rubric treats as unknown rather than as a clean history.
    """
    rows = session.scalars(
        select(AuditEvent).where(AuditEvent.kind == "triage", AuditEvent.reference == application)
        .order_by(AuditEvent.id.desc()).limit(MAX_ROWS)
    ).all()
    if not rows:
        return None
    cutoff = (now or datetime.now(timezone.utc)) - INCIDENT_WINDOW
    count = 0
    for row in rows:
        created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc)
        if created < cutoff:
            break
        incident = row.details.get("incident") if isinstance(row.details, dict) else None
        if isinstance(incident, dict) and incident.get("state") == "degraded":
            count += 1
    return count
