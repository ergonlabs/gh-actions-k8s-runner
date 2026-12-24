# Findings

Every non-obvious thing that broke while building this, with the evidence. Each one cost
real debugging time. **If you are tempted to "simplify" something in the manifests, look for
it here first** — most of the odd-looking choices are load-bearing.

All measurements were taken on the host described in `prerequisites.md` (Ubuntu 22.04,
kernel 5.15.0-186, k3s v1.35.5+k3s1, runner 2.336.0) on 2026-08-13.

---

## 1. overlayfs cannot use an NFS upperdir — engine stores need a block device

**Symptom.** `dockerd` starts happily with `--data-root` on NFS, then every build fails:

```
ERROR: failed to solve: process "/bin/sh -c echo hello > /x" did not complete successfully:
mount source: "overlay", target: ".../cachemounts/buildkit1051850749", fstype: overlay,
data: "workdir=/var/lib/docker/.../snapshots/4/work,upperdir=.../snapshots/4/fs,...",
err: invalid argument
```

**Cause.** The kernel refuses an NFS directory as an overlayfs `upperdir`. This is not a
speed problem and no amount of NFS tuning fixes it. BuildKit has the identical constraint —
its default snapshotter is also overlayfs — so "just use BuildKit" does not dodge it.

**Fix.** Engine stores (`/var/lib/docker`, `/var/lib/buildkit`) live on a real block device.
Here that's an iSCSI LUN from the NAS, ext4, mounted at `/mnt/arc-block` (`host/setup-iscsi.sh`).

**Do not** point any engine store at NFS. If you have no block device available, this whole
design does not work; get one first.

---

## 2. The chart's `containerMode: dind` hardcodes its sidecar

**Symptom.** You cannot relocate `/var/lib/docker` through Helm values, no matter what you put
in `template.spec.containers`.

**Cause.** `gha-runner-scale-set/templates/_helpers.tpl` defines the dind container inline —
image, args and `volumeMounts` are fixed — and `non-runner-non-dind-containers` explicitly
*filters out* any user-supplied container named `dind`. Your override is silently discarded.

**Fix.** Leave `containerMode` **unset**. In default mode the chart passes `initContainers`,
`containers` and `volumes` through verbatim, so `manifests/20-scale-set.yaml` hand-rolls the
dind sidecar — a faithful copy of the chart's, plus the storage overrides.

Consequences of hand-rolling, all handled in the manifest:
- `dind` and `buildkitd` are `initContainers` with `restartPolicy: Always` (native sidecars,
  needs k8s ≥ 1.29).
- Per-pod isolation comes from `subPathExpr: $(POD_NAME)` on every shared hostPath, which
  needs `POD_NAME` from a `fieldRef` in **every** container that mounts one.
- The runner container and `init-dind-externals` **must use the same image** — the init
  container copies `/home/runner/externals` out of it.

---

## 3. The stock runner image lacks `libatomic1` — all Node jobs die

**Symptom.**

```
/home/runner/_work/_tool/node/26.1.0/x64/bin/node: error while loading shared libraries:
libatomic.so.1: cannot open shared object file: No such file or directory
```

Two *different-looking* failures from this one cause: `pnpm install` exits 127, and elsewhere
`Get pnpm store directory` returns empty output so `actions/cache` fails with
`Input required and not supplied: path`.

**Cause.** `ghcr.io/actions/actions-runner` is deliberately minimal. Node 26 (what
`actions/setup-node` installs) links against `libatomic.so.1`.

**Fix.** `runner-image/Dockerfile` installs it. Note there is **no drop-in alternative**:
GitHub's real `ubuntu-latest` comes from `actions/runner-images` and is a ~30 GB *VM* image,
not a container. Extending the official ARC runner image is the supported path.

---

## 4. Go must be in the image, even though a `setup-go` job exists

**Symptom.** One test fails out of 351: `go vet ./...` → `sh: 1: go: not found`.

