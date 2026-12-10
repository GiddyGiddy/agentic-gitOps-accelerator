"""Optional canary metrics from a Prometheus-compatible endpoint, reduced to coarse buckets.

Disabled unless GITOPS_METRICS_URL is set. The control plane only ever sends three fixed query templates
with a validated application name substituted in, so no caller or model can choose a query. Values are
reduced to ``normal``, ``elevated`` or ``high`` and the raw numbers are discarded, so only a bucket can
reach the rubric or a model. The thresholds are judgment, like the rubric weights, and an unreachable
or empty source is reported as missing: absent metrics never read as healthy metrics.
"""

import math
import re
from typing import Literal

import httpx
from typing_extensions import TypedDict

from config.settings import Settings

Bucket = Literal["normal", "elevated", "high"]
METRIC_NAMES = ("error_rate", "latency", "restarts")
APPLICATION_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
LABEL_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,40}$")
TIMEOUT_SECONDS = 5.0

# (elevated at or above, high at or above); judgment, not calibrated
THRESHOLDS: dict[str, tuple[float, float]] = {
    "error_rate": (0.01, 0.05),
    "latency": (0.5, 2.0),
    "restarts": (1.0, 3.0),
}
QUERIES = {
    "error_rate": (
        'sum(rate(http_requests_total{{{label}="{app}",status=~"5.."}}[5m])) / '
        'sum(rate(http_requests_total{{{label}="{app}"}}[5m]))'
    ),
    "latency": (
        'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{{label}="{app}"}}[5m])))'
    ),
    "restarts": 'sum(increase(kube_pod_container_status_restarts_total{{pod=~"{app}-.*"}}[30m]))',
}


class CanaryMetrics(TypedDict):
    status: Literal["observed", "missing"]
    buckets: dict[str, str]
    reason: str | None


def bucket_for(name: str, value: float) -> Bucket:
    elevated, high = THRESHOLDS[name]
    return "high" if value >= high else "elevated" if value >= elevated else "normal"


def _scalar(payload: object) -> float | None:
    """The single numeric sample of an instant-vector answer, or None when there is no usable sample."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or payload.get("status") != "success" or not isinstance(data, dict):
        raise ValueError("The metrics source returned an invalid answer")
    result = data.get("result")
    if not isinstance(result, list) or len(result) > 1:
        raise ValueError("The metrics source returned an unexpected result shape")
    if not result:
        return None
    sample = result[0].get("value") if isinstance(result[0], dict) else None
    if not isinstance(sample, list) or len(sample) != 2:
        raise ValueError("The metrics source returned an invalid sample")
    try:
        number = float(sample[1])
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def observe_metrics(settings: Settings, application: str, client: httpx.Client | None = None) -> CanaryMetrics | None:
    """None when no metrics source is configured; otherwise the buckets that could be read."""
    if not settings.metrics_url:
        return None
    if not settings.metrics_url.startswith("https://"):
        return {"status": "missing", "buckets": {}, "reason": "The metrics source must be an HTTPS address"}
    if not APPLICATION_NAME.fullmatch(application) or not LABEL_NAME.fullmatch(settings.metrics_app_label):
        return {"status": "missing", "buckets": {}, "reason": "The application or label name is not a valid query value"}
    owned = client is None
    if client is None:
        headers = {"Authorization": f"Bearer {settings.metrics_token}"} if settings.metrics_token else {}
        client = httpx.Client(
            base_url=settings.metrics_url.rstrip("/") + "/api/v1/", headers=headers, timeout=TIMEOUT_SECONDS,
            follow_redirects=False, verify=settings.metrics_ca_cert_file or True, trust_env=False)
    buckets: dict[str, str] = {}
    failures = 0
    try:
        for name in METRIC_NAMES:
            query = QUERIES[name].format(label=settings.metrics_app_label, app=application)
            try:
                response = client.get("query", params={"query": query})
                response.raise_for_status()
                value = _scalar(response.json())
            except (httpx.HTTPError, ValueError):
                failures += 1
                continue
            if value is not None:
                buckets[name] = bucket_for(name, value)
    finally:
        if owned:
            client.close()
    if not buckets:
        reason = ("The metrics source could not be read" if failures == len(METRIC_NAMES)
                  else "The metrics source returned no samples for this application")
        return {"status": "missing", "buckets": {}, "reason": reason}
    return {"status": "observed", "buckets": buckets, "reason": None}
