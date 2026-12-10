"""Typed advisory facts: the model explains a closed set of enum facts and must cite them.

The facts are built in code from the deterministic result. They are drawn from a closed vocabulary
(link names, statuses, states, cause codes), so a fact can never carry free text, an identifier, a
path or a URL. The model returns commentary plus ``cites``; an output that cites a fact it was not
given, or that contains identifier-like text, is rejected and the deterministic result stands alone.
"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agents.diff_profile import AREAS
from app.agents.signals import ALL_SIGNALS
from app.metrics import METRIC_NAMES
from app.agents.triage_agent import CORROBORATED, SIGNAL_CAUSES
from app.risk import LINK_LABELS

STATUSES = ("verified", "claimed", "unknown", "conflicting")
LEVELS = ("low", "medium", "high", "unknown")
STATES = ("healthy", "out_of_sync", "degraded", "progressing", "missing", "unknown")
# Derived from the incident builder's own tables so a new cause can never fall outside the vocabulary
# (a fact outside it would silently disable commentary for that incident).
POSSIBLE_CAUSES = (
    "image_pull_failure", "image_referenced_by_tag", "argocd_reported_error", "sync_operation_failed",
    "resources_absent", "live_state_differs", "container_log_errors",
    *(cause for cause, _, _ in SIGNAL_CAUSES.values()),
)
CONFIRMED_CAUSES = ("revision_differs_from_approved", *(SIGNAL_CAUSES[code][0] for code in CORROBORATED))
ENVIRONMENTS = ("production", "other", "unclassified")
AGES = ("fresh", "recent", "old")
HISTORIES = ("clean", "unhealthy", "thin")
CHANGE_SIZES = ("small", "medium", "large")
INCIDENT_BUCKETS = ("none", "some", "repeated")
METRIC_BUCKETS = ("normal", "elevated", "high")
MAX_FACTS = 24
IDENTIFIER_LIKE = re.compile(r"https?://|sha256|\b[0-9a-f]{7,}\b", re.IGNORECASE)
# Recommendations are checks for a reviewer, never actions or process changes; the prompt asks for this
# and this pattern enforces the clearest violations. It is a floor, not a complete policy.
ACTION_VERBS = re.compile(
    r"\b(?:deploy|redeploy\w*|roll\s*back|rollback|approve|merge|promote|bypass\w*|skip\w*|increas\w*|decreas\w*|"
    r"reduc\w*|rais(?:e|es|ing)|lower\w*|adopt\w*|introduc\w*|automat\w*|enabl\w*|disabl\w*|change\s+the)\b",
    re.IGNORECASE,
)


def _vocabulary(task: str) -> frozenset[str]:
    if task == "traceability":
        facts = {f"overall:{status}" for status in STATUSES} | {f"risk:{level}" for level in LEVELS}
        facts |= {f"link:{name}:{status}" for name in LINK_LABELS for status in STATUSES}
        facts |= {f"env:{value}" for value in ENVIRONMENTS} | {f"age:{value}" for value in AGES}
        facts |= {f"history:{value}" for value in HISTORIES}
        facts |= {f"change:{value}" for value in CHANGE_SIZES} | {f"area:{value}" for value in AREAS}
        facts |= {f"incidents:{value}" for value in INCIDENT_BUCKETS}
        facts |= {f"metric:{name}:{value}" for name in METRIC_NAMES for value in METRIC_BUCKETS}
        return frozenset(facts)
    facts = {f"state:{state}" for state in STATES} | {f"risk:{level}" for level in LEVELS}
    facts |= {f"env:{value}" for value in ENVIRONMENTS}
    facts |= {f"possible:{code}" for code in POSSIBLE_CAUSES} | {f"confirmed:{code}" for code in CONFIRMED_CAUSES}
    facts |= {"unknown:missing_evidence", "unknown:stale_evidence"} | {f"signal:{code}" for code in ALL_SIGNALS}
    return frozenset(facts)


class FactsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    task: Literal["traceability", "triage"]
    facts: tuple[str, ...] = Field(min_length=1, max_length=MAX_FACTS)

    @model_validator(mode="after")
    def validate_facts(self):
        if len(set(self.facts)) != len(self.facts) or not set(self.facts) <= _vocabulary(self.task):
            raise ValueError("Facts must be unique members of the closed vocabulary")
        return self


class Recommendation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=300)
    cites: list[str] = Field(min_length=1, max_length=MAX_FACTS)


class FactsOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    summary: str = Field(min_length=1, max_length=600)
    cites: list[str] = Field(min_length=1, max_length=MAX_FACTS)
    recommendations: list[Recommendation] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def validate_text(self):
        if IDENTIFIER_LIKE.search(" ".join([self.summary, *(item.text for item in self.recommendations)])):
            raise ValueError("Commentary must not contain URLs or identifiers")
        if any(ACTION_VERBS.search(item.text) for item in self.recommendations):
            raise ValueError("Recommendations must be checks, not actions or process changes")
        return self


def check_citations(facts: FactsInput, output: FactsOutput) -> FactsOutput:
    """Every statement (the summary and each recommendation) must cite supplied facts only."""
    supplied = set(facts.facts)
    if not set(output.cites) <= supplied or any(not set(item.cites) <= supplied for item in output.recommendations):
        raise ValueError("Commentary cites a fact that was not supplied")
    return output


def facts_from_trace(result: dict) -> FactsInput | None:
    risk = result.get("risk") or {}
    facts = [f"overall:{result.get('overall', {}).get('status', 'unknown')}", f"risk:{risk.get('level', 'unknown')}"]
    for link in result.get("links", []):
        if link.get("required") and link.get("link") in LINK_LABELS:
            facts.append(f"link:{link['link']}:{link.get('status')}")
    inputs = risk.get("inputs") or {}
    facts += [f"{prefix}:{inputs[key]}" for prefix, key in (
        ("env", "environment"), ("age", "age"), ("history", "history"), ("change", "change_size"),
        ("incidents", "incidents")) if inputs.get(key)]
    facts += [f"area:{area}" for area in inputs.get("change_areas") or []]
    facts += [f"metric:{name}:{value}" for name, value in sorted((inputs.get("metrics") or {}).items())]
    return _typed("traceability", facts)


def facts_from_incident(incident: dict) -> FactsInput | None:
    risk = incident.get("risk") or {}
    facts = [f"state:{incident.get('state', 'unknown')}", f"risk:{risk.get('level', 'unknown')}"]
    if (risk.get("inputs") or {}).get("environment"):
        facts.append(f"env:{risk['inputs']['environment']}")
    facts += [f"possible:{cause.get('code')}" for cause in incident.get("possible_causes", [])]
    facts += [f"confirmed:{cause.get('code')}" for cause in incident.get("confirmed_causes", [])]
    facts += [f"signal:{code}" for code in sorted({item.get("code") for item in incident.get("signals", [])})]
    statuses = {item.get("status") for item in incident.get("evidence", [])}
    facts += [f"unknown:{status}_evidence" for status in ("missing", "stale") if status in statuses]
    return _typed("triage", facts)


def _typed(task: str, facts: list[str]) -> FactsInput | None:
    try:
        return FactsInput(task=task, facts=tuple(dict.fromkeys(facts)))  # type: ignore[arg-type]
    except ValueError:
        return None
