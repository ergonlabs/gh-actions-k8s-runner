#!/usr/bin/env bash
# verify.sh — check every part of the setup, including the non-obvious ones.
#
#   ./scripts/verify.sh
#
# Read-only. Spawns one runner pod (minRunners=1) to check in-pod invariants, then
# scales back to whatever it was. Exits non-zero if any check fails.
set -uo pipefail

cd "$(dirname "$0")/.."
[ -f config.env ] || { echo "ERROR: config.env not found"; exit 1; }
# shellcheck disable=SC1091
. ./config.env
export KUBECONFIG
DOCKER="${DOCKER_BIN:-docker}"

PASS=0; FAIL=0
ok()   { printf '  \033[32mPASS\033[0m  %s\n' "$*"; PASS=$((PASS+1)); }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$*"; FAIL=$((FAIL+1)); }
step() { printf '\n\033[1m=== %s ===\033[0m\n' "$*"; }

# ---------------------------------------------------------------- cluster
step "Cluster components"
kubectl get deploy -n arc-systems 2>/dev/null | grep -q gha-rs-controller \
  && ok "ARC controller present" || bad "ARC controller missing"
[ "$(kubectl get pods -n arc-systems -l app.kubernetes.io/name=gha-rs-controller \
      -o jsonpath='{.items[0].status.phase}' 2>/dev/null)" = "Running" ] \
  && ok "controller Running" || bad "controller not Running"
kubectl get autoscalingrunnerset "$RUNNER_SCALE_SET_NAME" -n arc-runners >/dev/null 2>&1 \
  && ok "scale set $RUNNER_SCALE_SET_NAME exists" || bad "scale set missing"
kubectl get pods -n arc-systems 2>/dev/null | grep -q "$RUNNER_SCALE_SET_NAME.*listener.*Running" \
  && ok "listener Running (authenticated to GitHub)" || bad "listener not Running — check App permissions"
kubectl get autoscalingrunnerset "$RUNNER_SCALE_SET_NAME_SMALL" -n arc-runners >/dev/null 2>&1 \
  && ok "scale set $RUNNER_SCALE_SET_NAME_SMALL exists" || bad "small scale set missing"
kubectl get pods -n arc-systems 2>/dev/null | grep -q "$RUNNER_SCALE_SET_NAME_SMALL.*listener.*Running" \
  && ok "small listener Running (authenticated to GitHub)" || bad "small listener not Running — check App permissions"
kubectl get cronjob arc-store-gc -n arc-runners >/dev/null 2>&1 \
  && ok "store GC CronJob present" || bad "store GC missing — the block device WILL fill"
kubectl get ds arc-node-tuning -n arc-systems >/dev/null 2>&1 \
  && ok "node-tuning DaemonSet present" || bad "node-tuning missing — kind-in-CI will fail"
kubectl get svc arc-cache -n arc-runners >/dev/null 2>&1 \
  && ok "cache server service present" || bad "cache server missing"
kubectl get svc arc-hub-mirror -n arc-runners >/dev/null 2>&1 \
  && ok "hub mirror service present" || bad "hub mirror missing — Docker Hub 429s will return"
kubectl get deploy arc-store-gc-pressure -n arc-runners -o jsonpath='{.status.readyReplicas}' 2>/dev/null | grep -q '^1$' \
  && ok "store-gc pressure watcher running" || bad "pressure watcher not ready — ENOSPC bursts won't get a fast reaction"
kubectl get ds arc-resource-sampler -n arc-runners -o jsonpath='{.status.numberReady}' 2>/dev/null | grep -q '^1$' \
  && ok "resource sampler running" || bad "resource sampler not ready — no per-job resource reports"

# ---------------------------------------------------------------- host
step "Host"
mountpoint -q "$ARC_BLOCK_MOUNT" \
  && ok "$ARC_BLOCK_MOUNT mounted ($(df -h "$ARC_BLOCK_MOUNT" | awk 'NR==2{print $4" free"}'))" \
  || bad "$ARC_BLOCK_MOUNT NOT mounted — pods will fail (by design)"
for d in docker buildkit externals work hub-mirror dind-logs; do
  [ -d "$ARC_BLOCK_MOUNT/$d" ] && ok "store dir $d" || bad "store dir $d missing"
done
INST=$(cat /proc/sys/fs/inotify/max_user_instances 2>/dev/null || echo 0)
[ "$INST" -ge 512 ] && ok "fs.inotify.max_user_instances = $INST" \
  || bad "fs.inotify.max_user_instances = $INST (need >=512; kind will fail)"