**Cause.** `ubuntu-latest` has `go` on `PATH` by default, and workflows rely on that even
when they do not run `actions/setup-go`. A cross-workspace `pnpm -r typecheck` shelled into a
Go package's typecheck script. The *dedicated* Go job passed, because it does use
`actions/setup-go` — only the cross-workspace path depended on the default toolchain.

**Fix.** Install Go in the image, pinned to the newest version the hosted image caches.

**General principle:** anything `ubuntu-latest` has preinstalled is something a workflow may
assume. Check `actions/runner-images/images/ubuntu/Ubuntu2404-Readme.md` and match versions.
That's why helm/kubectl/kustomize/kind/yq are pinned to the hosted image's versions rather
than "latest" — notably **helm 3.x, not 4.x**.

> ⚠️ Installing a tool in the image can *break* the corresponding `setup-*` action. See
> **finding #14** — the first attempt at this shipped `ENV GOROOT` and broke every job that
> used `actions/setup-go`.

---

## 5. buildkitd's socket is root-only; the runner is uid 1001

**Symptom.** `docker buildx build --builder remote` hangs then fails with
`context deadline exceeded`; `docker buildx inspect` shows the builder as `inactive`.

**Cause.** buildkitd creates `srw-rw---- root root /run/buildkit/buildkitd.sock`. The runner
process is uid 1001 and cannot open it. buildkitd itself is perfectly healthy — its log shows
a registered worker — so nothing looks wrong on the daemon side.

**Fix.** `--group=123` on buildkitd. 123 is the `docker` group the runner image already puts
uid 1001 into, matching `DOCKER_GROUP_GID` on the dind sidecar. Socket becomes
`srw-rw---- root docker`.

Also note **`buildctl` is not in the runner image** — it lives in the buildkit sidecar. From
the runner you reach BuildKit via buildx's remote driver:

```yaml
- run: docker buildx create --name arc --driver remote unix:///run/buildkit/buildkitd.sock --use
- run: docker buildx build --push -t <registry>/img:tag .
```

The remote driver keeps results in cache only — pass `--push` or `--load` or the image goes
nowhere (buildx warns but still exits 0).

---

## 6. The runner overwrites `ACTIONS_RESULTS_URL` — the cache server needs a binary patch

**Symptom.** You set `ACTIONS_RESULTS_URL` on the pod, confirm it with `printenv`, and
`actions/cache` still uses GitHub's hosted cache. The self-hosted cache server logs **zero**
requests while a job cheerfully restores a 207 MB cache from GitHub.

**Cause.** The runner injects the cache URLs from the job message it receives from GitHub,
overriding the container environment.

**Fix.** Rename the string inside `Runner.Worker.dll` so the runner writes a variable nobody
reads: `ACTIONS_RESULTS_URL` → `ACTIONS_RESULTS_ORL` (same byte length, assembly stays valid).
Our value then survives.

**The trap within the trap.** Upstream documents this as a `sed` on the DLL. **That silently
does nothing here** — on runner 2.336.0 the literal is stored as **UTF-16LE**, so an ASCII
`sed` matches zero bytes and produces a normal-looking, unpatched image. The Dockerfile does
an explicit UTF-16LE byte replacement and **asserts exactly one occurrence**, so a future
runner version fails the *build* rather than shipping broken caching.

Check the encoding yourself before trusting any patch recipe:

```sh
python3 -c 'd=open("/home/runner/bin/Runner.Worker.dll","rb").read()
print("utf16:", d.count("ACTIONS_RESULTS_URL".encode("utf-16-le")),
      "ascii:", d.count(b"ACTIONS_RESULTS_URL"))'
```

Related:
- ARC already sets `DisableUpdate=True` in its JIT config, so the runner won't self-update and
  undo the patch. Verify with `printenv ACTIONS_RUNNER_INPUT_JITCONFIG | base64 -d`.
- **`ACTIONS_CACHE_URL` is the legacy v1 endpoint and does nothing** with this cache server.
  Setting it is a no-op; only `ACTIONS_RESULTS_URL` matters, and it needs a trailing slash.
- The cache server implements the twirp `github.actions.results.api.v1.CacheService` routes,
  i.e. cache API **v2**, which needs **`actions/cache@v4.2+`**. Older action versions speak v1
  and will keep talking to GitHub no matter what you configure.

