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
# GitHub stops sending jobs to runners that fall too far behind (2.337.0 lasted 4 months; the
# large pool went down on 2026-12-25). scripts/image-autobuild.py proposes each new release.
FROM ghcr.io/actions/actions-runner:2.339.1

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
#
# Every *_SHA256 is the vendor's published checksum for the version above it; keep each
# pair together, because the automatic image build rewrites both.
ARG HELM_VERSION=3.22.2
ARG HELM_SHA256=ceb5ab7ba9f8e973a79c23fe68b5932dbf4f943cb2de0679aaf54e68794a9ffd
ARG KUBECTL_VERSION=1.36.2
ARG KUBECTL_SHA256=1e9045ec32bea85da43de85f0065358529ea7c7a152eca78154fba5b58c27d82
ARG KUSTOMIZE_VERSION=5.8.1
ARG YQ_VERSION=4.53.3
# Keep equal to the TILT_VERSION fallback pin in sugarmaple-app's
# kind-cluster-bootstrap action, which skips its download when tilt is on PATH.
ARG TILT_VERSION=0.38.0
ARG TILT_SHA256=678bb3fbe9fe4ce6a62f67fd7c560cdc661b324a72e82cfd57e2e9b20ff03261

RUN set -eux; \
    cd /tmp; \
    # helm — checksum published by the vendor, so verify it
    curl -fsSL -o helm.tgz "https://get.helm.sh/helm-v${HELM_VERSION}-linux-amd64.tar.gz"; \
    echo "${HELM_SHA256}  helm.tgz" | sha256sum -c -; \
    tar xzf helm.tgz linux-amd64/helm --strip-components=1; \
    install -m 0755 helm /usr/local/bin/helm; \
    \
    # kubectl — checksum published by the vendor, so verify it
    curl -fsSL -o kubectl "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/amd64/kubectl"; \
    echo "${KUBECTL_SHA256}  kubectl" | sha256sum -c -; \
    install -m 0755 kubectl /usr/local/bin/kubectl; \
    \
    curl -fsSL -o kustomize.tgz "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv${KUSTOMIZE_VERSION}/kustomize_v${KUSTOMIZE_VERSION}_linux_amd64.tar.gz"; \
    tar xzf kustomize.tgz kustomize; \
    install -m 0755 kustomize /usr/local/bin/kustomize; \
    \
    curl -fsSL -o yq "https://github.com/mikefarah/yq/releases/download/v${YQ_VERSION}/yq_linux_amd64"; \
    install -m 0755 yq /usr/local/bin/yq; \
    \
    # tilt — e2e-cluster-bootstrap's `tilt ci` step needs it; baking it in skips
    # kind-cluster-bootstrap's curl-install download every E2E job. checksum from
    # the release's own checksums.txt.
    curl -fsSL -o tilt.tar.gz "https://github.com/tilt-dev/tilt/releases/download/v${TILT_VERSION}/tilt.${TILT_VERSION}.linux.x86_64.tar.gz"; \
    echo "${TILT_SHA256}  tilt.tar.gz" | sha256sum -c -; \
    tar xzf tilt.tar.gz tilt; \
    install -m 0755 tilt /usr/local/bin/tilt; \
    \
    rm -rf /tmp/helm.tgz /tmp/helm /tmp/kubectl /tmp/kustomize.tgz /tmp/kustomize /tmp/yq /tmp/tilt.tar.gz /tmp/tilt; \
    helm version --short; kubectl version --client=true 2>/dev/null | head -1; \
    kustomize version; yq --version; tilt version