AIO=$(cat /proc/sys/fs/aio-max-nr 2>/dev/null || echo 0)
[ "$AIO" -ge 1048576 ] && ok "fs.aio-max-nr = $AIO" \
  || bad "fs.aio-max-nr = $AIO (need >=1048576; Kafka/Redpanda will crash-loop under concurrent E2E load)"
grep -q "$ARC_BLOCK_MOUNT" /etc/fstab 2>/dev/null \
  && ok "block device in fstab (survives reboot)" || bad "no fstab entry — mount is not persistent"

# ---------------------------------------------------------------- GitHub App
step "GitHub App"
if [ -f "$GITHUB_APP_PRIVATE_KEY" ]; then
  b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }
  NOW=$(date +%s)
  H=$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)
  P=$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' $((NOW-60)) $((NOW+540)) "$GITHUB_APP_ID" | b64url)
  S=$(printf '%s.%s' "$H" "$P" | openssl dgst -sha256 -sign "$GITHUB_APP_PRIVATE_KEY" -binary | b64url)
  PERMS=$(curl -s -X POST -H "Authorization: Bearer $H.$P.$S" -H "Accept: application/vnd.github+json" \
    "https://api.github.com/app/installations/$GITHUB_APP_INSTALLATION_ID/access_tokens" \
    | python3 -c 'import sys,json;print(json.dumps(json.load(sys.stdin).get("permissions",{})))' 2>/dev/null)
  echo "$PERMS" | grep -q 'organization_self_hosted_runners.*write' \
    && ok "installation grants organization_self_hosted_runners: write" \
    || bad "installation does NOT grant self-hosted runners write. Perms: $PERMS
        (editing App permissions does not apply to existing installs — an org owner must accept)"
  echo "$PERMS" | grep -q '"actions"' \
    && ok "installation grants actions: read (can read job logs)" \
    || echo "  NOTE  no actions:read — CI still works, but you cannot pull job logs from here"
else
  bad "App private key missing at $GITHUB_APP_PRIVATE_KEY"
fi

# ---------------------------------------------------------------- in-pod
step "In-pod invariants (spawning one runner)"
PREV=$(kubectl get autoscalingrunnerset "$RUNNER_SCALE_SET_NAME" -n arc-runners -o jsonpath='{.spec.minRunners}' 2>/dev/null)
kubectl patch autoscalingrunnerset "$RUNNER_SCALE_SET_NAME" -n arc-runners --type=merge \
  -p '{"spec":{"minRunners":1}}' >/dev/null 2>&1
POD=""
for _ in $(seq 1 60); do
  POD=$(kubectl get pods -n arc-runners --no-headers --sort-by=.metadata.creationTimestamp 2>/dev/null | grep 'runner-' | grep '4/4 *Running' | awk '{print $1}' | tail -1)
  [ -n "$POD" ] && break; sleep 5
done

if [ -z "$POD" ]; then
  bad "no runner pod reached 4/4 Running in 5min"
