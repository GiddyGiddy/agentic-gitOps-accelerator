#!/bin/sh
# Points the observing Argo CD Application helix-staging at one approved commit and image
# digest, then requests a manual sync. The result is an idle, digest-pinned canary pod in
# argocd-observed; it never touches the Helm-managed control plane in gitops-staging.
#
#   COMMIT=<40-hex configuration revision> IMAGE_DIGEST=sha256:<64-hex> sh sync-runtime-canary.sh
#
# Run it only for a commit whose release bundle was approved. The repository registry is
# the AKS-attached ACR; the digest is the same one that Harbor holds for the image.
set -eu

: "${COMMIT:?COMMIT is required}"
: "${IMAGE_DIGEST:?IMAGE_DIGEST is required}"
IMAGE_REPOSITORY="${IMAGE_REPOSITORY:-inventarmindde4cc0.azurecr.io/agentic-gitops-staging}"
NAMESPACE=argocd-observed
printf '%s\n' "$COMMIT" | grep -Eq '^[a-f0-9]{40}$' || { echo "COMMIT must be a full 40-character SHA" >&2; exit 1; }
printf '%s\n' "$IMAGE_DIGEST" | grep -Eq '^sha256:[a-f0-9]{64}$' || { echo "IMAGE_DIGEST is invalid" >&2; exit 1; }
printf '%s\n' "$IMAGE_REPOSITORY" | grep -Eq '^[a-z0-9.-]+(/[a-z0-9._-]+)+$' || { echo "IMAGE_REPOSITORY is invalid" >&2; exit 1; }

kubectl get namespace "$NAMESPACE" > /dev/null

kubectl apply -f - <<EOF
apiVersion: argoproj.io/v1alpha1
kind: AppProject
metadata:
  name: runtime-canary
  namespace: argocd
spec:
  description: Idle digest-pinned canary used to observe which image runs
  sourceRepos:
    - https://github.com/GiddyGiddy/agentic-gitOps-accelerator.git
  destinations:
    - server: https://kubernetes.default.svc
      namespace: $NAMESPACE
  clusterResourceWhitelist: []
  # Argo CD only shows child resources the project permits; the ReplicaSet and Pod entries
  # let the resource tree expose the running pods' images. The manifests contain only the Deployment.
  namespaceResourceWhitelist:
    - group: apps
      kind: Deployment
    - group: apps
      kind: ReplicaSet
    - group: ""
      kind: Pod
---
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: helix-staging
  namespace: argocd
spec:
  project: runtime-canary
  source:
    repoURL: https://github.com/GiddyGiddy/agentic-gitOps-accelerator.git
    targetRevision: $COMMIT
    path: deploy/helm/helix-gitops-agents
    helm:
      releaseName: helix-staging
      parameters:
        - name: controlPlane.enabled
          value: "false"
        - name: canary.enabled
          value: "true"
        - name: image.repository
          value: $IMAGE_REPOSITORY
          forceString: true
        - name: image.digest
          value: $IMAGE_DIGEST
          forceString: true
  destination:
    server: https://kubernetes.default.svc
    namespace: $NAMESPACE
  syncPolicy:
    syncOptions:
      - Prune=false
      - FailOnSharedResource=true
EOF

# Clear any earlier operation, then request one manual sync of exactly this commit.
kubectl -n argocd patch application helix-staging --type merge \
  -p "{\"operation\":{\"sync\":{\"revision\":\"$COMMIT\"}}}"
echo "Sync requested for $COMMIT with $IMAGE_DIGEST"
