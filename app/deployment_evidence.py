"""Validate deployment evidence against approved bundles and record distinct claims.

The three claims are deliberately separate: "the bundle was approved" comes from
the stored approval, "Argo CD observed it" from the application's reconciliation
state, and "the image was observed running" from an authorized read-only look at
the workload's pod images. None of them implies the others.
"""

import hashlib
import re
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.storage.models import BundleApproval, ReleaseBundle
from app.tools.gitlab_client import GitLabClient
from app.traceability import DIGEST, SHA

FINGERPRINT = re.compile(r"[a-f0-9]{64}")


class DeploymentEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    bundle_fingerprint: str = Field(min_length=64, max_length=64)
    application: str = Field(min_length=1, max_length=256)
    config_revision: str = Field(min_length=40, max_length=64)
    chart_digest: str = Field(min_length=71, max_length=71)
    image_digests: list[str] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def validate_formats(self):
        if (
            not FINGERPRINT.fullmatch(self.bundle_fingerprint)
            or not SHA.fullmatch(self.config_revision) or not DIGEST.fullmatch(self.chart_digest)
            or any(not DIGEST.fullmatch(digest) for digest in self.image_digests)
            or len(set(self.image_digests)) != len(self.image_digests)
        ):
            raise ValueError("Deployment evidence contains invalid or duplicate references")
        return self


def fetch_deployment_evidence(
    gitlab: GitLabClient, project_id: int, job_id: int, path: str
) -> tuple[DeploymentEvidence, str] | None:
    """Return validated evidence with its SHA-256, or None when the artifact is absent."""
    try:
        raw = gitlab.artifact_file(project_id, job_id, path, max_bytes=65536)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise
    return DeploymentEvidence.model_validate_json(raw), hashlib.sha256(raw).hexdigest()


def _bundle_environment(manifest: dict, application: str) -> dict | None:
    for environment in manifest.get("environments", []):
        if isinstance(environment, dict) and environment.get("application") == application:
            return environment
    return None


def _runtime_image_match(evidence: DeploymentEvidence, tree: dict) -> tuple[str, list[str]]:
    images: set[str] = set()
    for node in tree.get("nodes", []) or []:
        if isinstance(node, dict) and node.get("kind") == "Pod":
            for image in node.get("images", []) or []:
                if isinstance(image, str) and image:
                    images.add(image[:512])
    observed = sorted(images)
    if not observed or not any("@sha256:" in image for image in observed):
        # Pod specs reference tags only; a tag cannot prove which digest ran.
        return "unverified", observed
    if all(any(image.endswith("@" + digest) for image in observed) for digest in evidence.image_digests):
        return "match", observed
    return "mismatch", observed


def evaluate_deployment_claims(
    session: Session, evidence: DeploymentEvidence, evidence_sha256: str,
    applications: dict[str, dict], tree: dict | None,
) -> dict:
    """Compute the three distinct claims; conflicting evidence against a stored bundle raises."""
    record = session.get(ReleaseBundle, evidence.bundle_fingerprint)
    if record is None:
        bundle_status = "unknown"
    else:
        manifest = record.manifest
        environment = _bundle_environment(manifest, evidence.application)
        if (
            environment is None
            or manifest.get("chart", {}).get("digest") != evidence.chart_digest
            or environment.get("config_revision") != evidence.config_revision
            or not set(evidence.image_digests) <= {
                image.get("digest") for image in environment.get("images", []) if isinstance(image, dict)
            }
        ):
            raise ValueError("Deployment evidence conflicts with the referenced release bundle")
        approval = session.get(BundleApproval, evidence.bundle_fingerprint)
        bundle_status = "approved" if approval else "not_approved"

    application = applications.get(evidence.application)
    observed_revision = None
    if isinstance(application, dict):
        observed_revision = application.get("status", {}).get("sync", {}).get("revision")
    if not isinstance(observed_revision, str) or not observed_revision:
        config_match = "unknown"
    elif observed_revision == evidence.config_revision:
        config_match = "match"
    else:
        config_match = "mismatch"

    runtime_match: str | None = None
    runtime_images: list[str] | None = None
    if tree is not None:
        runtime_match, runtime_images = _runtime_image_match(evidence, tree)

    return {
        "bundle_fingerprint": evidence.bundle_fingerprint,
        "application": evidence.application,
        "declared_config_revision": evidence.config_revision,
        "declared_chart_digest": evidence.chart_digest,
        "declared_image_digests": list(evidence.image_digests),
        "evidence_sha256": evidence_sha256,
        "bundle_status": bundle_status,
        "config_revision_match": config_match,
        "runtime_image_match": runtime_match,
        "runtime_images": runtime_images,
    }
