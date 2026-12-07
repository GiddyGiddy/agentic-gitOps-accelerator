#!/bin/sh
# Declares what this pipeline intended to deploy. It changes nothing in any cluster:
# Argo CD performs the sync, and the control plane compares this declaration with what
# Argo CD and the workload actually report.
set -eu
set +x

application="${DEPLOY_APPLICATION:-helix-staging}"
provenance=gitops-provenance.json
rm -f gitops-deploy-evidence.json deploy_output.csv

: "${CI_COMMIT_SHA:?CI_COMMIT_SHA is required}"
: "${CI_PROJECT_PATH:?CI_PROJECT_PATH is required}"
: "${BUNDLE_FINGERPRINT:?Run this manual job with the approved bundle fingerprint in BUNDLE_FINGERPRINT}"
printf '%s\n' "$BUNDLE_FINGERPRINT" | grep -Eq '^[a-f0-9]{64}$' || {
  echo "BUNDLE_FINGERPRINT must be a 64-character lowercase hexadecimal fingerprint" >&2
  exit 1
}
printf '%s\n' "$application" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$' || {
  echo "DEPLOY_APPLICATION is invalid" >&2
  exit 1
}
[ -f "$provenance" ] || {
  echo "$provenance is missing; this job needs the chart provenance from publish_chart" >&2
  exit 1
}
[ "$(wc -c < "$provenance")" -le 65536 ] || {
  echo "$provenance is too large" >&2
  exit 1
}

# The provenance is a single line written by scripts/publish-chart.sh: the chart digest
# comes first and the one environment image digest second.
grep -q '"schema_version":2' "$provenance" || {
  echo "Version 2 chart provenance is required" >&2
  exit 1
}
[ "$(grep -o '"commit_sha":"[a-f0-9]*"' "$provenance" | head -n 1)" = "\"commit_sha\":\"$CI_COMMIT_SHA\"" ] || {
  echo "Chart provenance was not produced for this commit" >&2
  exit 1
}
[ "$(grep -o '"application":"[^"]*"' "$provenance" | wc -l)" -eq 1 ] \
  && grep -q "\"application\":\"$application\"" "$provenance" || {
  echo "Chart provenance does not describe exactly the application $application" >&2
  exit 1
}
config_revision=$(grep -o '"config_revision":"[a-f0-9]*"' "$provenance" | sed 's/.*:"\(.*\)"/\1/')
[ "$config_revision" = "$CI_COMMIT_SHA" ] || {
  echo "The environment configuration revision must equal this pipeline's commit" >&2
  exit 1
}
digests=$(grep -oE '"digest":"sha256:[a-f0-9]{64}"' "$provenance" | sed 's/.*:"\(.*\)"/\1/')
[ "$(printf '%s\n' "$digests" | wc -l)" -eq 2 ] || {
  echo "Chart provenance must contain exactly one chart digest and one image digest" >&2
  exit 1
}
chart_digest=$(printf '%s\n' "$digests" | sed -n 1p)
image_digest=$(printf '%s\n' "$digests" | sed -n 2p)
[ "$chart_digest" != "$image_digest" ] || {
  echo "Chart and image digests must differ" >&2
  exit 1
}

printf '{"schema_version":1,"bundle_fingerprint":"%s","application":"%s","config_revision":"%s","chart_digest":"%s","image_digests":["%s"]}\n' \
  "$BUNDLE_FINGERPRINT" "$application" "$config_revision" "$chart_digest" "$image_digest" > gitops-deploy-evidence.json
# Argo CD tracks this application by commit, so the commit is its expected revision.
printf 'application,chart_version,repository\n%s,%s,%s\n' "$application" "$config_revision" "$CI_PROJECT_PATH" > deploy_output.csv
cat gitops-deploy-evidence.json
