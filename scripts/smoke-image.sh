#!/usr/bin/env bash
# Smoke-test a runner image before rollout: scripts/smoke-image.sh <image>
# Starts it the way the pods do (start-runner.sh, empty _work), then runs the real CI
# actions with networking off, so anything not found in the image fails instead of
# being downloaded.
set -uo pipefail
IMG=${1:?usage: smoke-image.sh <image>}
export PATH=$PATH:/snap/bin
# The commits sugarmaple-app pins (v7.1.0, v7.1.0, v1.15.2)
SETUP_GO=${SETUP_GO_REF:-d8cbb8045d7f43706b9177cceb36c1f91a6644d5}
SETUP_NODE=${SETUP_NODE_REF:-949feb2413d6458794dcd2491c4babbbce0c15c1}
KIND_ACTION=${KIND_ACTION_REF:-ea822c7bf1874f08e5a491df991c228edffc3376}
C=smoke-image-$$
trap 'docker rm -f "$C" >/dev/null 2>&1' EXIT
# Fetch the actions with networking on, in the container's own filesystem
docker run -d --name "$C" --tmpfs /home/runner/_work:uid=1001,gid=1001,exec --shm-size 1g \
  --entrypoint sleep "$IMG" 900 >/dev/null || exit 1
docker exec "$C" bash -c "set -e; mkdir -p /tmp/a/go /tmp/a/node /tmp/a/kind; cd /tmp/a
  curl -fsSL https://codeload.github.com/actions/setup-go/tar.gz/$SETUP_GO | tar xz -C go --strip-components=1
  curl -fsSL https://codeload.github.com/actions/setup-node/tar.gz/$SETUP_NODE | tar xz -C node --strip-components=1
  curl -fsSL https://codeload.github.com/helm/kind-action/tar.gz/$KIND_ACTION | tar xz -C kind --strip-components=1" \
  || { echo "FAIL could not fetch the actions to test with"; exit 1; }
for n in $(docker inspect "$C" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'); do
  docker network disconnect "$n" "$C"
done
docker exec -i "$C" bash -s <<'IN'
fail=0
t() { local d=$1; shift; local o; if o=$("$@" 2>&1); then echo "ok   $d"; else echo "FAIL $d"; echo "$o" | tail -5; fail=1; fi; }
V=$(cat /opt/arc/tools.json); v() { echo "$V" | jq -r ".tools[\"$1\"][0]"; }
export RUNNER_TOOL_CACHE=/home/runner/_work/_tool RUNNER_TEMP=/home/runner/_work/_temp GITHUB_WORKSPACE=/home/runner/_work/w
export XDG_CACHE_HOME=/home/runner/_work/_home/cache GOMODCACHE=/home/runner/_work/_home/go-mod
mkdir -p "$RUNNER_TEMP" "$GITHUB_WORKSPACE" "$XDG_CACHE_HOME"; cd "$GITHUB_WORKSPACE"
export GITHUB_PATH=$RUNNER_TEMP/path GITHUB_ENV=$RUNNER_TEMP/env GITHUB_OUTPUT=$RUNNER_TEMP/out GITHUB_STATE=$RUNNER_TEMP/state
touch "$GITHUB_PATH" "$GITHUB_ENV" "$GITHUB_OUTPUT" "$GITHUB_STATE"
if curl -s -m 3 https://github.com >/dev/null; then echo "FAIL networking is still on"; fail=1; else echo "ok   networking is off"; fi
# run.sh exits at once because this runner is not registered; only the linking matters here
timeout 20 /opt/arc/start-runner.sh >/dev/null 2>&1
N=$RUNNER_TOOL_CACHE/node/$(v node)/x64/bin/node
t "node $(v node) in the tool cache" "$N" --version
t "actions/setup-node reuses it" env "INPUT_NODE-VERSION=$(v node)" INPUT_ARCHITECTURE= "INPUT_CHECK-LATEST=false" "INPUT_PACKAGE-MANAGER-CACHE=false" "$N" /tmp/a/node/dist/setup/index.js
t "actions/setup-go reuses go $(v go)" env "INPUT_GO-VERSION=$(v go)" INPUT_ARCHITECTURE= "INPUT_CHECK-LATEST=false" INPUT_CACHE=false "PATH=${N%/node}:$PATH" "$N" /tmp/a/go/dist/setup/index.js
t "both actions added their tool to PATH" bash -c "grep -q /node/ $GITHUB_PATH && grep -q /go/ $GITHUB_PATH"
t "kind-action reuses kind $(v kind) and its kubectl" bash /tmp/a/kind/kind.sh --install-only
printf 'module x\ngo %s\n' "$(v go)" > go.mod; printf 'package main\nimport "fmt"\nfunc main(){fmt.Println("hi")}\n' > main.go
t "go vet, build and run" bash -c 'go vet ./... && go build -o x . && ./x'
t "golangci-lint runs" golangci-lint run ./...
t "doppler $(v doppler) runs" doppler --version
t "pnpm $(v pnpm) runs" pnpm --version
t "helm renders a chart" bash -c 'helm create c >/dev/null && helm template c >/dev/null'
t "kubectl, kustomize, yq, tilt, gh, jq run" bash -c 'kubectl version --client=true && kustomize version && yq --version && tilt version && gh --version && jq --version'
S=$(find "$PLAYWRIGHT_BROWSERS_PATH" -type f -perm -u+x \( -name chrome-headless-shell -o -name headless_shell \) | head -1)
t "Chromium renders a page" bash -c "'$S' --no-sandbox --dump-dom 'data:text/html,<p>smoke</p>' | grep -q smoke"
t "cache redirect patch present" python3 -c 'import sys;d=open("/home/runner/bin/Runner.Worker.dll","rb").read();sys.exit(d.count("ACTIONS_RESULTS_ORL".encode("utf-16-le"))!=1)'
t "actions-runner $(/home/runner/bin/Runner.Listener --version 2>&1 | tail -1) starts" bash -c '/home/runner/bin/Runner.Listener --version | grep -qxE "[0-9]+\.[0-9]+\.[0-9]+"'
t "GOROOT is not set" bash -c '[ -z "${GOROOT+x}" ]'
exit $fail
IN
