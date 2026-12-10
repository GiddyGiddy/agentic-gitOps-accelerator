# GitOps agent control plane

A Python/FastAPI agent-based control plane that adds release intelligence control layer to
existing GitLab CI, Harbor and Argo CD workflows. It uses PostgreSQL to retain
events and evidence, deterministic checks to identify issues, and a
language model to help explain results.

**This is a staging prototype, not a production-ready release orchestrator or
safety gate.** Validate the example contracts, integrations and security
controls against your own systems before relying on them.

[Architecture](#solution-architecture) |
[Capabilities](#current-application-capabilities) |
[Run locally](#run-locally) |
[Configuration](#configuration) |
[Features](#features)

## Solution architecture

![Solution architecture for the GitOps agent control plane](./docs/solution-architecture.svg)

The control plane wraps existing GitLab CI, Harbor and Argo CD processes; it
does not replace them or write directly to workload clusters. 

| Component | Responsibility and boundary |
| --- | --- |
| API, poller and event worker | The API authenticates and persists incoming webhooks; the optional poller observes GitLab and enqueues events directly. The worker processes the inbox, records audit results and checkpoints outcomes with LangGraph. Use polling or GitLab webhooks, not both. |
| Routing agent | The event worker calls routing checks for MR events; findings are advisory, not GitLab merge gates. An incomplete GitLab diff skips routing for that MR (`routing_incomplete`) but does not stop traceability indexing. |
| Reconciliation agent | The event worker compares deployment CSV observations with Argo CD application state and, for deployment evidence, records separate bundle, revision and runtime-image claims. |
| Deployment triage | Opt-in (`GITOPS_TRIAGE_ENABLED`, default `false`). For an application in `GITOPS_QUERY_APPLICATIONS` the control plane reads Argo CD read-only and builds a structured incident: observed sync and health with timestamp, evidence with links to the Argo application and Git revision, **possible** causes kept apart from **confirmed** ones (only a second source, such as an approved bundle's configuration revision, can confirm), recommended actions (a draft rollback only when an approved bundle exists) and explicit unknowns for missing, stale or inaccessible evidence. It runs on Argo CD events, optionally on a poll (`GITOPS_TRIAGE_POLL_SECONDS`, `0` off or at least `30`; an incident is audited only when it changes), and on demand through the query agent and console ("Why is helix-staging unhealthy?", intent `deployment_triage`). Argo CD metadata alone cannot prove why an image pull failed, so for up to three unhealthy pods it also reads **Kubernetes warning events** through the same read-only Argo CD credential (and, only if enabled, **log patterns**) and reduces them in code to a fixed set of signal codes such as `image_not_found`, `container_crash_loop` or `container_oom_killed`; event and log text is matched and discarded, never stored or sent to a model. A signal alone yields a *possible* cause; it becomes *confirmed* only when the resource tree agrees (for example an image-not-found event on a pod whose Argo CD health message reports a pull failure), and the incident says registry state was not checked and that Kubernetes keeps events for only about an hour. It changes nothing in Git or the cluster. The model classifies the question and, depending on `GITOPS_ADVISORY_MODE`, comments on the coded facts; it never builds the incident. |
| Preflight agent | A separate Helm-rendering CLI for an independently isolated CI runner; not wired into the supervisor. |
| Promotion agent | A policy helper, not an automated rollout and not wired into the supervisor. |
| Traceability indexer | Verifies and stores merged MRs with approval evidence, image publications (GitHub evidence copied to Harbor by digest), chart builds, approved bundles and deployment evidence. Every fact is corroborated against another system at indexing time; this is not a signed attestation. |
| Query agent | The opt-in query endpoint answers from the index, GitLab and Argo CD. `full_traceability` joins Jira reference, MR and approval, commit, image digest, approved bundle, deployment and runtime observation deterministically and labels each link verified, claimed, unknown or conflicting. **Azure OpenAI is required for natural-language routing**: the API sends only filtered generic keywords for intent classification, never the raw question, selectors or repository data. |
| Console | Entra-authenticated chat, bundle, rollback and approval views. Approver identity is the verified Entra actor, never a client field. |
| Bundles and rollback | Optional approved bundles (chart and digest, environment configuration revision, image digests, verified image-build and MR references) support drift comparison. Rollback requires a separately authorized approval and enabled writes, and stages only a draft GitLab MR; it does not merge or deploy. |
| Runtime canary | An opt-in chart mode that runs one idle pod from the approved image digest under a read-only Argo CD application, so the runtime link has a real workload to observe. It is not the control plane. |
| Storage and integrations | PostgreSQL holds the inbox, ledger, checkpoints and the traceability tables. Direct clients are the default. Key Vault CSI supplies worker, poller and API secrets. |
| MCP read servers | Optional (`GITOPS_MCP_MODE=mcp`, off by default and off in staging). The worker reads MR diffs, deploy-job artifacts and Argo CD application state through three read-only MCP endpoints instead of the direct clients. Indexing, deployment evidence, queries, bundles, rollback and the Argo CD resource tree always use the direct clients. |

## Current Application Capabilities

### End-to-end workflow

1. **Observe and queue.** GitLab webhooks are authenticated by the API, stored
   in the PostgreSQL inbox and acknowledged with HTTP 202. Alternatively, the
   GitLab poller reads merge requests and `REL/*` and `HOT/*` tags and enqueues
   observations directly. Optional job polling covers configured successful
   build and deployment jobs; polling starts from a baseline and can miss
   intermediate changes. Use one GitLab ingestion mode, not both.
2. **Check changes.** The worker reads queued events and calls the routing agent
   to check merge-request diffs against configured path and branch rules.
   Findings are advisory, not GitLab merge gates.
3. **Compare deployments.** For successful `deploy_release_*` jobs, the
   reconciliation agent reads a deployment CSV and compares its chart versions
   with Argo CD sync and health. It reports mismatches; it does not repair or
   deploy workloads.
4. **Record and explain.** The worker records results in the audit ledger and
   checkpoints outcomes with LangGraph. Failures are recorded for operator
   investigation and retry. When enabled, model advisories explain predefined
   finding categories; deterministic code, not the model, decides the result.
5. **Connect evidence.** Optional traceability builds an end-to-end chain:
   Jira reference, merged merge request and approval, source commit, image
   digest, approved bundle, deployment and runtime observation. Each link is
   verified against another system at indexing time: GitLab for jobs, MRs and
   approvals, Git for commit ancestry, GitHub run evidence and Harbor for image
   and chart digests, the stored approval for bundles, and Argo CD for the
   deployed revision and pod image digests. Merged merge requests from the
   configured authorized project are indexed with the project identity, MR IID,
   source, merge and squash commit SHAs (a squashed result commit differs from
   the MR's own commits), merge time, ticket references with the location they
   were found in, and available approval evidence; when historical approval
   evidence is unavailable the index records `unknown` rather than assuming
   approval. A ticket ID found in merge request text is a reference only:
   verifying the ticket itself requires a Jira integration, which this control
   plane does not have. A deployment claim, "Argo CD observed it" and "the image
   was running" are three separate claims. Coverage depends on configuration and
   available artifacts: this is not a complete or independently verified
   deployment history.
6. **Investigate and act.** An authorized user can ask read-only questions in
   the console or API, inspect evidence and limitations, and, when configured,
   review bundles or propose a rollback. A rollback requires its own approval
   and can only create a draft GitLab merge request; it never merges or deploys.
   GitLab writes are disabled by default; enabling them can also allow
   automated MR comments, which do not require a separate per-comment approval.

### What this adds to a conventional GitOps workflow

GitLab, Harbor and Argo CD remain the systems of record and deployment
mechanisms. This control plane can reduce manual investigation by bringing
rule findings, build provenance and deployment observations together, making
inconsistencies easier to find and explaining the evidence behind an answer.
The inbox, audit records and checkpoints provide a place to investigate
processing outcomes. Optional bundle, drift and draft rollback workflows give
operators structured review points rather than silently changing the cluster.
These are aids to human diagnosis, not automatic fixes or replacements for
protected branches, CI checks, monitoring and independent validation.

### GitHub image evidence and the Harbor publisher (staging)

The GitHub CI workflow publishes the staging image to ACR on `main` and uploads
`image-digest-<commit>-<run-id>-<attempt>` with the image digest, commit, run
ID and attempt. [`scripts/image_digest_evidence.py`](scripts/image_digest_evidence.py)
validates that archive (exact single file, strict format, size limits). This is
not a signed attestation.

The opt-in `publish_image` job in `.gitlab-ci.yml` runs
[`scripts/publish_image.py`](scripts/publish_image.py) on the dedicated runner
(tag `harbor-image-publisher`). It is off unless `IMAGE_PUBLISH_ENABLED` is the
exact string `true` (not `True`) on a protected default-branch **push** pipeline,
and `IMAGE_PUBLISHER_TOOL_IMAGE` is digest-pinned (build it from [`deploy/publisher/Dockerfile`](deploy/publisher/Dockerfile)).
It waits up to `GITHUB_WAIT_SECONDS` (default 1200) for the GitHub run for the
exact commit, requires exactly one successful `Publish image to ACR` attempt,
downloads that attempt's artifact (bounded, without forwarding the GitHub token
to the redirect), validates it, waits up to `HARBOR_WAIT_SECONDS` (default 900)
for Harbor's `/api/v2.0/ping` (AKS reports `Running` before Harbor is ready),
copies the image from ACR to Harbor **by digest** with skopeo, and verifies the
Harbor manifest digest. Protected variables: `GITHUB_TOKEN_FILE` (file),
`ACR_AUTHFILE` (file, pull-only ACR token auth JSON), `ACR_REGISTRY`,
`DOCKER_AUTH_CONFIG` (so the runner can pull the private tool image), and the
existing `HARBOR_USERNAME` / `HARBOR_PASSWORD_FILE`. The controller does not
check GitHub before starting compute, so a slow GitHub run consumes VM and AKS
time until the job times out. GitLab decides which jobs exist when a pipeline is
created, so changing a CI variable only affects the next push pipeline; retrying an
existing pipeline, or running one manually (source `web`), does not create the job.

### Publisher controller (prepared, disabled)

[`infra/controller`](infra/controller) contains a separate Terraform root and a
Logic Apps Consumption workflow that reconciles every five minutes. It keeps
durable state in an Entra-only blob, counts Europe/Berlin monthly active time,
starts the retained VM and AKS only when `admission_enabled` is true and an
eligible pending tagged job exists, starts the runner
([`gitops-image-publisher-runner.service`](deploy/staging/gitops-image-publisher-runner.service),
one build, 300 s idle timeout) with Azure Run Command, and deallocates only
resources it owns. Shutdown never depends on GitLab being reachable: a run
beyond the maximum window is stopped even when job state is unknown, while
ambiguous job state otherwise blocks an early stop. Unexpected activity,
unknown state or an unobserved active gap fails the run for alerting and blocks
new starts until `state.json` is repaired (`state.example.json` fails closed).
It is deployed disabled; the live lifecycle (AKS start, Run Command, idle stop,
VM deallocate, AKS stop) was exercised with admission disabled, but a start
triggered by a real pending job has not been. Enabling it with
`workflow_enabled=true` also creates a heartbeat alert. 

The runner config template is
[`image-publisher-runner.toml.example`](deploy/staging/image-publisher-runner.toml.example)
(token never in the repository).

### Indexing image publications

When traceability and the image settings (`TRACEABILITY_IMAGE_JOBS`,
`TRACEABILITY_IMAGE_REPOSITORY`, `TRACEABILITY_GITHUB_REPOSITORY`) are
configured, the worker indexes each successful publish job: it re-fetches the
job from GitLab, validates the `image-provenance.json` artifact against a
strict schema, requires the recorded GitHub repository and publication target
to match the configured values, requires the tag to be the commit-derived
`git-<commit12>` form, and requires Harbor to resolve that tag to the claimed
digest before the record is stored. The record keeps the GitLab job, GitHub
run ID and attempt, full commit SHA, image repositories, tag and digest, and
links to the indexed merged merge request whose resulting commit matches, when
exactly one does (a link found later is added on re-observation). GitHub run
metadata is recorded from the publish job's already-validated evidence; the
indexer does not re-download the GitHub artifact. Backfill known publish jobs
with `--image-job-id` on the traceability backfill CLI. The publisher tags
images only as `git-<commit12>`: the digest is the identity, and a
human-readable version tag such as `v1.4.2` would need its own governance
(who may move it, when) before the index could treat it as evidence.
## Run locally

Requires Python 3.11+ and PostgreSQL. From the project root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install ".[test]"
$env:GITOPS_DATABASE_URL = "postgresql+psycopg://user:password@localhost/gitops"
$env:GITOPS_GITLAB_WEBHOOK_SECRET = "<set-locally>"
.\.venv\Scripts\gitops-migrate.exe
# Start this in a separate terminal with the same environment:
.\.venv\Scripts\gitops-worker.exe
# Start the API in another terminal:
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Use environment variables or a protected `.env` file; never commit credentials.
Run `.\.venv\Scripts\python.exe -m pytest -q` for the local test suite.
To use polling instead of GitLab webhooks, configure `GITOPS_GITLAB_URL`,
`GITOPS_GITLAB_TOKEN` or `GITOPS_GITLAB_TOKEN_FILE`, and the exact
`GITOPS_GITLAB_POLL_PROJECT`; set `GITOPS_GITLAB_WEBHOOK_ENABLED=false` and
start `.\.venv\Scripts\gitops-gitlab-poller.exe` in another terminal. Its first
snapshot establishes a baseline rather than replaying existing MRs and tags.




## Configuration

All settings use the `GITOPS_` prefix. See `config/settings.py` for defaults.
Important variables:

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | SQLAlchemy PostgreSQL URL, for example `postgresql+psycopg://...` |
| `GITLAB_URL`, `GITLAB_TOKEN` | HTTPS GitLab URL and bot token |
| `GITLAB_TOKEN_FILE` | Optional mounted GitLab token file; overrides `GITLAB_TOKEN` |
| `GITLAB_WEBHOOK_SECRET` | GitLab webhook secret |
| `GITLAB_WEBHOOK_ENABLED` | Accept GitLab webhooks; default `true` |
| `GITLAB_POLL_PROJECT` | Exact GitLab project path, e.g. `group/project` |
| `GITLAB_POLL_SECONDS` | Minimum time between MR/tag poll starts; default `60` |
| `GITLAB_BUILD_POLL_ENABLED` | Poll configured successful build/deploy jobs; default `false`, inactive until traceability is enabled |
| `GITLAB_BUILD_POLL_SECONDS` | Build/deploy job polling interval; default `60`, minimum `30` |
| `TRACEABILITY_ENABLED` | Enable provenance indexing and deployment observations; default `false` |
| `TRACEABILITY_BUILD_JOBS` | Comma-separated exact successful CI build job names |
| `TRACEABILITY_DEPLOY_JOBS` | Optional exact deployment job names, each beginning `deploy_release_` |
| `TRACEABILITY_MANIFEST_PATH` | CI job artifact path; default `gitops-provenance.json` |
| `TRACEABILITY_HARBOR_PROJECT`, `TRACEABILITY_HARBOR_REPOSITORY` | Exact authorized chart registry coordinates |
| `TRACEABILITY_JIRA_PREFIXES` | Comma-separated Jira key prefixes, e.g. `GVH` |
| `TRACEABILITY_PATCH_DIRECTORY` | Repository directory containing patch files; default `chart-patch-files` |
| `TRACEABILITY_IMAGE_JOBS` | Comma-separated exact successful image publication job names, e.g. `publish_image` |
| `TRACEABILITY_IMAGE_REPOSITORY` | Exact Harbor image repository `project/repository` the publisher targets |
| `TRACEABILITY_GITHUB_REPOSITORY` | Exact GitHub `owner/repo` whose workflow produced the digest evidence |
| `TRACEABILITY_IMAGE_PROVENANCE_PATH` | Publish-job artifact path; default `image-provenance.json` |
| `TRACEABILITY_DEPLOY_EVIDENCE_PATH` | Deploy-job evidence artifact path; default `gitops-deploy-evidence.json` |
| `TRACEABILITY_RUNTIME_IMAGES` | Collect read-only pod image observations through Argo CD; default `false` |
| `TRIAGE_ENABLED` | Enable read-only deployment triage for allowlisted applications; default `false` |
| `TRIAGE_POLL_SECONDS` | Worker poll interval for triage, `0` (default, off) or at least `30` |
| `ARGOCD_PUBLIC_URL` | Browser-reachable HTTPS address of the Argo CD UI, used only for evidence links in answers. Empty (default) offers no Argo link, because `ARGOCD_URL` is the in-cluster address and is not reachable from an operator's browser (staging has no public Argo CD, so it stays empty) |
| `TRIAGE_COLLECT_EVENTS` | Read Kubernetes warning events of up to three unhealthy pods through Argo CD's read-only API and reduce them to fixed signal codes; default `true`, needs only the existing `applications, get` permission |
| `TRIAGE_COLLECT_LOGS` | Read the last few log lines of unhealthy pods and keep only classified pattern counts, never the lines; default `false`. Argo CD requires its separate `logs, get` permission only when it enforces log RBAC (`server.rbac.log.enforce.enable`; see `deploy/staging/argocd-access.yaml`); the staging reader could read logs without it, so enabling this exposes container logs to the control plane's read path |
| `TRIAGE_LOG_TAIL_LINES` | Log lines read per pod when logs are enabled, 1 to 200; default `50` |
| `ADVISORY_MODE` | Model commentary on traceability and triage results: `off` (default), `shadow` (generate and audit as `advisory_shadow`, never returned) or `visible` (returned as labelled commentary). Needs the `LLM_*` settings |
| `RISK_PRODUCTION_APPLICATIONS` | Comma-separated applications treated as production by the risk rubric; empty (default) leaves every environment `unclassified` |
| `METRICS_URL` | Optional Prometheus-compatible HTTPS endpoint for canary metric buckets in the risk rubric; empty (default) disables it. Also `METRICS_TOKEN` (bearer token, secret), `METRICS_CA_CERT_FILE` (pinned CA) and `METRICS_APP_LABEL` (label that holds the application name, default `app`) |
| `ARGOCD_URL`, `ARGOCD_TOKEN`, `ARGOCD_CA_CERT_FILE`, `ARGOCD_WEBHOOK_SECRET` | Read-only Argo CD API, optional trusted CA PEM path, and separate notification secret |
| `DEPLOY_CSV_PATH` | Artifact path within a GitLab job, default `deploy_output.csv` |
| `HARBOR_URL`, `HARBOR_USERNAME`, `HARBOR_PASSWORD` | Harbor read-only integration credentials |
| `HARBOR_PASSWORD_FILE` | Optional mounted Harbor password file; overrides `HARBOR_PASSWORD` |
| `TEAMS_GATEWAY_SECRET` | Secret shared only with the trusted Teams gateway |
| `TEAMS_GATEWAY_URL` | HTTPS gateway notification endpoint for the notifier primitive |
| `TEAMS_APPROVERS` | Comma-separated immutable gateway identity allowlist |
| `STATUS_SECRET` | Separate secret for reading event status |
| `QUERY_ENABLED` | Enable read-only queries; default `false` |
| `QUERY_SECRET` | Dedicated secret for the query endpoint; do not reuse other service credentials |
| `QUERY_APPLICATIONS` | Comma-separated exact Argo CD application allowlist |
| `QUERY_PROJECTS` | Comma-separated exact GitLab project path allowlist |
| `BUNDLE_ENABLED` | Enable release-bundle endpoints; default `false` |
| `BUNDLE_GATEWAY_SECRET` | Dedicated secret shared only with the trusted identity gateway |
| `BUNDLE_CONFIG_PROJECTS` | Exact comma-separated GitLab configuration project allowlist |
| `BUNDLE_IMAGE_REPOSITORIES` | Exact comma-separated Harbor image repositories, `project/repository` without registry hostname |
| `ROLLBACK_ENABLED` | Enable rollback proposal, approval and execution endpoints; default `false` |
| `ROLLBACK_GATEWAY_SECRET` | Dedicated secret shared only with the trusted identity gateway |
| `ROLLBACK_TARGETS` | JSON mapping application names to exact target branches and file allowlists |
| `WRITE_ENABLED` | Explicit opt-in for GitLab write methods; default `false` |
| `CONFIG_DIR` | Directory containing the two YAML policy files |
| `WORKER_POLL_SECONDS` | Delay when no work is available; default `2` |
| `MCP_MODE` | Worker read transport: `direct` (default) or `mcp` |
| `MCP_BASE_URL` | HTTPS base URL of the trusted MCP proxy |
| `MCP_BEARER_TOKEN` | Shared secret for MCP clients and server |
| `MCP_ALLOWED_HOSTS` | Comma-separated MCP Host allowlist; defaults to loopback hosts |
| `MCP_ALLOWED_ORIGINS` | Optional comma-separated browser Origin allowlist; default empty |
| `MCP_ALLOW_INSECURE_LOOPBACK` | Allow HTTP only for local loopback development; default `false` |
| `LLM_ENABLED` | Model advisories for routing and reconciliation findings; default `true`. With no model configured an advisory is recorded as `failed` and the deterministic result is unchanged. The chart sets `ADVISORY_MODE=visible` by default |
| `LLM_PROVIDER` | `azure_openai` (default) or `self_hosted` |
| `LLM_MODEL` | Azure deployment name or self-hosted model identifier |
| `LLM_AZURE_ENDPOINT` | Azure OpenAI or Foundry resource root URL |
| `LLM_AZURE_AUTH` | `managed_identity` (default), `workload_identity`, or `api_key` |
| `LLM_AZURE_CLIENT_ID` | Optional user-assigned managed identity client ID |
| `LLM_AZURE_API_KEY` | Azure API key when using API-key authentication |
| `LLM_SELF_HOSTED_BASE_URL` | OpenAI-compatible API base URL, normally ending in `/v1` |
| `LLM_SELF_HOSTED_API_KEY` | API key for the self-hosted endpoint |
| `LLM_ALLOW_INSECURE_LOOPBACK` | Allow self-hosted HTTP only on local loopback; default `false` |
| `LLM_TIMEOUT_SECONDS` | Model request timeout; default `20`, maximum `60` |
| `UI_ENABLED`, `UI_PUBLIC_ORIGIN` | Enable the console and set its exact HTTPS public origin |
| `UI_ENTRA_TENANT_ID`, `UI_ENTRA_CLIENT_ID` | Microsoft Entra tenant and application IDs |
| `UI_ENTRA_CLIENT_SECRET`, `UI_ENTRA_CLIENT_SECRET_FILE` | Console application's Entra client secret or mounted secret file |
| `UI_ALLOWED_USERS` | Comma-separated Entra object IDs authorized to sign in |

For example, `DATABASE_URL` above is supplied as `GITOPS_DATABASE_URL`.
For Helm deployments, `uiAllowedUsersSecret` can name an externally managed
Kubernetes Secret in the release namespace containing the key
`GITOPS_UI_ALLOWED_USERS`. The staging overlay uses `gitops-console-allowlist`;
create it before deploying and restrict access to it. Do not also set that
variable in Helm `env`. Changing the Secret requires an API pod restart to
pick up the new value. The identifiers and credentials do not belong in Git.
GitLab and Argo CD API URLs must use HTTPS. Configure least-privilege GitLab
and Argo CD credentials and restrict the ingress to the intended sources.
Routing and rollout YAML are illustrative; adapt both and rebuild the image.

## Features

### Traceability index and build provenance

**Why:** Help operators investigate which build and candidate fixes are
associated with a chart, instead of manually searching separate CI and
registry records.

**How it works:** A worker validates successful build jobs and their
provenance manifests against GitLab and Harbor, then indexes the claims and
evidence. Optional deployment observations connect CSV claims to Argo CD
status. These are evidence-based observations, not proof of what is running.

**Enable:** Disabled by default. Run `gitops-migrate` on the application
database and configure the same traceability settings on the
worker, poller, and query API. Set `GITOPS_TRACEABILITY_ENABLED=true`, the
existing `GITOPS_GITLAB_POLL_PROJECT` to the exact chart project,
`GITOPS_TRACEABILITY_BUILD_JOBS` to exact build job names,
`GITOPS_TRACEABILITY_JIRA_PREFIXES` to the allowed prefixes, and
`GITOPS_TRACEABILITY_HARBOR_PROJECT` and
`GITOPS_TRACEABILITY_HARBOR_REPOSITORY` to authorized chart coordinates. The
worker needs read-only GitLab API/repository/artifact and Harbor access; the
API needs GitLab API access, database access and, for application queries,
read-only Argo CD.
The Harbor credentials belong in the externally managed secret, not Helm values.
Indexing always uses the direct GitLab and Harbor clients, even in MCP mode.
Configuration currently supports one GitLab chart project and one Harbor
project/repository per deployment.



The configured successful build job must publish the following JSON as a GitLab
job artifact at `GITOPS_TRACEABILITY_MANIFEST_PATH`. The example values are
illustrative, **not** a real deployment or evidence:

```json
{
  "schema_version": 1,
  "commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "chart": {
    "name": "example",
    "version": "260801.5",
    "harbor_project": "charts",
    "harbor_repository": "repo/chart",
    "tag": "260801.5",
    "digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
  },
  "fixes": [
    {
      "commit_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "patch_paths": ["chart-patch-files/GVH1797/patch.yaml"]
    }
  ]
}
```

Create this artifact in the chart pipeline. This repository includes an
opt-in GitLab publisher for its own chart, described below; other chart
projects need their own publisher. Manifests are limited to 64 KiB, 50 fix commits, 20 patch paths
per fix and 50 paths overall. Each fix commit must be an ancestor of the build
commit, listed files must exist at that commit, and the Harbor tag must resolve
to the claimed digest at indexing time. Missing or conflicting evidence fails
the event. Manifest claims and ancestry do not prove a fix was packaged or
effective, and the index is not a signed attestation.

To observe jobs by polling, set `GITOPS_GITLAB_BUILD_POLL_ENABLED=true`.
Only the latest 100 successful jobs are considered, the first snapshot skips
existing jobs, and the interval must be at least 30 seconds. To enqueue known
historical build IDs, run `python -m app.traceability --job-id 42 --job-id 43`
with the same database and configuration as the worker; add `--mr-iid 412` to
backfill merged merge requests, `--image-job-id` for image publications and
`--deploy-job-id` for configured deployment evidence jobs the same way. The worker must be
running; backfill does not discover jobs or recreate missing artifacts.
Deployment CSVs contain no digest, so they cannot prove which indexed package
was deployed. Candidate Jira and release-origin answers can be incomplete;
deployment origin remains unverified without stronger evidence.

A `deploy_release_*` job may additionally publish a deployment evidence
artifact at `GITOPS_TRACEABILITY_DEPLOY_EVIDENCE_PATH` declaring what the
pipeline intended to deploy:

```json
{
  "schema_version": 1,
  "bundle_fingerprint": "5278d7de…(64 hex)…",
  "application": "helix-staging",
  "config_revision": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "chart_digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "image_digests": ["sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"]
}
```

The worker validates the evidence against the referenced bundle (environment,
configuration commit, chart and image digests must all match the stored,
fingerprinted manifest; a contradiction fails the event) and records three
**separate** claims on the deployment observation, because they are different
statements: `bundle_status` says whether that fingerprint has a retained
approval (`approved`, `not_approved`, or `unknown` when the bundle is not in
this index); `config_revision_match` says whether Argo CD's observed
reconciliation revision equalled the declared configuration commit at
observation time; and, when `GITOPS_TRACEABILITY_RUNTIME_IMAGES` is enabled,
`runtime_image_match` says whether a read-only look at the application's pod
images through Argo CD's resource tree found the approved digests actually
running (`match`, `mismatch`, or `unverified` when pods reference tags rather
than digests — a tag cannot prove which digest ran). An approved bundle does
not imply Argo CD observed it, and neither implies the image was running.
Evidence is only processed in direct client mode, and an absent artifact
records an observation without claims rather than failing.

This repository's `deploy_release_staging` job (manual, after `publish_chart`)
writes that evidence and the CSV from the version 2 chart provenance plus the
approved bundle fingerprint you enter in `BUNDLE_FINGERPRINT`
(`scripts/deploy-evidence.sh`). It changes nothing in any cluster; it only
declares what was intended. Set `GITOPS_TRACEABILITY_DEPLOY_JOBS=deploy_release_staging`
so the poller indexes it.

To have a real workload to observe without touching the Helm-managed control
plane, the chart has an opt-in **runtime canary** (`controlPlane.enabled=false`,
`canary.enabled=true`, `image.digest` required): one idle pod that runs the
approved image with no service, secrets, ports or service-account token.
`deploy/staging/sync-runtime-canary.sh` points the Argo CD Application
`helix-staging` (own project `runtime-canary`, destination `argocd-observed`,
manual sync) at one approved commit and image digest. Sequence: approve the
bundle, sync the canary, then run `deploy_release_staging`. The worker then
compares the declared revision with Argo CD's reconciliation and the digest
pinned in the pod specs with the approved digest. A pod running a pinned
digest shows what the spec requests; it does not replace a signed attestation.


### Natural-language queries

![Read-only GitOps query assistant in the console](./docs/query-console.png)

**Why:** Give operators a single place to investigate chart versions, branch
changes, candidate Jira fixes and release origins without manually collecting
every source link.

**How it works:** The API extracts allowlisted generic keywords from the
question and sends only those keywords to Azure OpenAI to classify intent.
Deterministic code then reads the relevant authorized GitLab, Argo CD or
traceability data and returns a result with an observation time, evidence
links and limitations. The model does not receive the raw question or execute
tools. For example, ask `Compare branches between main and release/VN1`.
Unsupported or ambiguous wording is rejected.

**Full traceability** answers "where did this change come from and where is it
now?" by joining the traceability index along one chain: Jira reference → merge
request and approval → source commit → image digest → approved bundle →
deployment → runtime observation. It is deterministic: the model only
classifies the question, never sees a selector, and never builds the answer.

*Selectors.* Name exactly one anchor — `digest`, `commit_sha` (full 40 or 64
hex characters), `mr_iid`, `image_tag` (only together with
`image_repository`, because tags are mutable and not unique) or `jira_id` — or
only an environment (`application`), which traces the latest bundle observed
there. `image_repository` and `application` also narrow any anchor. Matching
uses digests and full SHAs; a tag is resolved to a digest first and short SHAs
are rejected. `digest`, `commit_sha`, `mr_iid` and `image_tag` start a trace on
their own; `jira_id` and `application` are shared with the other intents, so
set `"intent": "full_traceability"` to use them for a trace. The project must be
identifiable (give `project` unless exactly one is allowlisted).

*Authorization.* Every linked record is checked: merge requests, images and
builds must belong to the authorized project; images must be in an allowlisted
image repository (`GITOPS_BUNDLE_IMAGE_REPOSITORIES` or
`GITOPS_TRACEABILITY_IMAGE_REPOSITORY`); bundles must belong to the authorized
project and only their allowlisted environments are considered; deployments are
shown only for allowlisted applications. Records outside that scope are not
returned or counted, so they cannot be told apart from records that do not
exist.

*Status of each link.* Every link carries its evidence, an observation
timestamp and one status: `verified` (independently corroborated when indexed
or observed), `claimed` (declared but not independently verified — Jira text
references, a bundle without a retained approval, a deployment whose Argo CD
observation is not confirmed), `unknown` (no evidence either way — missing or
unavailable data, including approval evidence that GitLab could not provide) or
`conflicting` (observations contradict the declaration, such as a runtime image
that is not the approved digest). Missing data is never turned into "no" or
"verified".

*Overall status.* `through` (default `runtime`) names the last stage the question
needs: `merge_request`, `source_commit`, `image`, `bundle`, `deployment` or
`runtime`. The overall status looks only at the links required up to that stage
(plus the Jira link for Jira-anchored traces, which can therefore never be
better than `claimed` without a Jira integration): it is `verified` only when
every required link is verified, `conflicting` if any is, `unknown` if any is
missing, and otherwise `claimed`. The response lists the blocking links, so an
approved bundle, an Argo CD observation and a running image remain three
separate claims.

*Several or no matches.* The result's `outcome` is `resolved`, `ambiguous` or
`not_found`. If the selectors match more than one chain (a tag that moved to a
new digest, one Jira ID in several merge requests, a bundle deployed to several
environments) nothing is picked: the candidates are returned and the console
offers each as a button. `not_found` reports that nothing indexed matches, which
does not prove the change does not exist.

*Natural language.* Questions such as "Trace the lifecycle of commit
`<full sha>` through its approved bundle to runtime" are classified as
`full_traceability` from generic keywords only. The API then extracts selectors
from the question text deterministically — full SHAs, digests, merge request
numbers (`MR 412`, `!412`), configured Jira prefixes and allowlisted
application names — and rejects questions that name none, name more than one of
a kind, or name more than one anchor. An explicit request field is never
overridden by question text; a different anchor named in the text makes the
trace ambiguous and is rejected.

The console (Query assistant → *Trace a change end to end*) accepts the same
selectors and shows the chain with a status badge, timestamp and evidence per
link and the overall verdict. Image tags are commit-derived and mutable and
version tags such as `v1.4.2` are not published or indexed: the digest is the
image identity.

**Enable:** Queries are disabled by default. Configure:

1. `GITOPS_QUERY_ENABLED=true`, a dedicated `GITOPS_QUERY_SECRET`, and both
   nonempty allowlists `GITOPS_QUERY_APPLICATIONS` and `GITOPS_QUERY_PROJECTS`.
   Keep the query secret distinct from other service credentials.
2. `GITOPS_LLM_PROVIDER=azure_openai`, `GITOPS_LLM_MODEL`,
   `GITOPS_LLM_AZURE_ENDPOINT`, and the chosen `GITOPS_LLM_AZURE_AUTH`.
   The API identity needs access to the model. `GITOPS_LLM_ENABLED` controls
   worker advisories separately and is not required for queries.
3. HTTPS GitLab and Argo CD URLs and the API process's least-privilege
   read credentials; mounting a token for the worker does not make it available
   to the API. Jira and release-origin questions additionally need the
   configured traceability index and database.
4. For the browser, enable the console with `GITOPS_UI_ENABLED=true`, an exact
   HTTPS `GITOPS_UI_PUBLIC_ORIGIN`, Entra tenant and client IDs, a protected
   client secret, and `GITOPS_UI_ALLOWED_USERS`; run database migrations first.
   The console authenticates users and enforces origin and CSRF checks. An
   external caller can instead use `POST /queries` with `X-Query-Secret`.

The staging overlay enables queries for its explicitly listed GitLab project
and Argo CD application. Before syncing it, provision the externally managed
`gitops-query-secret` Kubernetes Secret with a distinct `GITOPS_QUERY_SECRET`
key, and grant the dedicated console identity access to the GitLab token secret
and Azure OpenAI model. The Terraform `console_query_enabled` option prepares
those narrowly scoped roles when the console and GitLab Key Vault integrations
are enabled. The chart's `apiGitlabKeyVault.enabled` mounts the GitLab token
using the console identity; `querySecret` references the separate query Secret.
Neither secret belongs in Helm values or Git. With CSI rotation disabled,
restart the API after rotating its mounted GitLab token.

**Limitations:** Chart-version resolution requires a single-source Argo CD
application with a reconciliation no more than five minutes old, `Synced`
status, and matching latest deployment-history revision and source. Missing,
stale or conflicting evidence
does not yield a version. GitLab comparisons provide changed paths and bounded
textual version hints, not a semantic diff; GitLab may omit changes without
signalling truncation. Argo CD status is not independent proof of the live
workload. Protect query results, evidence links and logs.

### Approved release bundles and drift

**Why:** Preserve a reviewable snapshot of intended chart, configuration and
image evidence, then compare it with later observations.

**How it works:** An authorized user creates a draft from an indexed build
whose provenance uses schema version 2 and includes its environments,
configuration commits and image digests. The service validates GitLab and
Harbor evidence and fingerprints the snapshot. Approval rechecks the
fingerprint and source evidence; it does not deploy. A separate drift check
compares an approved bundle with Argo CD observations and reports `match`,
`drift` or `unknown`.

**Enable:** Run migrations and configure traceability and queries first. Set
`GITOPS_BUNDLE_ENABLED=true`, a distinct `GITOPS_BUNDLE_GATEWAY_SECRET`,
`GITOPS_TEAMS_APPROVERS`, `GITOPS_BUNDLE_CONFIG_PROJECTS`, and
`GITOPS_BUNDLE_IMAGE_REPOSITORIES`. The query project allowlist must include
the chart and configuration projects, and the application allowlist must
include each environment. Give the API read-only database, GitLab, Harbor and
Argo CD access. In the CI artifact above, use `"schema_version": 2` and add an
`environments` array containing each `application`, `config_project`,
full-commit `config_revision`, and `images` with `repository` and SHA-256
`digest`. Version 1 artifacts can be indexed but cannot create a bundle.
For example, merge this field into the existing artifact:

```json
{
  "environments": [{
    "application": "viseca-prod",
    "config_project": "team/config",
    "config_revision": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "images": [{
      "repository": "team/backend",
      "digest": "sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    }]
  }]
}
```

Version 2 supports 1-20 unique applications, 1-50 images per environment and
at most 100 images overall. The CI pipeline must supply the inventory.
This repository's own chart publisher ([`scripts/publish-chart.sh`](scripts/publish-chart.sh))
emits version 2 when `CHART_ENV_APPLICATION` and
`CHART_ENV_IMAGE_REPOSITORY` are set (the `publish_chart` job sets them):
the environment's `config_project`/`config_revision` default to the pipeline's
project and commit, and the application image digest is resolved from Harbor
for the commit-derived `git-<commit12>` tag (or taken from
`CHART_ENV_IMAGE_DIGEST`), with credentials passed via a private curl config
file, never on a command line. Without those variables it still emits
version 1 with an empty fix list.

When a bundled image digest matches an indexed image publication, the bundle
manifest embeds an `image_builds` reference carrying the publish job ID, full
commit SHA, GitHub repository/run/attempt, and — when the publication links to
an indexed merged merge request — the MR IID and its ticket references. These
references are part of the fingerprinted, approved snapshot; approval fails if
the referenced publication evidence is no longer indexed or has changed
identity. An image digest without an indexed publication produces no
reference: absence of evidence is recorded as absence, not failure.

Use the authenticated console, or a separately implemented trusted
identity-verifying gateway for bundle creation and approval. The gateway must
derive the actor itself, authorize it against the approver allowlist, and
protect its secret; possession of that secret can impersonate an approver.
There is no enforced two-person rule. Gateway callers create a draft with
`POST /release-bundles` and approve it with
`POST /release-bundles/<fingerprint>/approval`; authenticated query callers
can read it or request `/release-bundles/<fingerprint>/drift/<application>`.

**Limitations:** Drift uses Argo CD's observations, not live pod image IDs.
The deployed chart digest cannot be independently observed and is always
`unknown`, so overall drift cannot be `match`. CI claims and bundle approval
are not signed attestations or proof that the declared artifacts were deployed.

### Rollback merge requests

**Why:** Make recovery reviewable by proposing a limited Git change from a
previously approved bundle, rather than automatically changing a workload.

**How it works:** An authorized operator selects a prior approved bundle and
creates a plan. The service previews only configured files that differ,
fingerprints the plan, and requires explicit approval of that fingerprint.
After rechecking the bundle, registry digests, branch head and file hashes,
execution creates a branch, commit and **draft** GitLab merge request. It does
not merge or deploy. Approval of a bundle alone is not rollback approval.

**Enable:** Disabled by default and not validated against a real GitLab
instance. Configure the bundle prerequisites, migration `0005`, a distinct
`GITOPS_ROLLBACK_GATEWAY_SECRET`, and `GITOPS_ROLLBACK_ENABLED=true`. Use the
authenticated console or an independently implemented trusted gateway that
authenticates and authorizes users, supplies the actor itself and protects
the gateway secret. Actors must be in `GITOPS_TEAMS_APPROVERS`; there is no
enforced two-person rule. Set `GITOPS_ROLLBACK_TARGETS` to an explicit
per-application mapping, for example:

```json
{"viseca-prod":{"branch":"main","files":["env/values.yaml","Chart.yaml"]}}
```

Execution also requires `GITOPS_WRITE_ENABLED=true`, which enables other GitLab
write features, including MR comments. Restrict the bot to intended projects
and `agent-rollback/*` branches. The operator must choose the baseline bundle;
each application can restore only its own configuration project and at most
20 literal paths. Files must exist at both commits, be UTF-8 and at most 64 KiB.

**Limitations:** Restoring whole files can revert unrelated changes or security
fixes. Review the diff, use protected branches and enforce independent merge
checks; the target may change after validation. A GitLab pipeline may run when
the branch or MR is created. If execution times out or crashes, its status may
be `uncertain` or `executing` even if GitLab objects were created; inspect
GitLab and the audit ledger before taking further action. A draft MR and bundle
approval do not establish that the restored configuration is safe.

### Deployment reconciliation

**Why:** Highlight differences between a successful deployment job's declared
chart versions and Argo CD's observed sync and health.

**How it works:** The worker reads the job's CSV artifact. It considers an
application healthy only when `spec.source.targetRevision` and
`status.sync.revision` both match the CSV version, sync is `Synced`, and
health is `Healthy`. This is not independent proof of the live workload.

**Enable:** Ingest successful `deploy_release_*` job events, configure the
GitLab and Argo CD read credentials, and publish the CSV artifact at
`GITOPS_DEPLOY_CSV_PATH` (default `deploy_output.csv`). It requires headers
`application,chart_version,repository`. For job polling, also configure
traceability, exact `GITOPS_TRACEABILITY_DEPLOY_JOBS` names and
`GITOPS_GITLAB_BUILD_POLL_ENABLED=true`. Adapt the contract for Git-backed
or multi-source applications.

### MCP servers

**Why:** Offer a consistent, optional read-only tool interface to GitLab,
Harbor and Argo CD without giving the model deployment authority.

**How it works:** The worker can use a separate MCP server instead of direct
clients for supported reads. Tool errors fail the event; there is no silent
fallback. Traceability indexing still uses direct clients.

**Enable:** Direct clients are the default. Configure a protected MCP server
and set `GITOPS_MCP_MODE=mcp`, `GITOPS_MCP_BASE_URL`, and a separate
`GITOPS_MCP_BEARER_TOKEN` for the worker. For the Helm deployment, see the
chart settings below.

The `gitops-mcp` process serves three independent MCP Streamable HTTP endpoints:

| Endpoint | Registered read tools |
| --- | --- |
| `/gitlab/mcp` | `gitlab_mr_changes`, `gitlab_job_artifact` |
| `/harbor/mcp` | `harbor_artifact` |
| `/argocd/mcp` | `argocd_application` |

Tool responses use MCP structured content. The artifact tool returns base64
and limits the downloaded artifact to 8 MiB. An upstream error is returned as
an MCP tool error; the worker marks the event failed rather than falling back
to direct clients. The server requires `Authorization: Bearer <token>` on
every MCP request. It also checks allowed Host and Origin headers; empty
tokens and empty Host allowlists fail closed. `/health/live` is unauthenticated.
The shared token is not an MCP OAuth authorization server: external clients
must be configured to send the bearer token themselves.

The MCP application listens on plaintext HTTP on port 8001 and **does not
provide TLS**. In Kubernetes, put it behind a trusted TLS-terminating proxy or
service mesh with an encrypted, authenticated connection to the backend;
restrict access to the backend with network policy. Set `MCP_ALLOWED_HOSTS`
to the Host header forwarded by that proxy, including the port when present.
The worker's `MCP_BASE_URL` must be HTTPS with certificate validation enabled.
Use separate, read-only GitLab, Harbor and Argo CD credentials in the server
secret. Direct-mode workers and the existing GitLab comment outbox still use
their own integration credentials.

For local development only, set `GITOPS_MCP_BEARER_TOKEN` and the upstream
credentials in both relevant processes, start `gitops-mcp`, and set the worker's
`GITOPS_MCP_MODE=mcp`, `GITOPS_MCP_BASE_URL=http://127.0.0.1:8001`, and
`GITOPS_MCP_ALLOW_INSECURE_LOOPBACK=true`. The token values must match. Never
use the loopback HTTP exception for remote traffic.

The Helm chart keeps the MCP deployment disabled by default. To enable it,
set `mcp.enabled=true`, `mcp.existingSecret` to a separately managed Secret
containing the token and upstream read credentials, and `mcp.allowedHosts`
to the forwarded Host allowlist. Configure TLS proxying separately, then set
the worker's `GITOPS_MCP_MODE` and `GITOPS_MCP_BASE_URL` through chart `env`
and its bearer token through the worker's existing Secret. The chart's MCP
Service is plaintext and must not be exposed directly as a secure endpoint.

### Model advisories

**Why:** Help operators understand routing and reconciliation findings without
letting an AI model decide policy or take action.

**How it works:** The worker can request JSON advisories after it has evaluated
an MR or reconciled a deployment. They appear in the event result as
`advisory.status=generated` with a summary and recommendations. If the
provider or output validation fails, the deterministic result remains intact
and the event result contains `advisory.status=failed`; the worker logs the
error type. There is no model-driven tool calling, automatic posting, promotion,
or rollback. The model is not used when no routing findings exist.

The only data sent to either provider is a fixed system instruction and an
allowlisted task and finding category. The adapter does **not** send paths,
diffs, source code, job IDs, project IDs, tenant names, chart versions,
credentials, or raw errors.

**Enable:** Model advisories are disabled by default. To use Azure OpenAI,
configure the worker with `GITOPS_LLM_ENABLED=true`, `GITOPS_LLM_PROVIDER=azure_openai`,
`GITOPS_LLM_AZURE_ENDPOINT=https://<resource>.openai.azure.com`, and
`GITOPS_LLM_MODEL=<deployment-name>`. The deployed model must support Chat
Completions JSON mode and `max_completion_tokens`. Only HTTPS Azure OpenAI or
Foundry resource hostnames are accepted; the adapter appends `/openai/v1/`.

- For Azure-managed hosts, use `GITOPS_LLM_AZURE_AUTH=managed_identity` and
  optionally `GITOPS_LLM_AZURE_CLIENT_ID` for a user-assigned identity.
- For AKS workload identity, use `GITOPS_LLM_AZURE_AUTH=workload_identity`.
  Configure an AKS OIDC issuer, the federated identity credential and Azure
  RBAC, then set chart `azureWorkloadIdentity.enabled=true` and
  `azureWorkloadIdentity.clientId`. The worker is labeled for the AKS
  workload-identity webhook; Kubernetes API token automount remains disabled.
- For API-key authentication, set `GITOPS_LLM_AZURE_AUTH=api_key` and
  `GITOPS_LLM_AZURE_API_KEY` from the worker's externally managed Secret.
  Never place keys in Helm values or source control.

Grant the selected identity the **Cognitive Services OpenAI User** role on the
resource. Token authentication uses the `https://cognitiveservices.azure.com/.default`
audience for Azure OpenAI endpoints and `https://ai.azure.com/.default` for
Foundry endpoints. A configured Azure resource and model deployment are
prerequisites; this project does not create them. Mocked tests alone do not
verify Azure authentication or inference; validate the configured deployment.

For a future self-hosted model, select `GITOPS_LLM_PROVIDER=self_hosted`, set
`GITOPS_LLM_SELF_HOSTED_BASE_URL` to its OpenAI-compatible `/v1` endpoint,
`GITOPS_LLM_SELF_HOSTED_API_KEY` from a secret, and `GITOPS_LLM_MODEL` to its
model identifier. The server must support Chat Completions, JSON mode and
`max_completion_tokens`. HTTPS is mandatory except for explicitly enabled
loopback-only development using `GITOPS_LLM_ALLOW_INSECURE_LOOPBACK=true`.

#### Rollout risk, typed facts, shadow mode and clarification

- **Risk rubric** (`app/risk.py`, version 3): trace results and triage incidents carry a deterministic, versioned `risk` (low, medium, high or unknown) with named factors, unknown inputs and the inputs used. Besides link statuses it weighs the environment class (`GITOPS_RISK_PRODUCTION_APPLICATIONS`; an application not configured is `unclassified`, never assumed), the age of the deployment observation, whether any of the last three recorded deployments of that application were not healthy, **the size and file areas of the change** (see below), **how often the application was seen degraded in the last seven days** (from the audited triage incidents; an application with no triage record has *unknown* incident history, not a clean one) and, if a metrics source is configured, **canary metric buckets**. Anything not available is listed as an unknown input and never guessed. The risk is separate from the overall verdict, never produced by a model, and its weights are judgment; every response says so.
- **Change profile** (`app/agents/diff_profile.py`, migration `0011`): when a merged merge request is indexed, its diff is reduced in code to a size bucket (`small`, `medium`, `large` by files and changed lines), counts and the kinds of file it touches (`deployment`, `values`, `chart`, `ci`, `application_code`, `tests`, `docs`, `other`). Only counts and area names are stored, never diff text. A diff GitLab reports as incomplete, or one that could not be read, leaves the size unknown. A change that touches deployment manifests, values, chart or CI adds a factor; docs-only and test-only changes add none. Merge requests indexed before migration `0011` have no profile until re-indexed with `gitops-traceability-backfill --mr-iid`.
- **Canary metrics** (`app/metrics.py`, opt-in): with `GITOPS_METRICS_URL` set to a Prometheus-compatible HTTPS endpoint, the control plane runs three fixed query templates (error rate, p95 latency, container restarts) with the validated application name substituted in, and keeps only the buckets `normal`, `elevated` or `high` against judgment thresholds. No caller or model chooses a query; an unreachable or empty source is a missing input, never a healthy reading. It is covered by unit tests with a mocked endpoint; staging has no metrics source, so it has not been exercised against a real Prometheus.
- **Pre-promotion check** (`app/promotion_precheck.py`, `GET /release-bundles/{fingerprint}/precheck`, shown in the console beside "Approve reviewed bundle"): for each environment and image the bundle carries, it runs the same trace and rubric through the image stage and reports the risk with its factors and unknowns, plus the worst level overall. It is advisory: it never blocks, approves or promotes, it does not inspect rendered manifests or runtime beyond the optional metrics, and an image that is not indexed is reported as not assessed, never as low risk. It uses read authentication, not the approval gateway secret.
- **Calibration evidence** (`app/risk_calibration.py`): `gitops-reports calibration` groups the deployments in `trace_deployments` by evidence profile and shows how often each ended not healthy, and whether an unhealthy previous deployment predicts the next. It reports `ready_to_calibrate: false` until there are at least 100 deployments with a health reading (30 per profile), and it never changes the weights.
- **Typed facts** (`app/llm/facts.py`): with `GITOPS_ADVISORY_MODE` set, the model receives only coded facts from a closed vocabulary (for example `link:bundle:claimed`, `state:degraded`, `env:production`, `history:unhealthy`), never free text or identifiers. The summary and every recommendation must each cite supplied facts, and the text must contain no URLs or identifiers, and no recommendation may be phrased as an action or process change (deploy, approve, increase, enable and similar), because recommendations are checks for a reviewer; otherwise the commentary is dropped (after one retry) and the deterministic answer stands alone. Visible commentary is labelled and shown beside the deterministic result.
- **Shadow mode**: `shadow` records each commentary as an `advisory_shadow` audit event without showing it. `gitops-reports advisory` summarises status counts, failure rate and cited facts. That shows whether commentary is well formed and grounded, not whether it is right: comparing it with what reviewers actually decided is not built, because reviewer decisions other than bundle approvals are not recorded.
- **Ambiguous questions**: the classifier also sees the *kinds* of identifiers present (`APPLICATION`, `MERGE_REQUEST`, `COMMIT_SHA`, `DIGEST`, `JIRA`), never their values. A question such as "viseca-prod?" or one with two plausible readings returns a `clarification` with buttons instead of a guess; choosing one resubmits the same question with an explicit `intent`, which skips the model. Every answer states how it was understood and offers the other readings that have the identifiers they need ("Not what you meant?"). Writes and unsupported questions are still refused.
- **Follow-up questions**: the console echoes what the previous answer was about (`context`: an application, or one of a merge request, digest or commit SHA). A question that names nothing itself and reads as a follow-up ("and its bundle?", "is it running?") reuses that context, with the stage taken from its words, and the answer says exactly what was assumed. A health question is never turned into a trace, explicit identifiers always win, and nothing is carried for writes.
- **Measuring routing** (`app/query_metrics.py`): every query leaves a `query_outcome` audit event holding only the outcome, intent, allowlisted keywords and identifier kinds, never the question or any value. `gitops-reports queries` gives answered, clarification and unsupported rates and the most common refused keyword sets, which is the evidence for extending the keyword lexicon. `gitops-reports evaluate` runs the curated `config/question_set.yaml` through the configured classifier (paced, with one retry after a rate limit and errors reported by type; generic keywords and identifier kinds only, nothing looked up) and reports intent accuracy, clarification rate, unsupported rate and the misses.

### Preflight in your release pipeline

**Why:** Catch missing tenant ConfigMap keys before building a chart.

**How it works:** A standalone CLI renders the baseline and tenant charts,
then compares ConfigMap keys. It is not automatically invoked by the worker.

**Enable:** Install the package and Helm in a **network-isolated** CI runner,
mount the chart and values read-only, and run (paths below are examples):

```sh
gitops-preflight --chart ./chart --baseline ./values/vn_base.yaml \
  --tenant ./values/clientdemo.yaml --tenant ./values/vn_base.yaml \
  --tenant ./values/vbl.yaml --tenant ./values/payfare.yaml \
  --tenant ./values/viseca.yaml
```

Require this command to exit successfully before `build_and_push_chart`.
The isolation is a responsibility of the runner platform, not the application.
The API service does not invoke Helm or have Kubernetes API access.