---

## 7. `subPathExpr` directories are never reclaimed — ~1 GB leaked per job

**Symptom.** The block device fills steadily. Two test pods left 1.2 GB behind.

**Cause.** kubelet **creates** `subPathExpr: $(POD_NAME)` directories but never deletes them.
Per finished job:

| Path | Size |
|---|---|
| `externals/<pod>` | ~595 MB |
| `work/<pod>` | ~325 MB–1.2 GB (checkout + restored caches) |
| `docker/<pod>` | ~13 MB + whatever the build pulled |
| `buildkit/<pod>` | build cache |

At ~1 GB/job a 250 GB device fills in a couple of hundred jobs.

**Fix.** `manifests/30-store-gc.yaml` — a CronJob every 15 min that deletes any store directory
not belonging to a live pod. It lists pods via the API and **bails out without deleting if that
call fails**, so a running job can never lose its workspace. Verified freeing 1.84 GB in one run.

**This is not optional.** Remove it and the device fills.

### …but a naive GC destroys running jobs (finding 7b)

The first version snapshotted the live pod list **once**, then deleted for as long as it
took. With 273 directories at ~1.3 GB each that took **4m40s**, and any pod starting inside
that window wasn't in the snapshot:

```
23:00:00Z  GC starts, snapshot = {9kxjg, jvjnv, pnmgb}
23:00:37Z  cohort 1 starts on phmmd   <- not in snapshot
23:00:42Z  cohort 2 starts on l5965   <- not in snapshot
23:03:32Z  both jobs die:
           Error: spawn .../_work/_tool/node/26.1.0/x64/bin/node ENOENT
23:04:40Z  GC completes
```

It deleted the `_work` of two running jobs, including the tool cache `actions/setup-node`
had just populated. The symptom looks like a corrupt tool cache or a flaky action; the cause
is the GC. Two jobs failing at the *same second* is the tell — that's an external event, not
two coincidental flakes.

Classic time-of-check-to-time-of-use. The fix has three guards, all of them load-bearing:

1. **Re-check liveness immediately before every delete** (`kubectl get pod <name>`), never
   from an up-front snapshot.
2. **Skip anything modified in the last 10 minutes**, so a pod that exists but isn't yet
   visible can't be caught.
3. **Abort if the API becomes unreachable mid-sweep** — "cannot tell" must never mean
   "safe to delete".

**The RBAC Role needs `get`, not just `list`.** `kubectl get pod <name>` requires the `get`
verb; with only `list` that call fails on RBAC, the script reads the failure as "pod is
gone", and it deletes a running job's directory anyway — reintroducing the very bug the
re-check exists to prevent. This was caught only because the first fix was tested with a
manual job before enabling the schedule.

**Watch the summary line.** It prints `freed …; kept N; skipped N`. If `kept` is **0** while
runners are live, guard 2 is broken — almost certainly the missing `get` permission.

---

## 8. NFS is wrong for CI workspaces — 16x slower on real cache restore

**Symptom.** `Cache pnpm store` takes 71 s. It looks like a slow cache download; it isn't.

Breakdown from a job log:

```
17:52:17  Cache hit
17:52:19  Cache Size: ~207 MB       <- 1.9s to look up + fetch
17:52:19  tar -xf ... unzstd
17:53:27  Cache restored            <- 68 SECONDS in extraction
```

**Cause.** The pnpm store is **35,883 files**. NFS is excellent sequentially and terrible on
per-file metadata round-trips.

Measured on this host, extracting the same real 207 MB cache blob:

| `_work` on | Extraction |
|---|---|
| NFS | **82 s** |
| iSCSI LUN | **5 s** |

Raw throughput is the opposite story — NFS 564 MB/s vs the local spinning disk's 69 MB/s —
which is exactly what makes this trap easy to fall into.

**Fix.** `_work` lives on the block device with everything else. In production the
`Cache pnpm store` step went **71 s → 7–13 s**.

