#!/bin/sh
set -eu
set +x

chart=deploy/helm/helix-gitops-agents
name=helix-gitops-agents
host=harbor.giddyitsolutions.com
project=charts

rm -f gitops-provenance.json
: "${CI_COMMIT_SHA:?CI_COMMIT_SHA is required}"
: "${CI_PIPELINE_ID:?CI_PIPELINE_ID is required}"
: "${CI_JOB_ID:?CI_JOB_ID is required}"
: "${HARBOR_USERNAME:?HARBOR_USERNAME is required}"
: "${HARBOR_PASSWORD_FILE:?HARBOR_PASSWORD_FILE is required}"
printf '%s\n' "$CI_COMMIT_SHA" | grep -Eq '^([a-f0-9]{40}|[a-f0-9]{64})$'
printf '%s\n' "$CI_PIPELINE_ID" "$CI_JOB_ID" | grep -Ev '^[1-9][0-9]*$' > /dev/null && {
  echo "Invalid pipeline or job ID" >&2
  exit 1
}

metadata=$(helm show chart "$chart")
chart_name=$(printf '%s\n' "$metadata" | sed -n 's/^name: //p')
base_version=$(printf '%s\n' "$metadata" | sed -n 's/^version: //p')
if [ "$chart_name" != "$name" ] || [ "$(printf '%s\n' "$base_version" | wc -l)" -ne 1 ] \
  || ! printf '%s\n' "$base_version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  echo "Chart name or base version is invalid" >&2
  exit 1
fi
version="${base_version}-ci.${CI_PIPELINE_ID}.${CI_JOB_ID}"
temp_dir=$(mktemp -d)
package="$temp_dir/$name-$version.tgz"
export HELM_REGISTRY_CONFIG="$temp_dir/registry.json"
cleanup() {
  rm -f "$HELM_REGISTRY_CONFIG" "$package" "$temp_dir/push.log" "$temp_dir/curl.cfg"
  rmdir "$temp_dir"
}
trap cleanup EXIT

helm lint "$chart"
helm package "$chart" --version "$version" --destination "$temp_dir"
helm registry login "$host" --username "$HARBOR_USERNAME" --password-stdin < "$HARBOR_PASSWORD_FILE"
# helm writes the push result to stderr; capture both streams.
helm push "$package" "oci://$host/$project" > "$temp_dir/push.log" 2>&1
digest=$(sed -n 's/^Digest: //p' "$temp_dir/push.log")
if [ "$(grep -c '^Digest: ' "$temp_dir/push.log" || true)" -ne 1 ] \
  || ! printf '%s\n' "$digest" | grep -Eq '^sha256:[a-f0-9]{64}$'; then
  echo "Helm did not return exactly one valid OCI digest" >&2
  exit 1
fi
cat "$temp_dir/push.log"

application="${CHART_ENV_APPLICATION:-}"
if [ -z "$application" ]; then
  # Version 1 provenance: chart identity only, no environment inventory.
  printf '{"schema_version":1,"commit_sha":"%s","chart":{"name":"%s","version":"%s","harbor_project":"%s","harbor_repository":"%s","tag":"%s","digest":"%s"},"fixes":[]}\n' \
    "$CI_COMMIT_SHA" "$name" "$version" "$project" "$name" "$version" "$digest" > gitops-provenance.json
  exit 0
fi

config_project="${CHART_ENV_CONFIG_PROJECT:-${CI_PROJECT_PATH:?CI_PROJECT_PATH or CHART_ENV_CONFIG_PROJECT is required for version 2 provenance}}"
config_revision="${CHART_ENV_CONFIG_REVISION:-$CI_COMMIT_SHA}"
image_repository="${CHART_ENV_IMAGE_REPOSITORY:?CHART_ENV_IMAGE_REPOSITORY is required for version 2 provenance}"
printf '%s\n' "$application" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$'
printf '%s\n' "$config_project" | grep -Eq '^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+$'
printf '%s\n' "$config_revision" | grep -Eq '^([a-f0-9]{40}|[a-f0-9]{64})$'
printf '%s\n' "$image_repository" | grep -Eq '^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)+$'

image_digest="${CHART_ENV_IMAGE_DIGEST:-}"
if [ -z "$image_digest" ]; then
  command -v curl > /dev/null || {
    echo "curl is required to resolve the image digest from Harbor; set CHART_ENV_IMAGE_DIGEST instead" >&2
    exit 1
  }
  image_tag="git-$(printf '%s' "$CI_COMMIT_SHA" | cut -c1-12)"
  image_project=${image_repository%%/*}
  image_path=${image_repository#*/}
  encoded_path=$(printf '%s' "$image_path" | sed 's|/|%252F|g')
  old_umask=$(umask)
  umask 077
  printf 'user = "%s:%s"\n' "$HARBOR_USERNAME" "$(cat "$HARBOR_PASSWORD_FILE")" > "$temp_dir/curl.cfg"
  umask "$old_umask"
  response=$(curl -fsS --config "$temp_dir/curl.cfg" \
    "https://$host/api/v2.0/projects/$image_project/repositories/$encoded_path/artifacts/$image_tag")
  rm -f "$temp_dir/curl.cfg"
  image_digest=$(printf '%s' "$response" | grep -oE '"digest": *"sha256:[a-f0-9]{64}"' | head -n 1 \
    | grep -oE 'sha256:[a-f0-9]{64}')
fi
printf '%s\n' "$image_digest" | grep -Eq '^sha256:[a-f0-9]{64}$' || {
  echo "Image digest for the published application image could not be resolved" >&2
  exit 1
}

printf '{"schema_version":2,"commit_sha":"%s","chart":{"name":"%s","version":"%s","harbor_project":"%s","harbor_repository":"%s","tag":"%s","digest":"%s"},"fixes":[],"environments":[{"application":"%s","config_project":"%s","config_revision":"%s","images":[{"repository":"%s","digest":"%s"}]}]}\n' \
  "$CI_COMMIT_SHA" "$name" "$version" "$project" "$name" "$version" "$digest" \
  "$application" "$config_project" "$config_revision" "$image_repository" "$image_digest" > gitops-provenance.json