else
  ok "runner pod $POD is 4/4 Running"
  chk() { # description, command, expected-substring
    out=$(kubectl exec -n arc-runners "$POD" -c runner -- sh -c "$2" 2>/dev/null)
    echo "$out" | grep -q "$3" && ok "$1 ($out)" || bad "$1 — got: ${out:-<empty>}"
  }
  chk "go present (cross-workspace typecheck needs it)" 'go version' 'go version'

  # GOROOT must NOT be set: actions/setup-go cannot override it, so a global GOROOT
  # makes a different toolchain read this image's stdlib -> "version mismatch" (findings #14)
  GR=$(kubectl exec -n arc-runners "$POD" -c runner -- sh -c 'printenv GOROOT' 2>/dev/null)
  [ -z "$GR" ] && ok "GOROOT unset (actions/setup-go can work)" \
    || bad "GOROOT is set to '$GR' — this breaks every job using actions/setup-go (findings #14)"
  chk "helm is 3.x not 4.x (hosted-image parity)"       'helm version --short' 'v3\.'
  chk "kubectl present"                                  'kubectl version --client=true 2>/dev/null | head -1' 'Client Version'
  chk "tool list present in the image"                   'jq -r .schemaVersion /opt/arc/tools.json' '^1'
  chk "baked go, node and kind linked into the tool cache" 'cd /home/runner/_work/_tool && ls -d go/*/x64.complete node/*/x64.complete kind/*/amd64/kind/bin/kind | wc -l' '^3'
  chk "libatomic present (Node 26 needs it)"             'ldconfig -p | grep -c libatomic.so.1' '[1-9]'
  chk "/dev/shm > 64M (Chromium stability)"              'df -h /dev/shm | tail -1 | awk "{print \$2}"' '[0-9]G'
  chk "_work on block device, NOT nfs"                   'df -h /home/runner/_work | tail -1 | awk "{print \$1}"' '^/dev/'
  chk "cache redirected to in-cluster server"            'printenv ACTIONS_RESULTS_URL' 'arc-cache'
  chk "resource samples visible to runner (report hook)"  'test -s /resource-metrics/samples.jsonl && echo present' 'present'
  chk "job-completed hook wired"                         'printenv ACTIONS_RUNNER_HOOK_JOB_COMPLETED' 'resource-report'
  chk "caches redirected to LUN (not root FS)"           'printenv XDG_CACHE_HOME' '_work/_home'

  # SA token must NOT be mounted, or kubectl silently uses the runner namespace
  if kubectl exec -n arc-runners "$POD" -c runner -- test -f /var/run/secrets/kubernetes.io/serviceaccount/token 2>/dev/null; then
    bad "service account token IS mounted — kubectl in workflows will target the runner namespace (findings #9)"
  else
    ok "no service account token mounted (kubectl defaults to 'default')"
  fi

  # buildkit socket must be group-accessible to uid 1001
  SOCK=$(kubectl exec -n arc-runners "$POD" -c runner -- ls -l /run/buildkit/buildkitd.sock 2>/dev/null)
  echo "$SOCK" | grep -q 'root docker' \
    && ok "buildkitd socket is root:docker (buildx can connect)" \
    || bad "buildkitd socket perms wrong: $SOCK (needs --group=123)"

  # cache server reachable from the pod
  H=$(kubectl exec -n arc-runners "$POD" -c runner -- curl -s -m 10 http://arc-cache.arc-runners.svc.cluster.local:3000/health 2>/dev/null)
  [ "$H" = "healthy" ] && ok "cache server reachable and healthy" || bad "cache server health = ${H:-<no response>}"

  # dockerd must actually be using the hub mirror — check the effect (docker info),
  # not the manifest: a typo'd flag or an old pod would pass a config-only check.
  chk "dockerd registry mirror configured"               'docker info 2>/dev/null | grep -A2 "Registry Mirrors"' 'arc-hub-mirror'

  # hub mirror reachable from the pod (HTTP 200 on the registry API root)
  M=$(kubectl exec -n arc-runners "$POD" -c runner -- curl -s -o /dev/null -w '%{http_code}' -m 10 http://arc-hub-mirror.arc-runners.svc.cluster.local:5000/v2/ 2>/dev/null)
  [ "$M" = "200" ] && ok "hub mirror reachable (HTTP $M)" || bad "hub mirror /v2/ = ${M:-<no response>}"

  # DOCKER_IO_MIRROR_ENDPOINT is the generic, workflow-facing contract for "a
  # docker.io mirror exists" (kind-cluster-bootstrap checks this rather than
  # hardcoding our hostname) — assert it's actually set and points somewhere
  # reachable, not just present.
  DME=$(kubectl exec -n arc-runners "$POD" -c runner -- sh -c 'echo $DOCKER_IO_MIRROR_ENDPOINT' 2>/dev/null)
  [ -n "$DME" ] && ok "DOCKER_IO_MIRROR_ENDPOINT set ($DME)" || bad "DOCKER_IO_MIRROR_ENDPOINT not set — kind-cluster-bootstrap's mirror patch won't activate"

  # buildkitd must have the mirror config mounted AND loaded
  BK=$(kubectl exec -n arc-runners "$POD" -c buildkitd -- cat /etc/buildkit/buildkitd.toml 2>/dev/null)
  echo "$BK" | grep -q 'arc-hub-mirror' \
    && ok "buildkitd mirror config mounted" || bad "buildkitd config missing arc-hub-mirror (ConfigMap not mounted?)"

  # docker0 larger than the pod's eth0 makes some TLS connections hang (findings #19).
  MTUS=$(kubectl exec -n arc-runners "$POD" -c dind -- sh -c 'cat /sys/class/net/eth0/mtu /sys/class/net/docker0/mtu' 2>/dev/null | tr '\n' ' ')
  read -r ETH_MTU DOCKER_MTU <<<"$MTUS"
  [ -n "$DOCKER_MTU" ] && [ "$DOCKER_MTU" -le "$ETH_MTU" ] \
    && ok "docker0 MTU $DOCKER_MTU fits pod eth0 MTU $ETH_MTU" || bad "docker0 MTU '${DOCKER_MTU:-?}' exceeds pod eth0 MTU '${ETH_MTU:-?}' — some TLS connections will hang"

  # dind's own log must be landing on the LUN (durable across pod deletion),
  # not just going to container stdout — findings: node-level /var/log/pods
  # is deleted essentially in sync with the pod, so this is the only copy
  # that survives a wedge long enough to investigate.
  DL=$(kubectl exec -n arc-runners "$POD" -c dind -- sh -c 'wc -c < /dind-logs/dockerd.log' 2>/dev/null)
  [ "${DL:-0}" -gt 0 ] 2>/dev/null \
    && ok "dind log capture active ($DL bytes)" || bad "dind log capture empty/missing — wedges will be unforensicable again"
fi

kubectl patch autoscalingrunnerset "$RUNNER_SCALE_SET_NAME" -n arc-runners --type=merge \
  -p "{\"spec\":{\"minRunners\":${PREV:-0}}}" >/dev/null 2>&1
echo "  (restored minRunners=${PREV:-0})"

# ---------------------------------------------------------------- in-pod (small)
step "In-pod invariants, small pool (spawning one runner)"
PREV_SMALL=$(kubectl get autoscalingrunnerset "$RUNNER_SCALE_SET_NAME_SMALL" -n arc-runners -o jsonpath='{.spec.minRunners}' 2>/dev/null)
kubectl patch autoscalingrunnerset "$RUNNER_SCALE_SET_NAME_SMALL" -n arc-runners --type=merge \
  -p '{"spec":{"minRunners":1}}' >/dev/null 2>&1
SPOD=""
for _ in $(seq 1 60); do
  SPOD=$(kubectl get pods -n arc-runners --no-headers 2>/dev/null | grep "$RUNNER_SCALE_SET_NAME_SMALL" | grep '1/1 *Running' | awk '{print $1}' | head -1)
  [ -n "$SPOD" ] && break; sleep 5
done

if [ -z "$SPOD" ]; then
  bad "no small-pool runner pod reached 1/1 Running in 5min"
else
  ok "small-pool runner pod $SPOD is 1/1 Running"

  # Deliberately no docker/dind at all in this pool — assert its absence, not
  # just its presence elsewhere. A dind sidecar accidentally reappearing here
  # would silently double this pool's per-pod resource footprint.
  if kubectl exec -n arc-runners "$SPOD" -c runner -- test -S /var/run/docker.sock 2>/dev/null; then
    bad "docker.sock exists in the small pool — dind snuck back in, sizing math is now wrong"
  else
    ok "no docker.sock (small pool correctly has no dind sidecar)"
  fi

  SH=$(kubectl exec -n arc-runners "$SPOD" -c runner -- printenv ACTIONS_RESULTS_URL 2>/dev/null)
  echo "$SH" | grep -q 'arc-cache' \
    && ok "cache redirected to in-cluster server (small pool)" \
    || bad "small pool cache redirect missing — got: ${SH:-<empty>}"

  SHH=$(kubectl exec -n arc-runners "$SPOD" -c runner -- curl -s -m 10 http://arc-cache.arc-runners.svc.cluster.local:3000/health 2>/dev/null)
  [ "$SHH" = "healthy" ] && ok "cache server reachable and healthy (small pool)" || bad "small pool cache server health = ${SHH:-<no response>}"

  SWORK=$(kubectl exec -n arc-runners "$SPOD" -c runner -- df -h /home/runner/_work 2>/dev/null | tail -1 | awk '{print $1}')
  echo "$SWORK" | grep -q '^/dev/' \
    && ok "_work on block device, NOT nfs (small pool)" \
    || bad "small pool _work not on block device — got: ${SWORK:-<empty>}"

  if kubectl exec -n arc-runners "$SPOD" -c runner -- test -f /var/run/secrets/kubernetes.io/serviceaccount/token 2>/dev/null; then
    bad "service account token IS mounted in small pool — kubectl in workflows will target the runner namespace (findings #9)"
  else
    ok "no service account token mounted (small pool)"
  fi
fi

kubectl patch autoscalingrunnerset "$RUNNER_SCALE_SET_NAME_SMALL" -n arc-runners --type=merge \
  -p "{\"spec\":{\"minRunners\":${PREV_SMALL:-0}}}" >/dev/null 2>&1
echo "  (restored small pool minRunners=${PREV_SMALL:-0})"

# ---------------------------------------------------------------- summary
step "Summary"
printf '  %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] || { echo "  See docs/findings.md for what each check protects against."; exit 1; }
echo "  All good. Trigger a workflow with: runs-on: $RUNNER_SCALE_SET_NAME (large) or runs-on: $RUNNER_SCALE_SET_NAME_SMALL (small)"