**Beware the benchmark that misleads.** An earlier `git clone` test showed NFS only 10% slower
and was used to justify NFS — it moved 130 files. Benchmark with something file-count-realistic
or you will reach the wrong conclusion.

---

## 9. The service account token silently hijacks `kubectl`'s namespace

**Symptom.** A workflow's `kubectl port-forward` against its **own** kind cluster dies instantly:

```
kubectl port-forward svc/org-service 3001:3000 &
Error from server (NotFound): namespaces "arc-runners" not found
```

Tests then fail with `ECONNREFUSED` in a `BeforeAll` hook. It reads exactly like E2E flakiness.

**Cause.** client-go resolves a namespace as: `--namespace` → kubeconfig context namespace →
`"default"`. **But** if the context sets no namespace *and* in-cluster config is "possible" —
the SA token file exists **and** `KUBERNETES_SERVICE_HOST` is set, both of which kubelet gives
every pod — it uses the **service account's** namespace from
`/var/run/secrets/kubernetes.io/serviceaccount/namespace`. In a runner pod that is the runner
namespace.

This affects *any* `kubectl` invocation in *any* workflow that omits `-n`. A GitHub-hosted
runner has neither the token nor the env var, so it resolves to `default` and works.

**Fix.** `automountServiceAccountToken: false` on the runner pod. Safe because default
containerMode already assigns the chart's **no-permission** service account — the runner never
needed API access. **If you ever switch to `containerMode: kubernetes`, that mode does need
the token and this must be reverted.**

---

## 10. `fs.inotify.max_user_instances` — kind-in-CI dies at the default 128

**Symptom.**

```
failed to create fsnotify watcher: too many open files.
Consider adjusting inotify limits:
https://kind.sigs.k8s.io/docs/user/known-issues/#pod-errors-due-to-too-many-open-files
```

kind itself comes up fine. Downstream, an operator can't create watchers, never becomes
functional, and whatever waits on it times out — here `kubectl wait dopplersecret --all
--timeout=300s`. You also see `dial tcp 10.96.0.1:443: i/o timeout` as a secondary effect,
because kube-proxy and CNI use inotify too.

**Cause.** Ubuntu's default `fs.inotify.max_user_instances = 128`. It is a **per-UID** limit,
and everything kind runs inside dind is uid 0 on the host — so *all* concurrent runners share
one budget of 128. A single kind cluster with a full app stack exhausts it alone.
(`max_user_watches` was already 1048576 here and was not the problem.)

**Fix.** `manifests/50-node-tuning.yaml`, a DaemonSet with a privileged init container setting
`max_user_instances=8192`.

Why a DaemonSet: these sysctls are **not namespaced**, so a pod cannot set them for itself via
`securityContext.sysctls` (kubelet rejects non-namespaced sysctls). They must be set on the
host, and a one-off `sysctl -w` is lost on reboot. `host/99-kind-inotify.sysctl` is the
`/etc/sysctl.d/` equivalent if you have root and prefer that; then the DaemonSet is redundant.

---

## 11. `/dev/shm` is 64 MB — Chromium is unstable

**Symptom.** Occasional browser-test failures: `page.waitForSelector: Timeout 15000ms
exceeded` on an element that should render immediately, with no backend errors, no OOM kills,
no pod restarts, and a healthy cluster.

**Cause.** Kubernetes (like Docker) gives a container a 64 MB `/dev/shm`. Playwright documents
that Chromium is unstable at that size. GitHub-hosted runners are VMs where `/dev/shm` is
about half of RAM, so workflows assume gigabytes.

**Fix.** Mount a `medium: Memory` emptyDir at `/dev/shm`, 2Gi. Memory-backed emptyDirs count
against the container's memory limit, so keep it comfortably under.

**Honesty note:** this was diagnosed as the *likely* cause of 2/210 scenario failures, not
proven. It is a real divergence from hosted-runner behaviour producing exactly that class of
flakiness, and it is cheap to eliminate as a variable. If browser flakiness persists after
this, capture a Playwright trace before blaming infrastructure again.

---

## 12. Changing the pod spec rolls the runner set and briefly doubles requests

