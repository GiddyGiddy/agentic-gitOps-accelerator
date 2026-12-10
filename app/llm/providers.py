import json
import logging
from collections.abc import Callable
from contextlib import ExitStack
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from azure.identity import ManagedIdentityCredential, WorkloadIdentityCredential, get_bearer_token_provider
from openai import OpenAI
from pydantic import ValidationError

from app.llm.facts import FactsInput, FactsOutput, check_citations
from app.llm.models import AdvisoryInput, AdvisoryOutput, QueryIntentOutput
from config.settings import Settings

logger = logging.getLogger(__name__)

FACTS_PROMPT = (
    "You are a GitOps advisory assistant. The user message is JSON with a task and a list of facts. "
    "Each fact is a code such as link:bundle:claimed, overall:unknown or state:degraded; you receive only codes, "
    "never repository content. Meanings: link:<name>:<status> is the evidence status of one step of a change's "
    "path (verified means independently corroborated, claimed means declared but not verified, unknown means "
    "no evidence either way, conflicting means observations contradict it); overall:<status> is the combined "
    "status of the required steps; risk:<level> is the level a fixed rubric computed (you must not recompute or "
    "change it); env:production|other|unclassified is the environment class from configuration (other means "
    "configured as not production, unclassified means not configured); age:fresh|recent|old is how long ago the "
    "deployment was last observed (under one hour, under a day, over a day), not the age of the system; "
    "history:clean|unhealthy|thin describes the last three recorded deployments of that environment "
    "(thin means fewer than three are recorded, not that changes are rare); change:small|medium|large is the "
    "size of the merge request's diff and area:<name> a kind of file it touches (deployment, values, chart and "
    "ci change what runs; docs and tests do not); incidents:none|some|repeated is how often the environment was "
    "seen degraded in the last seven days; metric:<name>:normal|elevated|high is a coarse reading of the "
    "environment's canary (error_rate, latency, restarts) against fixed judgment thresholds, absent when no "
    "metrics are available; state:<state> is the observed "
    "health of an application; possible:<code> is an unconfirmed hypothesis and confirmed:<code> a proven cause; "
    "signal:<code> is a category of Kubernetes warning event or log pattern seen on an unhealthy pod (a "
    "symptom that points somewhere, not proof of the root cause; log_* codes are counts of classified patterns); "
    "unknown:missing_evidence and unknown:stale_evidence mean evidence was absent or out of date. "
    "Write brief commentary for a human reviewer. Do not restate facts without adding meaning: say what the "
    "facts imply and what to check next, and when everything is verified and risk is low say so plainly and "
    "recommend only a light follow-up. Every recommendation must be a check a reviewer can do now (look at, "
    "confirm, compare, investigate); never advise changing process, tooling, policy or deployment frequency, "
    "never recommend increasing or reducing activity to improve a measure, and never recommend deploying, "
    "rolling back, approving, merging or promoting. Use only the supplied facts: do not invent "
    "names, versions, identifiers, URLs, causes or results, do not state a cause as confirmed unless a "
    "confirmed: fact says so, and do not tell anyone to bypass policy or deploy. Return JSON with exactly "
    "three fields: summary (string, at most 600 characters), cites (the exact fact codes the summary relies "
    "on, at least one) and recommendations (1 to 3 objects, each with text, at most 300 characters, and cites, "
    "the exact fact codes that recommendation relies on, at least one). A statement without a supplied fact "
    "to cite must not be written."
)

SYSTEM_PROMPT = (
    "You are a GitOps advisory assistant. The user message contains only predefined finding "
    "categories, not source material. Explain the categories generally without inventing "
    "specific repositories, paths, tenants, versions, jobs, or results. Provide advice for "
    "human review, not instructions to bypass policy or perform deployments. "
    "Return JSON with exactly two fields: summary (a nonempty string of at most 1200 characters) "
    "and recommendations (an array of 1 to 4 nonempty strings, each at most 400 characters)."
)

CLASSIFY_PROMPT = (
    "Classify the supplied unordered generic keywords as exactly one of "
    "deployed_version (which chart version is deployed or running in an environment), "
    "branch_comparison (what changed between two branches, tags or refs, for example keywords such as "
    "between, changed, diff, compare), jira_fix (which chart contains a fix for a Jira ticket), "
    "release_origin (planned release or emergency hotfix), "
    "full_traceability (trace a change through its lifecycle or evidence chain: merge request, approval, "
    "commit, image, release bundle, deployment or runtime; questions about who approved or whether a specific "
    "merge request, commit or digest was merged, built, bundled, deployed or is running belong here when the slots "
    "contain MERGE_REQUEST, COMMIT_SHA or DIGEST), "
    "deployment_triage (why an application is unhealthy, degraded, failing or out of sync), or unsupported. "
    "A plain question about which chart contains a fix is jira_fix. Choose deployment_triage only when the keywords "
    "ask about health, failure or sync problems, not which version is deployed. If ambiguous, use "
    "unsupported. Do not infer resource names. The optional slots list names kinds of identifiers the "
    "question contains (APPLICATION, MERGE_REQUEST, COMMIT_SHA, DIGEST, JIRA) without their values. "
    "If two intents are both plausible, return the more likely as intent and the other as alternative; "
    "otherwise omit alternative. Return JSON with intent and, only when needed, alternative."
)


class AdvisoryProvider(Protocol):
    def generate(self, advisory: AdvisoryInput) -> AdvisoryOutput: ...

    def classify_query(self, keywords: list[str], slots: tuple[str, ...] = ()) -> QueryIntentOutput: ...

    def explain_facts(self, facts: FactsInput) -> FactsOutput: ...

    def close(self) -> None: ...


