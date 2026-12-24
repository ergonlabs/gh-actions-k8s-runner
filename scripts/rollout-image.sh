#!/usr/bin/env bash
# Point both scale sets at a runner image tag and check the result:
#   scripts/rollout-image.sh <tag>
# Undo is the same command with the previous tag. Refuses while any runner has a job, and
# when the root disk is too full to take the image (kubelet evicts runners below 5% free).
set -euo pipefail
TAG=${1:?usage: rollout-image.sh <tag>}
[[ $TAG =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}[a-z]?$ ]] || { echo "not a date tag: $TAG"; exit 1; }
cd "$(dirname "$0")/.."
export KUBECONFIG=${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}
REPO=localhost:5001/ergonlabs/actions-runner
F=(manifests/20-scale-set.yaml manifests/21-scale-set-small.yaml)
curl -fsS -o /dev/null -H 'Accept: application/vnd.docker.distribution.manifest.v2+json' \
  "http://localhost:5001/v2/ergonlabs/actions-runner/manifests/$TAG" || { echo "$TAG is not in the registry"; exit 1; }
FREE=$(df --output=avail -BG / | tail -1 | tr -dc 0-9)
[ "$FREE" -ge 10 ] || { echo "only ${FREE} GB free on /, need 10"; exit 1; }
busy() { kubectl get ephemeralrunner -n arc-runners -o jsonpath='{range .items[*]}{.status.jobDisplayName}{"\n"}{end}' | grep -c . || true; }
# GitHub knows about a run up to a minute before the runner's status does (missed one 2026-12-24)
R=$(gh api 'repos/ergonlabs/sugarmaple-app/actions/runs?per_page=50' --jq '[.workflow_runs[]|select(.status!="completed" and .name=="CI")]|length')
[ "$R" = 0 ] || { echo "$R CI run(s) active in sugarmaple-app; try again when CI is idle"; exit 1; }
B=$(busy); [ "$B" = 0 ] || { echo "$B runner(s) have a job; try again when CI is idle"; exit 1; }
OLD=$(grep -hoE "$REPO:[^ ]+" "${F[@]}" | sort -u)
[ "$(grep -hE "^ +image: $REPO:" "${F[@]}" | wc -l)" = 3 ] || { echo "expected the tag in 3 places"; exit 1; }
echo "from: $OLD"; echo "to:   $REPO:$TAG"; date -u +'applying at %H:%M:%SZ'
sed -i -E "s#(^ +image: $REPO:).*#\1$TAG#" "${F[@]}"
kubectl apply -f "${F[0]}" -f "${F[1]}"
for _ in $(seq 60); do
  P=$(kubectl get pods -n arc-runners -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{" "}{.spec.containers[0].image}{"\n"}{end}' \
      | awk -v i="$REPO:$TAG" '$2=="Running" && $3==i {print $1}' | sort | sed -n 1p)
  [ -n "$P" ] && break; sleep 5
done
[ -n "${P:-}" ] || { echo "no runner came up on $TAG within 5 min"; exit 1; }
date -u +"$P running at %H:%M:%SZ"
echo "Now run scripts/verify.sh, then commit the manifests."