**Symptom.** CPU requests jumped from ~17% to **88%** during a routine `kubectl apply`.

**Cause.** When the `AutoscalingRunnerSet` pod template changes, ARC creates a **second**
`EphemeralRunnerSet` and drains the old one, so both exist briefly. In-flight jobs finish on
the old set — nothing is lost — but the node carries double the runner requests until it
settles (~90 s here).

**Practical advice.** Roll when CI is idle. It is safe mid-run, but it makes resource graphs
alarming and leaves less headroom. Changing only `minRunners`/`maxRunners` does **not** roll
pods — patch the `AutoscalingRunnerSet` directly for those.

---

## 14. Never set `GOROOT` (or any toolchain root) in the image

**Symptom.** `golangci-lint` fails across a whole Go package, in a job where `Setup Go`
reported success:

```
could not import go/token (/usr/local/go/src/go/token/position.go:8:2: could not import cmp
(-: # cmp
compile: version "go1.26.5" does not match go tool version "go1.26.3")) (typecheck)
```

**Cause.** This was **self-inflicted** — an earlier version of `runner-image/Dockerfile` added
`ENV GOROOT=/usr/local/go` alongside the Go install. `actions/setup-go` then installed Go
1.26.3 and prepended it to `PATH`, but it cannot override an explicitly-set `GOROOT`, so the
1.26.3 compiler read the image's 1.26.5 standard library. Every build in that job died.

Reproduced directly:

```
PATH go version  : go1.26.3        GOROOT still: /usr/local/go   -> compile: version mismatch
GOROOT unset     : go1.26.3        GOROOT: /tmp/sg/go            -> builds cleanly
```

**Fix.** Delete the `ENV GOROOT`. Go infers `GOROOT` from its own binary location (it resolves
the symlink), so `go env GOROOT` is correct in both cases — `/usr/local/go` when using the
image's Go, and setup-go's own directory when that's on `PATH`. GitHub's hosted images do not
set `GOROOT` globally either.

**Generalise this.** The same trap applies to `JAVA_HOME`, `GEM_HOME`, `PYTHONHOME`,
`NODE_PATH` and friends. Put the tool on `PATH`; do **not** pin its root in the environment,
or you break the matching `setup-*` action for everyone. `scripts/verify.sh` asserts `GOROOT`
is unset in a live runner pod.

