"""Measure how well natural-language routing works, without storing what people typed.

Each query leaves an ``query_outcome`` audit event holding only the outcome, the intent, the allowlisted
keywords the classifier saw and the *kinds* of identifier present, never the question text or any
identifier value. ``query_report`` turns those into answer, clarification and unsupported rates and lists
the keyword sets that were refused, which is the evidence for extending the lexicon. ``evaluate_questions``
runs a curated question set through the real classifier to measure intent accuracy.
"""

import logging
import time
from collections import Counter
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.storage.models import AuditEvent
from config.settings import Settings

logger = logging.getLogger(__name__)

OUTCOME_KIND = "query_outcome"
UNSUPPORTED_MESSAGE = "Question is unsupported or ambiguous"
QUESTION_SET = Path(__file__).resolve().parent.parent / "config" / "question_set.yaml"
PLACEHOLDERS = {"{SHA}": "a" * 40, "{MR}": "22", "{DIGEST}": "sha256:" + "b" * 64}
EVALUATION_PACE_SECONDS = 1.5
RETRY_PAUSE_SECONDS = 15


def _outcome(status: int, message: str | None, response) -> str:
    if response is not None:
        return "clarification" if response.intent == "clarification" else "answered"
    if status == 422 and message == UNSUPPORTED_MESSAGE:
        return "unsupported"
    return "error" if status >= 500 else "rejected"


def record_outcome(settings: Settings, factory: sessionmaker[Session] | None, request, response,
                   status: int, message: str | None) -> None:
    if factory is None:
        return
    from app.agents.query_agent import _keywords, _slots
    try:
        if request.intent:
            basis = "selection"
        elif request.context is not None:
            basis = "context"
        else:
            basis = "keywords"
        with factory.begin() as session:
            session.add(AuditEvent(kind=OUTCOME_KIND, reference=(response.intent if response else "none"), details={
                "outcome": _outcome(status, message, response), "intent": response.intent if response else None,
                "status": status, "basis": basis, "keywords": _keywords(request.question),
                "slots": list(_slots(settings, request.question, request)),
            }))
    except Exception as exc:
        logger.warning("Query outcome audit failed (%s)", type(exc).__name__)


def query_report(session: Session, limit: int = 2000) -> dict:
    rows = session.scalars(
        select(AuditEvent).where(AuditEvent.kind == OUTCOME_KIND).order_by(AuditEvent.id.desc()).limit(limit)
    ).all()
    outcomes = Counter(row.details.get("outcome") for row in rows)
    total = len(rows)

    def rate(name: str) -> float | None:
        return round(outcomes.get(name, 0) / total, 3) if total else None

    refused = Counter(
        " ".join(row.details.get("keywords") or ["<no keywords>"])
        for row in rows if row.details.get("outcome") == "unsupported"
    )
    return {
        "sampled": total, "outcomes": dict(outcomes), "answered_rate": rate("answered"),
        "clarification_rate": rate("clarification"), "unsupported_rate": rate("unsupported"),
        "by_intent": dict(Counter(row.details.get("intent") for row in rows if row.details.get("intent"))),
        "unsupported_keyword_sets": refused.most_common(10),
        "note": "A high unsupported or clarification rate points at lexicon or wording gaps; it does not measure correctness (use the curated question set for that).",
    }


def load_cases(path: Path = QUESTION_SET) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list) or not all(
        isinstance(item, dict) and isinstance(item.get("question"), str) and isinstance(item.get("expect"), str)
        for item in cases
    ):
        raise ValueError("The question set must hold cases with a question and an expected outcome")
    return cases


def _render(settings: Settings, text: str) -> str | None:
    applications = sorted(item.strip() for item in settings.query_applications.split(",") if item.strip())
    prefixes = [item.strip() for item in settings.traceability_jira_prefixes.split(",") if item.strip()]
    values = dict(PLACEHOLDERS)
    if applications:
        values["{APP}"] = applications[0]
    if prefixes:
        values["{JIRA}"] = f"{prefixes[0]}-1"
    for key, value in values.items():
        text = text.replace(key, value)
    return None if "{" in text else text


def evaluate_questions(settings: Settings, cases: list[dict], pace: float = EVALUATION_PACE_SECONDS) -> dict:
    """Run each curated question through the real routing step (no handlers, nothing is looked up).

    Questions are paced because the model deployment is rate limited and may be shared; a limited call is
    retried once after a longer pause and, if it still fails, reported by error type, not as a routing miss.
    """
    results: Counter = Counter()
    misses: list[dict] = []
    skipped = 0
    for index, case in enumerate(cases):
        question = _render(settings, case["question"])
        if question is None:
            skipped += 1
            continue
        if index and pace:
            time.sleep(pace)
        got = _route(settings, question, pace)
        results[got] += 1
        results["correct"] += got == case["expect"]
        if got != case["expect"]:
            misses.append({"question": case["question"], "expected": case["expect"], "got": got})
    errors = sum(count for name, count in results.items() if name.startswith("error:"))
    total = sum(results[name] for name in set(results) - {"correct"})
    return {
        "evaluated": total, "skipped_for_missing_configuration": skipped, "errors": errors,
        "intent_accuracy": round(results["correct"] / total, 3) if total else None,
        "clarification_rate": round(results["clarification"] / total, 3) if total else None,
        "unsupported_rate": round(results["unsupported"] / total, 3) if total else None,
        "misses": misses,
    }


def _route(settings: Settings, question: str, pace: float = EVALUATION_PACE_SECONDS) -> str:
    """The routing outcome for one question; a transient provider failure is retried once and named."""
    from app.agents.query_agent import QueryError, QueryRequest, _resolve_intent
    for attempt in range(2):
        try:
            intent, clarification = _resolve_intent(settings, QueryRequest(question=question))
            return "clarification" if clarification is not None else intent
        except QueryError as exc:
            return "unsupported" if exc.message == UNSUPPORTED_MESSAGE else f"error:{exc.status_code}"
        except Exception as exc:
            if attempt:
                return f"error:{type(exc).__name__}"
            time.sleep(RETRY_PAUSE_SECONDS if pace else 0)
    return "error:unreachable"
