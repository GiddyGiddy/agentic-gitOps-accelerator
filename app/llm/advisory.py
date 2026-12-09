import logging
from collections import Counter

from azure.core.exceptions import AzureError
from openai import OpenAIError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.llm.facts import FactsInput, facts_from_incident, facts_from_trace
from app.llm.models import AdvisoryInput
from app.llm.providers import create_provider
from app.storage.models import AuditEvent
from config.settings import Settings

logger = logging.getLogger(__name__)

COMMENTARY_LABEL = "Model commentary on the deterministic result above; it is not a verdict and changes nothing."
SHADOW_KIND = "advisory_shadow"


def generate_advisory(settings: Settings, advisory: AdvisoryInput) -> dict:
    try:
        provider = create_provider(settings)
        try:
            output = provider.generate(advisory)
        finally:
            provider.close()
    except (OpenAIError, AzureError, ValueError) as exc:
        logger.warning("Model advisory failed (%s); deterministic result retained", type(exc).__name__)
        return {"status": "failed", "error": f"Model advisory failed ({type(exc).__name__})"}
    return {"status": "generated", "content": output.model_dump()}


def explain_facts(settings: Settings, facts: FactsInput) -> dict:
    """Commentary on typed facts; any provider, validation or citation failure drops the commentary."""
    try:
        provider = create_provider(settings)
        try:
            output = provider.explain_facts(facts)
        finally:
            provider.close()
    except (OpenAIError, AzureError, ValueError) as exc:
        logger.warning("Model commentary failed (%s); deterministic result retained", type(exc).__name__)
        return {"status": "failed", "error": f"Model commentary failed ({type(exc).__name__})"}
    return {"status": "generated", "content": output.model_dump()}


def _facts_for(response) -> tuple[FactsInput | None, str]:
    result = response.result
    if response.intent == "full_traceability" and result.get("outcome") == "resolved":
        anchor = result.get("anchor", {})
        return facts_from_trace(result), f"{anchor.get('field')}:{anchor.get('value')}"
    if response.intent == "deployment_triage":
        return facts_from_incident(result), str(result.get("application", ""))
    return None, ""


def commentary_for(settings: Settings, response, factory: sessionmaker[Session] | None) -> dict | None:
    """Add model commentary per GITOPS_ADVISORY_MODE; the deterministic answer is never changed.

    off: nothing. shadow: generate and audit, but return nothing. visible: also return it, labelled.
    """
    if settings.advisory_mode == "off":
        return None
    facts, reference = _facts_for(response)
    if facts is None:
        return None
    outcome = explain_facts(settings, facts)
    if factory is not None:
        risk = (response.result.get("risk") or {}).get("level")
        try:
            with factory.begin() as session:
                session.add(AuditEvent(kind=SHADOW_KIND, reference=reference[:256], details={
                    "mode": settings.advisory_mode, "intent": response.intent, "task": facts.task,
                    "facts": list(facts.facts), "risk": risk, **outcome,
                }))
        except Exception as exc:
            logger.warning("Advisory audit write failed (%s)", type(exc).__name__)
    if settings.advisory_mode != "visible" or outcome["status"] != "generated":
        return None
    return {"label": COMMENTARY_LABEL, "facts": list(facts.facts), **outcome["content"]}


def shadow_report(session: Session, limit: int = 1000) -> dict:
    """Summarise recorded commentary so it can be reviewed before it is made visible."""
    rows = session.scalars(
        select(AuditEvent).where(AuditEvent.kind == SHADOW_KIND).order_by(AuditEvent.id.desc()).limit(limit)
    ).all()
    status = Counter(row.details.get("status") for row in rows)
    by_task = Counter(row.details.get("task") for row in rows)
    generated = [row.details for row in rows if row.details.get("status") == "generated"]
    cited = [len(item["content"]["cites"]) for item in generated]
    return {
        "sampled": len(rows), "by_status": dict(status), "by_task": dict(by_task),
        "failure_rate": round(status.get("failed", 0) / len(rows), 3) if rows else None,
        "mean_cited_facts": round(sum(cited) / len(cited), 2) if cited else None,
        "note": "Counts show whether commentary is well formed and grounded; they do not show it is useful or correct. Review samples by hand.",
    }
