# Runner image for the ergonlabs-k8s scale set.
#
# WHY THIS EXISTS
#   ghcr.io/actions/actions-runner is deliberately minimal and does NOT ship
#   libatomic1. Node 26 (installed by actions/setup-node) links against it, so
#   every job that touched node died with:
#
#     /home/runner/_work/_tool/node/26.1.0/x64/bin/node: error while loading
#     shared libraries: libatomic.so.1: cannot open shared object file
#
#   That took down ergonlabs/sugarmaple-app PR #126 on 2026-08-13: `pnpm install`
#   exited 127, and in the other job `Get pnpm store directory` returned empty,
#   which made actions/cache fail with "Input required and not supplied: path".
#
#   GitHub's real ubuntu-latest is a ~30 GB VM image from actions/runner-images
#   and is not consumable as a container, so the supported approach is to extend
#   the official ARC runner image with the packages you actually need.
#
# Pinned since 2026-12-24: `latest` made an unrelated rebuild also pull in a new runner,
# Docker CLI and buildx. Bump it on its own, and re-check the Runner.Worker.dll patch below.
# GitHub stops sending jobs to runners that fall too far behind, so don't leave it for months.
FROM ghcr.io/actions/actions-runner:2.337.0

USER root

RUN apt-get update && apt-get install -y --no-install-recommends \
      # the one that broke us — Node 26+ needs it
      libatomic1 \
      # compiling native node modules (node-gyp, better-sqlite3, etc.)
      build-essential \
      python3 \
      # actions/cache uses zstd when available; without it caching is slower
      zstd \
      # routinely assumed present by actions and scripts
      unzip \
      zip \
      jq \
      git-lfs \
      curl \
      wget \
      ca-certificates \
      gnupg \
      openssh-client \
    && git lfs install --system \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# GitHub CLI. Hosted ubuntu-latest ships it by default; this image didn't, so
