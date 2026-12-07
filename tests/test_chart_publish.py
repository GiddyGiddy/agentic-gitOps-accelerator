import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from app.traceability import BuildProvenance


ROOT = Path(__file__).resolve().parents[1]
SHELL = shutil.which("sh")


@pytest.fixture
def publish(tmp_path):
    if not SHELL:
        pytest.skip("POSIX shell is required")
    helm = tmp_path / "helm"
    helm.write_text(
        """#!/bin/sh
set -eu
case "$1 $2" in
  'show chart') printf 'name: helix-gitops-agents\\nversion: %s\\n' "${TEST_VERSION:-0.1.0}" ;;
  'lint deploy/helm/helix-gitops-agents') : ;;
  'package deploy/helm/helix-gitops-agents')
    shift 2
    version=$2
    destination=$4
    touch "$destination/helix-gitops-agents-$version.tgz"
    ;;
  'registry login')
    test "$(cat)" = 'test-secret'
    printf '{}' > "$HELM_REGISTRY_CONFIG"
    ;;
  push*)
    test -f "$2"
    test "$3" = 'oci://harbor.giddyitsolutions.com/charts'
    if [ "${TEST_PUSH_FAIL:-}" = true ]; then exit 1; fi
    printf '%s\\n' "${TEST_PUSH_OUTPUT:-Digest: sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc}" >&2
    ;;
  *) exit 2 ;;
esac
""",
        encoding="utf-8",
    )
    helm.chmod(0o755)
    password = tmp_path / "password"
    password.write_text("test-secret", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        PATH=str(tmp_path) + os.pathsep + env["PATH"],
        CI_COMMIT_SHA="a" * 40,
        CI_PIPELINE_ID="123",
        CI_JOB_ID="456",
        HARBOR_USERNAME="robot",
        HARBOR_PASSWORD_FILE=password.as_posix(),
    )

    def run(**overrides):
        return subprocess.run(
            [SHELL, (ROOT / "scripts" / "publish-chart.sh").as_posix()],
            cwd=tmp_path,
            env=env | overrides,
            text=True,
            capture_output=True,
        )

    return run, tmp_path


def test_publisher_creates_job_provenance_after_push(publish):
    run, workdir = publish
    result = run()
    assert result.returncode == 0, result.stderr
    assert "test-secret" not in result.stdout + result.stderr
    manifest = json.loads((workdir / "gitops-provenance.json").read_text())
    validated = BuildProvenance.model_validate(manifest)
    assert validated.commit_sha == "a" * 40
    assert validated.chart.version == validated.chart.tag == "0.1.0-ci.123.456"
    assert validated.chart.harbor_repository == "helix-gitops-agents"
    assert validated.chart.digest == "sha256:" + "c" * 64
    assert validated.fixes == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"TEST_PUSH_FAIL": "true"},
        {"TEST_PUSH_OUTPUT": "Digest: invalid"},
        {"TEST_PUSH_OUTPUT": ("Digest: sha256:" + "c" * 64 + "\n") * 2},
        {"CI_JOB_ID": "invalid"},
        {"TEST_VERSION": "0.1.0-rc.1"},
    ],
)
def test_publisher_rejects_failure_without_provenance(publish, overrides):
    run, workdir = publish
    (workdir / "gitops-provenance.json").write_text("stale", encoding="utf-8")
    result = run(**overrides)
    assert result.returncode != 0
    assert not (workdir / "gitops-provenance.json").exists()


def _fake_curl(workdir, digest):
    curl = workdir / "curl"
    curl.write_text(
        f"""#!/bin/sh
set -eu
config=""
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    --config) config=$2; shift 2 ;;
    -fsS) shift ;;
    *) url=$1; shift ;;
  esac
done
grep -q 'user = "robot:test-secret"' "$config"
test "$url" = 'https://harbor.giddyitsolutions.com/api/v2.0/projects/charts/repositories/agentic-gitops-staging/artifacts/git-aaaaaaaaaaaa'
printf '{{"digest": "{digest}", "tags": [{{"name": "git-aaaaaaaaaaaa"}}]}}'
""",
        encoding="utf-8",
    )
    curl.chmod(0o755)


def test_publisher_creates_version2_provenance_with_resolved_image_digest(publish):
    run, workdir = publish
    image_digest = "sha256:" + "b" * 64
    _fake_curl(workdir, image_digest)
    result = run(
        CHART_ENV_APPLICATION="helix-staging",
        CHART_ENV_IMAGE_REPOSITORY="charts/agentic-gitops-staging",
        CI_PROJECT_PATH="Gideon/agentic-gitOps-accelerator",
    )
    assert result.returncode == 0, result.stderr
    assert "test-secret" not in result.stdout + result.stderr
    manifest = BuildProvenance.model_validate(json.loads((workdir / "gitops-provenance.json").read_text()))
    assert manifest.schema_version == 2
    environment = manifest.environments[0]
    assert environment.application == "helix-staging"
    assert environment.config_project == "Gideon/agentic-gitOps-accelerator"
    assert environment.config_revision == "a" * 40
    assert environment.images[0].repository == "charts/agentic-gitops-staging"
    assert environment.images[0].digest == image_digest