# ---------------------------------------------------------------------------
# Node (for actions/setup-node) and pnpm, preloaded (2026-12-24).
#
# Keep this block BEFORE Go and kind: its ownership step covers all of /opt/baked-tools
# and would copy their files into a second layer.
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
ARG NODE_SHA256=6170b2d474e1c626f43cff3adc118df9fe3b573258a4fc3d850c8dbc6b079bbd
ARG PNPM_VERSION=10.34.10
ARG PNPM_SHA256=fceb713618a4251feabbdf397d0ff941a098096f04e4f83df244d8745d74b62c
RUN set -eux; \
    cd /tmp; \
    d="/opt/baked-tools/node/${NODE_VERSION}"; \
    curl -fsSL -o node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz"; \
    echo "${NODE_SHA256}  node.tar.xz" | sha256sum -c -; \
    mkdir -p "$d/x64"; \
    tar xJf node.tar.xz -C "$d/x64" --strip-components=1; \
    touch "$d/x64.complete"; \
    rm node.tar.xz; \
    chown -R runner:runner /opt/baked-tools; \
    "$d/x64/bin/node" --version; \
    curl -fsSL -o /usr/local/bin/pnpm "https://github.com/pnpm/pnpm/releases/download/v${PNPM_VERSION}/pnpm-linux-x64"; \
    echo "${PNPM_SHA256}  /usr/local/bin/pnpm" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/pnpm; \
    test "$(cd / && pnpm --version)" = "${PNPM_VERSION}"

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
# GO_VERSION tracks apps/git-service/go.mod. Laid out as a runner tool cache, like Node
# above, because setup-go only looks there: a Go in /usr/local was never reused, and the
# git-service job spent 46 s downloading one (run 51660706786, 2026-12-24).
ARG GO_VERSION=1.27.5
ARG GO_SHA256=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
RUN set -eux; \
    cd /tmp; \
    d="/opt/baked-tools/go/${GO_VERSION}"; \
    curl -fsSL -o go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz"; \
    echo "${GO_SHA256}  go.tgz" | sha256sum -c -; \
    mkdir -p "$d/x64"; \
    tar -C "$d/x64" --strip-components=1 --no-same-owner -xzf go.tgz; \
    touch "$d/x64.complete"; \
    rm -f go.tgz; \
    ln -s "$d/x64/bin/go" /usr/local/bin/go; \
    ln -s "$d/x64/bin/gofmt" /usr/local/bin/gofmt; \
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
# kind (with the kubectl that helm/kind-action pairs with it), Doppler CLI, golangci-lint.
#
# kind-action looks for exactly <tool cache>/kind/v<version>/amd64/{kind,kubectl}/bin and
# skips both downloads when they exist. KIND_VERSION and KIND_KUBECTL_VERSION must equal the
# defaults in kind.sh at the kind-action commit sugarmaple-app pins. KIND_KUBECTL is
# separate from KUBECTL_VERSION, which is what plain `kubectl` resolves to.
#
# The Doppler and golangci-lint actions always download, so those two are only reused by
# steps that call the binary on PATH (for golangci-lint-action: install-mode: none).
ARG KIND_VERSION=0.33.0
ARG KIND_SHA256=aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
ARG KIND_KUBECTL_VERSION=1.38.0
ARG KIND_KUBECTL_SHA256=1926169e7cc6b4db41157ea544fb523ef2bf610602d2685839e5628fea9c6cdd
ARG DOPPLER_VERSION=3.77.1
ARG DOPPLER_SHA256=001f89a42629f9cb827cd86683c4c2dbf87c6299a8d6130643b98044bf5ed80a
ARG GOLANGCI_LINT_VERSION=2.16.0
ARG GOLANGCI_LINT_SHA256=9bb2f6f4a1d527a30f4dbf185efcb6435e86578f3bef62eb0a476467ca15e758
RUN set -eux; \
    cd /tmp; \
    d="/opt/baked-tools/kind/v${KIND_VERSION}/amd64"; \
    mkdir -p "$d/kind/bin" "$d/kubectl/bin"; \
    curl -fsSL -o kind "https://github.com/kubernetes-sigs/kind/releases/download/v${KIND_VERSION}/kind-linux-amd64"; \
    echo "${KIND_SHA256}  kind" | sha256sum -c -; \
    install -m 0755 kind "$d/kind/bin/kind"; \
    curl -fsSL -o kubectl "https://dl.k8s.io/release/v${KIND_KUBECTL_VERSION}/bin/linux/amd64/kubectl"; \
    echo "${KIND_KUBECTL_SHA256}  kubectl" | sha256sum -c -; \
    install -m 0755 kubectl "$d/kubectl/bin/kubectl"; \
    ln -s "$d/kind/bin/kind" /usr/local/bin/kind; \
    curl -fsSL -o doppler.tgz "https://github.com/DopplerHQ/cli/releases/download/${DOPPLER_VERSION}/doppler_${DOPPLER_VERSION}_linux_amd64.tar.gz"; \
    echo "${DOPPLER_SHA256}  doppler.tgz" | sha256sum -c -; \
    tar xzf doppler.tgz doppler; \
    install -m 0755 doppler /usr/local/bin/doppler; \
    g="golangci-lint-${GOLANGCI_LINT_VERSION}-linux-amd64"; \
    curl -fsSL -o gcl.tgz "https://github.com/golangci/golangci-lint/releases/download/v${GOLANGCI_LINT_VERSION}/$g.tar.gz"; \
    echo "${GOLANGCI_LINT_SHA256}  gcl.tgz" | sha256sum -c -; \
    tar xzf gcl.tgz "$g/golangci-lint" --strip-components=1; \
    install -m 0755 golangci-lint /usr/local/bin/golangci-lint; \
    rm -f kind kubectl doppler.tgz doppler gcl.tgz golangci-lint; \
    kind version; "$d/kubectl/bin/kubectl" version --client=true; doppler --version; golangci-lint version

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

# /opt/arc/tools.json: what this image really holds, read back from the tools themselves.
# sugarmaple-app's CI compares it with the versions it needs. `tools` lists what is present,
# `default` what runs from PATH. Readers must ignore unknown keys.
COPY write-tools-json.py /opt/arc/write-tools-json.py
RUN PLAYWRIGHT_VERSION=${PLAYWRIGHT_VERSION} python3 /opt/arc/write-tools-json.py

USER runner