# sugarmaple-app's "cancel the run on gate failure" fail-fast step (`gh run
# cancel ...`, used across ci.yml to stop e2e-tests early when any gate job
# fails) silently no-op'd with "gh: command not found" instead of failing
# fast — found 2026-08-21 via apps/admin gate job 96835226815.
# The apt source is removed again after install (not just the cache) — leaving
# it in /etc/apt/sources.list.d meant every LATER apt-get update in any CI job
# (e.g. Playwright's `--with-deps` step below) stayed exposed to cli.github.com
# for no benefit, since gh itself doesn't need the repo once installed. That bit
# us 2026-09-15: a cli.github.com mirror hiccup ("Mirror sync in progress?")
# failed an unrelated E2E job's `playwright install --with-deps chromium` step.
RUN set -eux; \
    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | gpg --dearmor -o /usr/share/keyrings/githubcli-archive-keyring.gpg; \
    chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends gh; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/* /etc/apt/sources.list.d/github-cli.list /usr/share/keyrings/githubcli-archive-keyring.gpg; \
    gh --version

# ---------------------------------------------------------------------------
# Kubernetes toolchain.
#
# Versions deliberately MATCH GitHub's hosted ubuntu-24.04 image
# (actions/runner-images images/ubuntu/Ubuntu2404-Readme.md) so a workflow behaves
# the same here as on ubuntu-latest. In particular helm is pinned to 3.x, NOT the
# current 4.x — Helm 4 has breaking changes and a workflow written against
# ubuntu-latest today expects Helm 3.
#
# The base image already provides docker + buildx v0.35.0, which also matches.
# Deliberately NOT installed: minikube, podman, buildah, skopeo — large, and
# redundant here since every runner pod already has dind and buildkitd sidecars.
ARG HELM_VERSION=3.21.3
ARG KUBECTL_VERSION=1.36.2
ARG KUSTOMIZE_VERSION=5.8.1
ARG KIND_VERSION=0.32.0
ARG YQ_VERSION=4.53.3
ARG GO_VERSION=1.26.5
# Keep equal to the TILT_VERSION fallback pin in sugarmaple-app's
# kind-cluster-bootstrap action, which skips its download when tilt is on PATH.
ARG TILT_VERSION=0.37.7

RUN set -eux; \
    cd /tmp; \
    # helm — checksum published by the vendor, so verify it
    curl -fsSL -o helm.tgz "https://get.helm.sh/helm-v${HELM_VERSION}-linux-amd64.tar.gz"; \
    echo "15e041a93a590dce8100f39385cd98c84a765c9e36aeeb9e2dc6ff9e4769e2e0  helm.tgz" | sha256sum -c -; \
    tar xzf helm.tgz linux-amd64/helm --strip-components=1; \
    install -m 0755 helm /usr/local/bin/helm; \
    \
    # kubectl — checksum published by the vendor, so verify it
    curl -fsSL -o kubectl "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/amd64/kubectl"; \
    echo "1e9045ec32bea85da43de85f0065358529ea7c7a152eca78154fba5b58c27d82  kubectl" | sha256sum -c -; \
    install -m 0755 kubectl /usr/local/bin/kubectl; \
    \
    curl -fsSL -o kustomize.tgz "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv${KUSTOMIZE_VERSION}/kustomize_v${KUSTOMIZE_VERSION}_linux_amd64.tar.gz"; \
    tar xzf kustomize.tgz kustomize; \
    install -m 0755 kustomize /usr/local/bin/kustomize; \
    \
    # kind can create throwaway clusters in CI using the dind sidecar
    curl -fsSL -o kind "https://github.com/kubernetes-sigs/kind/releases/download/v${KIND_VERSION}/kind-linux-amd64"; \
    install -m 0755 kind /usr/local/bin/kind; \
    \
    curl -fsSL -o yq "https://github.com/mikefarah/yq/releases/download/v${YQ_VERSION}/yq_linux_amd64"; \
    install -m 0755 yq /usr/local/bin/yq; \
    \
    # tilt — e2e-cluster-bootstrap's `tilt ci` step needs it; baking it in skips
    # kind-cluster-bootstrap's curl-install download every E2E job. checksum from
    # the release's own checksums.txt.
    curl -fsSL -o tilt.tar.gz "https://github.com/tilt-dev/tilt/releases/download/v${TILT_VERSION}/tilt.${TILT_VERSION}.linux.x86_64.tar.gz"; \
    echo "b695193fab68def8310cb971fa60bbe47ba0a782e24f54ebad287c13316a61b0  tilt.tar.gz" | sha256sum -c -; \
    tar xzf tilt.tar.gz tilt; \
    install -m 0755 tilt /usr/local/bin/tilt; \
    \
    rm -rf /tmp/helm.tgz /tmp/helm /tmp/kubectl /tmp/kustomize.tgz /tmp/kustomize /tmp/kind /tmp/yq /tmp/tilt.tar.gz /tmp/tilt; \
    helm version --short; kubectl version --client=true 2>/dev/null | head -1; \
    kustomize version; kind version; yq --version; tilt version

# ---------------------------------------------------------------------------
# Go.
#
# GitHub's hosted ubuntu-24.04 image has Go on PATH by default, and workflows
# rely on that even when they don't run actions/setup-go. sugarmaple-app's
# packages/eslint-plugin test (acc_ts_strict_mode.spec.ts) runs `pnpm -r typecheck`
# across all 32 workspaces; apps/git-service's typecheck is `go vet ./...`, so
# without Go on PATH that job failed on 2026-08-13 with:
#
#     > go vet ./...
#     sh: 1: go: not found
#
# 350/351 tests passed — the only failure was the missing toolchain. Note the
# dedicated "git-service Go quality gates" job passed, because it *does* use
# actions/setup-go; only the cross-workspace typecheck depended on the default Go.
#
# 1.26.5 is the newest of the three Go versions the hosted image caches
# (1.24.13 / 1.25.12 / 1.26.5), i.e. what `go` resolves to on ubuntu-latest.
RUN set -eux; \
    cd /tmp; \
    curl -fsSL -o go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz"; \
    echo "5c2c3b16caefa1d968a94c1daca04a7ca301a496d9b086e17ad77bb81393f053  go.tgz" | sha256sum -c -; \
    tar -C /usr/local -xzf go.tgz; \
    rm -f go.tgz; \
    ln -s /usr/local/go/bin/go /usr/local/bin/go; \
    ln -s /usr/local/go/bin/gofmt /usr/local/bin/gofmt; \
    go version
#
# DO NOT set ENV GOROOT here.
#
# Go infers GOROOT from the location of its own binary (it resolves the symlink),
# so it is unnecessary. Worse, a global GOROOT is INHERITED by actions/setup-go,
# which installs a different Go onto PATH but cannot override an explicitly-set
# GOROOT. The new toolchain then reads this image's standard library and every
# build dies with:
#
#   compile: version "go1.26.5" does not match go tool version "go1.26.3"
#
# That broke apps/git-service's golangci-lint on 2026-08-13 — introduced by an
# earlier version of this very file. GitHub's hosted images do not set GOROOT
# globally either; setup-go manages it per job.

# ---------------------------------------------------------------------------
# Node (for actions/setup-node) and pnpm, preloaded (2026-12-24).
#
# Node is laid out as a runner tool cache (<root>/node/<version>/x64 + x64.complete)
# so setup-node finds it instead of downloading. It can NOT live in the runner's real
# tool cache: that is _work/_tool, and _work is a per-pod hostPath mount that hides
# anything baked there. start-runner.sh (below) symlinks it in at pod start instead.
# Pointing RUNNER_TOOL_CACHE at the image was rejected: tools NOT baked in (setup-go,
# ...) would then land in the writable layer on the host ROOT FS, which is what caused
# the 2026-09-30 DiskPressure outage.
#
# NODE_VERSION must match sugarmaple-app's .nvmrc and PNPM_VERSION its packageManager;
# on a mismatch jobs just fall back to downloading. Node is deliberately not on PATH.
# pnpm is the standalone build (bundles its own runtime), so it works before setup-node.
ARG NODE_VERSION=26.12.1
ARG PNPM_VERSION=10.34.9
RUN set -eux; \
    cd /tmp; \
    d="/opt/baked-tools/node/${NODE_VERSION}"; \
    curl -fsSL -o node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz"; \
    echo "6170b2d474e1c626f43cff3adc118df9fe3b573258a4fc3d850c8dbc6b079bbd  node.tar.xz" | sha256sum -c -; \
    mkdir -p "$d/x64"; \
    tar xJf node.tar.xz -C "$d/x64" --strip-components=1; \
    touch "$d/x64.complete"; \
    rm node.tar.xz; \
    chown -R runner:runner /opt/baked-tools; \
    "$d/x64/bin/node" --version; \
    curl -fsSL -o /usr/local/bin/pnpm "https://github.com/pnpm/pnpm/releases/download/v${PNPM_VERSION}/pnpm-linux-x64"; \
    echo "3ec79240658f0ee4e8977f21ee2c598c7a8b8d06b86dc564f2ec6cb099fd8ac2  /usr/local/bin/pnpm" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/pnpm; \
    test "$(cd / && pnpm --version)" = "${PNPM_VERSION}"

# ---------------------------------------------------------------------------
# Playwright Chromium + OS deps, preloaded.
#
# e2e-cluster-bootstrap runs `playwright install --with-deps chromium` on
# every E2E job — that downloads the Chromium build AND apt-get installs its
# OS-level deps from scratch every time. The install command checks
# $PLAYWRIGHT_BROWSERS_PATH (default $HOME/.cache/ms-playwright) for the exact
# browser revision tied to the installed npm package version and skips the
# DOWNLOAD when it matches. `--with-deps` is separate and runs apt every time
# regardless (~57 s of a 76 s step in run 51597917960, 2026-12-24), so a
# workflow only gets the full saving by dropping that flag.
#
# Version MUST match test/e2e/package.json in ergonlabs/sugarmaple-app
# (pinned via pnpm-lock.yaml to playwright@1.65.2 as of 2026-12-24, bumped
# from 1.62.1) — browser revisions are tied to the exact playwright version,
# not just its major. If sugarmaple-app bumps this dependency, this cache
# silently misses and the runtime step falls back to downloading fresh —
# not just slower: that fallback does a real `apt-get update`, so it's also
# exposed to whatever's flaky in the OS package mirrors that day (see the
# github-cli.list note above — that's exactly how the 2026-09-15 drift
# surfaced, as an E2E job failure that looked infra-unrelated at first).
#
# The CLI is run once with the Node baked above and installed to a throwaway
# prefix, so only the browsers and their OS libraries stay behind.
#
# The final chown MUST cover /home/runner/.cache itself, not just the
# ms-playwright subdir under it. An earlier version only chowned
# ms-playwright, leaving .cache root:root 0755 — the runner user could list
# it but not create new entries, so actions/cache restoring ANY other cache
# under .cache/ (e.g. Go's build cache) failed with
# `mkdir /home/runner/.cache/go-build: permission denied`. Broke the
# git-service Go quality gates job in production on 2026-08-14.
ARG PLAYWRIGHT_VERSION=1.65.2
ENV PLAYWRIGHT_BROWSERS_PATH=/home/runner/.cache/ms-playwright
RUN set -eux; \
    cd /tmp; \
    export PATH="/tmp/pw/bin:/opt/baked-tools/node/${NODE_VERSION}/x64/bin:$PATH"; \
    npm install -g --prefix /tmp/pw --cache /tmp/npm-cache playwright@${PLAYWRIGHT_VERSION}; \
    playwright install --with-deps chromium; \
    rm -rf /tmp/pw /tmp/npm-cache; \
    apt-get clean && rm -rf /var/lib/apt/lists/*; \
    chown -R runner:runner /home/runner/.cache

# ---------------------------------------------------------------------------
# Redirect actions/cache to the in-cluster cache server.
#
# Setting ACTIONS_RESULTS_URL as a container env var is NOT enough: the runner
# overwrites it from the job message it receives from GitHub, so actions/cache
# keeps talking to GitHub's hosted cache. Verified 2026-08-13 — env var was set
# correctly on the pod and a job still restored a 207 MB cache from GitHub while
# our server logged zero requests.
#
# Upstream's fix is to rename the string inside Runner.Worker.dll so the runner
# writes a variable nobody reads, leaving our ACTIONS_RESULTS_URL intact.
# "ACTIONS_RESULTS_URL" -> "ACTIONS_RESULTS_ORL" is the same byte length, so the
# assembly stays valid.
#
# NOTE: upstream documents this as a `sed` on the DLL. That does NOT work here —
# on runner 2.336.0 the literal is stored as UTF-16LE, so an ASCII sed matches
# nothing and silently produces an unpatched image. Hence the explicit UTF-16LE
# byte replacement below, with a hard assert on the occurrence count so a future
# runner version fails the BUILD instead of shipping broken caching.
#
# ARC already sets DisableUpdate=True in its JIT config, so the runner will not
# self-update and undo this at job start.
RUN python3 - <<'PY'
p = "/home/runner/bin/Runner.Worker.dll"
old = "ACTIONS_RESULTS_URL".encode("utf-16-le")
new = "ACTIONS_RESULTS_ORL".encode("utf-16-le")
assert len(old) == len(new), "patch must preserve length"
d = open(p, "rb").read()
n = d.count(old)
assert n == 1, f"expected exactly 1 UTF-16LE occurrence in {p}, found {n} — runner internals changed, re-check the patch"
open(p, "wb").write(d.replace(old, new))
print(f"patched {p}: {n} occurrence")
PY

# ---------------------------------------------------------------------------
# Per-job resource report (added 2026-09-29).
#
# job-completed.sh runs as the runner's ACTIONS_RUNNER_HOOK_JOB_COMPLETED hook (env set in
# the scale-set manifests, not here, so a pod spec without the metrics mount doesn't run it).
# It renders the per-second cgroup samples that manifests/47-resource-sampler.yaml collects
# for this pod — mounted read-only at /resource-metrics — into the job summary. stdlib-only
# Python, using the python3 installed above. The resource-report composite action at the repo
# root runs its own copy of render.py to upload the HTML as an artifact.
COPY resource-report/ /opt/resource-report/
RUN chmod 0755 /opt/resource-report/*.sh /opt/resource-report/*.py \
    && python3 -m py_compile /opt/resource-report/render.py

# Pod entrypoint (`command:` in both scale sets): links the baked tools into the
# mounted _work/_tool, then execs the stock run.sh.
COPY start-runner.sh /opt/arc/start-runner.sh
RUN chmod 0755 /opt/arc /opt/arc/start-runner.sh

USER runner