def test_publisher_version2_explicit_digest_and_invalid_inputs(publish):
    run, workdir = publish
    explicit = "sha256:" + "e" * 64
    result = run(
        CHART_ENV_APPLICATION="helix-staging",
        CHART_ENV_IMAGE_REPOSITORY="charts/agentic-gitops-staging",
        CHART_ENV_CONFIG_PROJECT="group/config",
        CHART_ENV_IMAGE_DIGEST=explicit,
    )
    assert result.returncode == 0, result.stderr
    manifest = BuildProvenance.model_validate(json.loads((workdir / "gitops-provenance.json").read_text()))
    assert manifest.environments[0].images[0].digest == explicit
    assert manifest.environments[0].config_project == "group/config"
    (workdir / "gitops-provenance.json").unlink()
    (workdir / "gitops-provenance.json").write_text("stale", encoding="utf-8")
    bad = run(
        CHART_ENV_APPLICATION="helix-staging",
        CHART_ENV_IMAGE_REPOSITORY="charts/agentic-gitops-staging",
        CHART_ENV_CONFIG_PROJECT="group/config",
        CHART_ENV_IMAGE_DIGEST="sha256:short",
    )
    assert bad.returncode != 0
    assert not (workdir / "gitops-provenance.json").exists()


@pytest.fixture
def deploy(publish):
    run_publish, workdir = publish
    image_digest = "sha256:" + "e" * 64
    published = run_publish(
        CHART_ENV_APPLICATION="helix-staging",
        CHART_ENV_IMAGE_REPOSITORY="charts/agentic-gitops-staging",
        CHART_ENV_CONFIG_PROJECT="Gideon/agentic-gitOps-accelerator",
        CHART_ENV_IMAGE_DIGEST=image_digest,
    )
    assert published.returncode == 0, published.stderr

    def run(**overrides):
        env = os.environ.copy() | {
            "CI_COMMIT_SHA": "a" * 40, "CI_PROJECT_PATH": "Gideon/agentic-gitOps-accelerator",
            "BUNDLE_FINGERPRINT": "f" * 64,
        } | overrides
        return subprocess.run(
            [SHELL, (ROOT / "scripts" / "deploy-evidence.sh").as_posix()],
            cwd=workdir, env=env, text=True, capture_output=True,
        )

    return run, workdir, image_digest


def test_deploy_evidence_declares_bundle_chart_image_and_revision_from_provenance(deploy):
    from app.deployment_evidence import DeploymentEvidence
    from app.agents.reconciliation_agent import parse_deploy_csv

    run, workdir, image_digest = deploy
    result = run()
    assert result.returncode == 0, result.stderr
    evidence = DeploymentEvidence.model_validate_json((workdir / "gitops-deploy-evidence.json").read_bytes())
    assert evidence.bundle_fingerprint == "f" * 64
    assert (evidence.application, evidence.config_revision) == ("helix-staging", "a" * 40)
    assert evidence.chart_digest == "sha256:" + "c" * 64
    assert evidence.image_digests == [image_digest]
    entry = parse_deploy_csv((workdir / "deploy_output.csv").read_bytes())[0]
    assert (entry.application, entry.chart_version) == ("helix-staging", "a" * 40)


@pytest.mark.parametrize(
    "overrides",
    [
        {"BUNDLE_FINGERPRINT": ""},
        {"BUNDLE_FINGERPRINT": "F" * 64},
        {"BUNDLE_FINGERPRINT": "f" * 63},
        {"CI_COMMIT_SHA": "b" * 40},
        {"DEPLOY_APPLICATION": "other-app"},
        {"DEPLOY_APPLICATION": "bad name"},
    ],
)
def test_deploy_evidence_refuses_unverifiable_inputs_without_artifacts(deploy, overrides):
    run, workdir, _ = deploy
    (workdir / "gitops-deploy-evidence.json").write_text("stale", encoding="utf-8")
    result = run(**overrides)
    assert result.returncode != 0
    assert not (workdir / "gitops-deploy-evidence.json").exists()
    assert not (workdir / "deploy_output.csv").exists()


def test_deploy_evidence_requires_version2_provenance(deploy):
    run, workdir, _ = deploy
    provenance = workdir / "gitops-provenance.json"
    provenance.write_text(provenance.read_text().replace('"schema_version":2', '"schema_version":1'), encoding="utf-8")
    assert run().returncode != 0
    provenance.unlink()
    assert run().returncode != 0
    assert not (workdir / "gitops-deploy-evidence.json").exists()