**Wider lesson.** Adding a tool to close one gap (finding #4) opened a different one. After any
image change, re-run the *whole* verification, not just the thing you set out to fix.

## 15. `arc-hub-mirror` corrupts blobs under concurrency unless the descriptor cache is disabled

**Symptom.** `e2e-cluster-bootstrap` fails pulling a routine third-party image (seen on
`timberio/vector`, `victoriametrics/victoria-logs`, `dopplerhq/kubernetes-operator`, `qdrant/
qdrant`) with:

```
Failed to pull image "docker.io/<repo>:<tag>": failed to pull and unpack image "...":
short read: expected N bytes but got 0: unexpected EOF
Error: ErrImagePull
```

The mirror's own access log shows `HTTP 200` with `written=0` for that exact blob, repeatedly,
across different client pods and different digests over time — not a one-off. This recurred 19+
times over a few hours on 2026-09-07/08 before being root-caused. Two earlier fix attempts both
looked successful for a few minutes and then silently stopped working:
1. Deleting the on-disk dangling `_layers/sha256/<hash>/link` (no backing blob data) — fixed the
   disk, but the exact same digest broke again within ~5 minutes on a fresh concurrent pull.
2. `46-hub-mirror-blob-sweep.yaml`, a CronJob that finds and deletes dangling links every 5
   min — genuinely useful for the disk-level case, but structurally can't detect or fix the real
   cause below, so failures kept recurring on its watch (`checked=N removed=0` right before a
   fresh corruption).

**Cause.** `registry:2`'s default `config.yml` sets `storage.cache.blobdescriptor: inmemory`.
Under concurrent first-pulls of the *same* not-yet-cached blob — routine here, since every E2E
job's `observability` namespace pulls the same handful of third-party images at roughly the same
moment during cluster bootstrap, and multiple E2E jobs run concurrently across both runner
pools — the registry can cache a bad/zero-length descriptor in memory for that digest. Once that
happens, **every subsequent request for that digest is served the poisoned in-memory result**
(`200` + 0 bytes) regardless of what's actually on disk, until the process restarts. That's why
disk-only fixes (deleting the link, even a verified clean single re-fetch) kept getting silently
undone — the mirror was serving `200`/0 straight from memory before ever checking the (correct)
file. The exact write-path race that produces the bad descriptor in the first place is still
unconfirmed and is now moot for this environment (see Fix).

**Fix.** Disable the descriptor cache entirely:

```yaml
- name: REGISTRY_STORAGE_CACHE_BLOBDESCRIPTOR
  value: ""
```

(already in `45-hub-mirror.yaml`, on the `registry` container). Empty value disables the cache
layer outright — `distribution/distribution` only wraps the blobstore with a descriptor cache
when this config value is non-empty — so every request re-checks disk fresh. `kubectl set env`
(or reapplying this manifest) triggers a normal zero-downtime rolling restart, which also clears
whatever was already poisoned in memory at apply time.

**Verify.** Don't trust response headers alone (`Content-Length` can be checked without the body
matching if you only inspect headers, which is what an earlier verification attempt did before
the fix recurred). Fetch the body and count actual bytes:
```bash
POD=$(kubectl get pods -n arc-runners -l app=arc-hub-mirror -o jsonpath='{.items[0].metadata.name}')
kubectl exec -n arc-runners "$POD" -- sh -c 'wget -q -O /tmp/x http://localhost:5000/v2/<repo>/blobs/sha256:<hash>; wc -c /tmp/x'
```
To reproduce the actual trigger condition (not just a single fetch), force a blob cold and fire
several truly concurrent requests at it:
```bash
kubectl exec -n arc-runners "$POD" -- find /var/lib/registry/docker/registry/v2/repositories/<org>/<repo>/_layers/sha256/<hash> -maxdepth 0 -exec rm -rf {} \;
kubectl exec -n arc-runners "$POD" -- sh -c 'for i in 1 2 3 4 5 6 7 8 9 10; do wget -q -O /tmp/o$i http://localhost:5000/v2/<repo>/blobs/sha256:<hash> & done; wait; for i in 1 2 3 4 5 6 7 8 9 10; do wc -c /tmp/o$i; done'
```
All 10 should return the correct byte count. If any return 0, the fix isn't active — check
`kubectl exec ... env | grep REGISTRY` on the running pod (the static `/etc/docker/registry/
config.yml` inside the image still shows `blobdescriptor: inmemory`; that's expected, env vars
override at runtime without rewriting the baked-in file — don't be fooled by `cat`-ing it).

**Generalise this.** `kubectl set env` (or any live-cluster-only patch) is not a fix, it's a
patch that silently reverts the next time this manifest is reapplied. Whenever you fix something
live under time pressure, immediately mirror the change into the manifest before considering it
done — `kubectl diff -f <manifest>` should show no drift once you have.

**Wider lesson.** A response with the right headers is not proof of a correct body. When a fix
"stops working" faster than physically plausible for the failure mode you think you fixed
(minutes, not the next unrelated occurrence), suspect a cache serving stale results ahead of
whatever you just corrected, not a fresh instance of the same root cause.

Full incident history (19+ occurrences, two earlier partial mitigations, multiple sessions
converging on the same finding independently): see the `arc-e2e-mirror-blob-broken-pipe` memory
in `~/.claude/projects/-home-stefanrusek/memory/`.

## 16. Playwright version drift turns a no-op preload into a real apt-get update

**Symptom.** An E2E job fails fast (~70s in), in the `e2e-cluster-bootstrap` step, with an
`apt-get update` error against an unrelated repo, e.g.:

```
E: Failed to fetch https://cli.github.com/packages/dists/stable/main/binary-amd64/Packages.gz
   File has unexpected size (359 != 356). Mirror sync in progress?
Failed to install browsers
ERR_PNPM_RECURSIVE_EXEC_FIRST_FAIL  Command failed with exit code 1: playwright install --with-deps chromium
```

This looks like an unrelated apt-mirror blip (and partly is — see below), but the job shouldn't
have been running `apt-get` here at all.

**Cause.** The runner image pre-bakes Playwright's Chromium at a pinned `PLAYWRIGHT_VERSION` so
the per-job `playwright install --with-deps chromium` step is normally a fast no-op (see finding
in the Dockerfile's own comments, `runner-image/Dockerfile` around `ARG PLAYWRIGHT_VERSION`).
When `sugarmaple-app` bumps its own `playwright`/`@playwright/test` pin (here: 1.60.0 → 1.62.1,
2026-09-15) without the image's `ARG` being bumped to match, the cache key changes, the preload
silently misses, and `playwright install` falls back to a **real** install — which does a real
`apt-get update`, newly exposing the job to whatever's flaky in the OS package mirrors that day.
Here it happened to be `cli.github.com`'s repo (added to the image for `gh`, see finding above
this one in Dockerfile history) hitting a transient mirror-sync glitch.

**Fix.** Bump `ARG PLAYWRIGHT_VERSION` in `runner-image/Dockerfile` to match
`test/e2e/package.json`'s resolved version in `sugarmaple-app`'s `pnpm-lock.yaml` (not the caret
range — browser revisions are tied to the exact version), rebuild, push a new date-tagged image,
bump the tag in both `20-scale-set.yaml` and `21-scale-set-small.yaml`, apply when the pool is
idle. Also removed `/etc/apt/sources.list.d/github-cli.list` after installing `gh` in the same
Dockerfile stage — it was never needed post-install and was the immediate thing that turned this
version-drift into an actual failure instead of just a slower job.

**Generalise this.** Any "pin X to match version Y in another repo" pre-bake (this one, or
future ones) needs the two to move together. There's no automated check today — this was only
caught by a real job failure. If this recurs, consider a scheduled diff between the image's pin
and `sugarmaple-app`'s lockfile rather than waiting for a failure.

## 17. dind's containers (the E2E kind cluster) escape the runner pod's cgroups and limits

**Symptom.** The first E2E resource report (2026-09-30) showed dind at ~200 MiB and the whole
pod at ~1.2 GiB during a job that runs a full kind cluster with ~30 app pods. Meanwhile, host
memory showed a 12–13 GiB cgroup for each running E2E job.

**Cause.** dind runs `privileged`, which gives it the host cgroup namespace; its dockerd
(cgroupfs driver) creates every container's cgroup at the **host's**
`/sys/fs/cgroup/docker/<id>` — a sibling of `kubepods.slice`, not a child of dind's own scope.
So the kind node (and anything else a job runs with `docker run`) is:

- invisible in the runner pod's cgroups, `kubectl top`, and kubelet eviction accounting;
- bound by **no** limit — dind's `8Gi` covers only dockerd itself (`memory.max` on the
  `docker/<id>` cgroup is `max`).