def validate_url(url: str, *, azure: bool, allow_loopback: bool = False) -> str:
    parsed = urlsplit(url)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
        or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback and allow_loopback))
    ):
        raise ValueError("Model endpoint must be HTTPS, or explicitly permitted loopback HTTP")
    if azure and not parsed.hostname.endswith((".openai.azure.com", ".services.ai.azure.com")):
        raise ValueError("Azure OpenAI endpoint must use an Azure OpenAI or Foundry hostname")
    if azure and parsed.path not in ("", "/"):
        raise ValueError("Azure OpenAI endpoint must be a resource root URL")
    return url.rstrip("/")


class OpenAICompatibleProvider:
    def __init__(
        self, client: OpenAI, model: str, credential_close: Callable[[], None] | None = None
    ):
        if not model:
            raise ValueError("Model deployment name is required")
        self.client = client
        self.model = model
        self.credential_close = credential_close

    def generate(self, advisory: AdvisoryInput) -> AdvisoryOutput:
        for attempt in range(2):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": json.dumps(advisory.model_dump(mode="json"), sort_keys=True)},
                ],
                response_format={"type": "json_object"},
                max_completion_tokens=400,
            )
            if not response.choices or response.choices[0].finish_reason != "stop":
                raise ValueError("Model returned incomplete or empty output")
            message = response.choices[0].message
            if message.refusal or not message.content:
                raise ValueError("Model refused or returned no content")
            try:
                return AdvisoryOutput.model_validate_json(message.content)
            except ValidationError:
                if attempt:
                    raise
                logger.warning("Model advisory failed validation; retrying once")
        raise RuntimeError("Advisory retry loop exhausted unexpectedly")

    def classify_query(self, keywords: list[str], slots: tuple[str, ...] = ()) -> QueryIntentOutput:
        payload: dict = {"keywords": keywords}
        if slots:
            payload["slots"] = list(slots)
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": CLASSIFY_PROMPT},
                {"role": "user", "content": json.dumps(payload)},
            ],
            response_format={"type": "json_object"},
            max_completion_tokens=80,
        )
        if not response.choices or response.choices[0].finish_reason != "stop":
            raise ValueError("Model returned incomplete or empty output")
        message = response.choices[0].message
        if message.refusal or not message.content:
            raise ValueError("Model refused or returned no content")
        return QueryIntentOutput.model_validate_json(message.content)

    def explain_facts(self, facts: FactsInput) -> FactsOutput:
        for attempt in range(2):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": FACTS_PROMPT},
                    {"role": "user", "content": json.dumps(facts.model_dump(mode="json"), sort_keys=True)},
                ],
                response_format={"type": "json_object"},
                max_completion_tokens=500,
            )
            if not response.choices or response.choices[0].finish_reason != "stop":
                raise ValueError("Model returned incomplete or empty output")
            message = response.choices[0].message
            if message.refusal or not message.content:
                raise ValueError("Model refused or returned no content")
            try:
                return check_citations(facts, FactsOutput.model_validate_json(message.content))
            except ValueError:
                if attempt:
                    raise
                logger.warning("Model commentary failed validation; retrying once")
        raise RuntimeError("Advisory retry loop exhausted unexpectedly")

    def close(self) -> None:
        try:
            self.client.close()
        finally:
            if self.credential_close:
                self.credential_close()


def create_provider(settings: Settings) -> AdvisoryProvider:
    if not settings.llm_model:
        raise ValueError("GITOPS_LLM_MODEL is required")
    credential: ManagedIdentityCredential | WorkloadIdentityCredential | None = None
    api_key: str | Callable[[], str]
    if settings.llm_provider == "azure_openai":
        azure_endpoint = validate_url(settings.llm_azure_endpoint, azure=True)
        base_url = azure_endpoint + "/openai/v1/"
        if settings.llm_azure_auth == "api_key":
            if not settings.llm_azure_api_key:
                raise ValueError("Azure OpenAI API key is required")
            api_key = settings.llm_azure_api_key
        else:
            if settings.llm_azure_auth == "workload_identity":
                credential = WorkloadIdentityCredential()
            else:
                credential = ManagedIdentityCredential(client_id=settings.llm_azure_client_id or None)
            endpoint_host = urlsplit(azure_endpoint).hostname
            token_scope = (
                "https://cognitiveservices.azure.com/.default"
                if endpoint_host and endpoint_host.endswith(".openai.azure.com")
                else "https://ai.azure.com/.default"
            )
            api_key = get_bearer_token_provider(credential, token_scope)
    else:
        base_url = validate_url(
            settings.llm_self_hosted_base_url, azure=False, allow_loopback=settings.llm_allow_insecure_loopback
        ) + "/"
        if not settings.llm_self_hosted_api_key:
            raise ValueError("Self-hosted API key is required")
        api_key = settings.llm_self_hosted_api_key
    with ExitStack() as stack:
        if credential:
            stack.callback(credential.close)
        http_client = httpx.Client(
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=min(5, settings.llm_timeout_seconds)),
            follow_redirects=False,
            trust_env=False,
        )
        stack.callback(http_client.close)
        client = OpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=min(5, settings.llm_timeout_seconds)),
            max_retries=0,
            http_client=http_client,
        )
        stack.pop_all()
    return OpenAICompatibleProvider(client, settings.llm_model, credential.close if credential else None)