Measured: kind node working set ~6 GiB (~13 GiB with page cache) per E2E job; with the large
pool at `maxRunners: 3` that is ~18 GiB of working set k8s neither sees nor limits.

**Evidence.** `cat /proc/self/cgroup` inside dind shows the host path (no cgroupns);
`ls /sys/fs/cgroup/docker/` on the host lists the kind nodes; walking a kind-node process's
PPid chain lands in dind's `cri-containerd-<id>.scope` under the runner pod.

**What we did.** Observability only, for now: `arc-resource-sampler` (47-resource-sampler.yaml)
attributes each `docker/<id>` to its runner pod through the process tree and samples every kind
pod inside it, so reports show the real job footprint and per-service memory. Stale, empty
`docker/<id>` cgroups from dead dinds accumulate on the host; they hold no memory.

**Not done (a design decision, not a bug fix):** bounding it. Options if it's ever needed:
point dind's dockerd at a cgroup parent inside its own scope (`--cgroup-parent` plus cgroupns /
delegation), or cap the kind node container itself (`docker update --memory`) from the job.
Both change E2E behaviour and should be trialled.

## 18. arc-cache freezes for 2+ minutes every 10 minutes without an index upstream doesn't ship

**Symptom.** E2E jobs fail `tilt ci` at its 20m timeout with a `buildx --cache-from type=gha`
layer pull stuck at the same byte count for many minutes (2026-10-12: git-service layer
`ef1dbfdb…` frozen at 13.63/71 MB from 06:00Z, job 114680646753). arc-cache logs
`Download stream failed ... Storage Reader Lease was lost` about 2 minutes after an `:x0` tick.
Earlier variants of the same freeze: `short read` / `failed size validation` on cache reads,
`CreateArtifact` ECONNRESET, and the 2026-10-09 liveness crash loop.

**Cause.** The server's built-in `*/10` `cleanup:storage-locations` selects orphaned rows with
`NOT EXISTS (SELECT … FROM cache_entries WHERE locationId = storage_locations.id)`. Upstream's
schema (server 9.7.0) has no index on `cache_entries.locationId`, so sqlite does a full scan of
`cache_entries` for every `storage_locations` row, which is quadratic. better-sqlite3 is
synchronous, so the whole server is frozen while the query runs. At ~49.6k entries every pass took
**~130–155 s even with nothing to delete**. Any download in flight across that window loses its
reader lease and dies.

**Evidence.** `EXPLAIN QUERY PLAN` showed `SCAN cache_entries` inside the correlated subquery.
On a copy of the live DB the query took **137,396 ms without the index and 45 ms with it**. The live plan
after the fix: `SEARCH cache_entries USING INDEX arc_infra_idx_cache_entries_locationId`.

**What we did.** `41-cache-server-index.yaml`, an hourly CronJob running
`CREATE INDEX IF NOT EXISTS arc_infra_idx_cache_entries_locationId` with the server's own image
(the chart has no initContainers hook). The liveness budget in `40-cache-server.yaml` (36 × 10s)
stays as a safety margin. Drop the CronJob once upstream adds its own index.

## 19. dind's default MTU (1500) is larger than the pod link (1450), so some servers hang

**Symptom.** Calls from inside the E2E kind cluster to api.github.com occasionally hang for
130-190 s, then fail with `ECONNRESET`. The socket is ESTABLISHED with empty queues and no
retransmits, so it looks like GitHub went silent. The same request from the host always works.

**Cause.** The runner pod's `eth0` is 1450 (flannel), but `dockerd` defaults to 1500 and kind copies
that. Containers advertise a 1460-byte MSS, so full-size replies don't fit the pod link and are
dropped. Most servers adapt; 48.202.248.39, which api.github.com resolved to in about 1 of 5 probes,
didn't.

**Evidence (2026-12-24).** A container on a 1450 network advertising 1460 hung 5/5 against
48.202.248.39 and worked 5/5 against 140.82.112.6; advertising 1410 it worked. In CI, with kind at
1450, org-service's calls to 48.202.248.39 took 0.14-0.22 s.

**What we did.** `--mtu=1450` on dockerd in `20-scale-set.yaml`; `verify.sh` checks docker0 against
the pod's `eth0`. The flag covers the default bridge, and kind copies it. Other user-defined Docker
networks don't inherit it: set `com.docker.network.driver.mtu` on those.

## 13. Things that look like problems but aren't

- **`docker system prune` frees nothing.** On a box like this Docker reports 0 B reclaimable
  because every "dangling" image is still referenced by a running container. Disk pressure here
  came from **unrotated container logs** (a single container had a 17 GB `json-file` log) —
  check `/var/lib/docker/containers/*/*-json.log` before pruning anything.
- **NFS `rm -rf` throwing `No such file or directory`** on entries `readdir` just returned is
  normal NFS behaviour during bulk delete, not corruption.
- **The E2E job's own `kind-registry` on `127.0.0.1:5001`** does not collide with a host
  registry on the same port — it is published inside the pod's network namespace.
- **Cache-restore steps taking ~10 s** are normal once `_work` is on the block device. It was
  71 s on NFS.
