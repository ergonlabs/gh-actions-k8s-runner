#!/usr/bin/env python3
"""Build and test a new runner image when sugarmaple-app's tool versions change or GitHub
releases a new actions-runner (it stops sending jobs to old ones: outage of 2026-12-25).

Runs from cron on the server. Reads the version list from sugarmaple-app's main and the
latest actions/runner release, compares them with runner-image/Dockerfile on arc-infra's
main and, if they differ, builds and
smoke-tests an image, pushes it to the local registry and commits the Dockerfile to branch
image/<tag>. When CI is idle it then puts the image live (Stefan's decision, 2026-12-29),
runs scripts/verify.sh, commits to main and sends Stefan a Slack summary. If the checks
fail it goes back to the previous image, says so, and does not try that image again.
After a rollout it deletes old images: the live, the previous and the newest stay, 3 in all.

  image-autobuild.py                 normal run
  image-autobuild.py --check         only say what would change
  image-autobuild.py --trial FILE    use FILE as the version list (it may also have a top-level
                                     "runner" version); build and test, but do not push,
                                     commit or send anything
"""
import argparse, datetime, fcntl, hashlib, json, os, pathlib, re, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.request

HOME = pathlib.Path.home()
INFRA = pathlib.Path(__file__).resolve().parent.parent
# Not /tmp and not a dot folder: the docker CLI is a snap and cannot read build files there
STATE_DIR = HOME / "image-autobuild"
APP = STATE_DIR / "sugarmaple-app"
STATE = STATE_DIR / "state.json"
APP_URL = "git@github.com:ergonlabs/sugarmaple-app.git"
LIST = "scripts/runner-tools.mjs"
REPO = "localhost:5001/ergonlabs/actions-runner"
MIN_FREE_GB = 10  # kubelet starts evicting runners below 5% (~5 GB)
MAX_TRIES = 3
TIDY_BELOW_GB = 15  # run ~/prune-disk.sh (build cache, untagged images) before a build
WAIT_DAYS = 3  # say so when CI has not been idle long enough for a rollout
MANIFESTS = ("manifests/20-scale-set.yaml", "manifests/21-scale-set-small.yaml")
RUNNER = "actions-runner"  # the name used in messages, next to the tool names
VERSION = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")
SHA = re.compile(r"[0-9a-f]{64}")

os.environ["PATH"] = f"{HOME}/.local/bin:/snap/bin:/usr/local/bin:/usr/bin:/bin"
os.environ.setdefault("KUBECONFIG", "/etc/rancher/k3s/k3s.yaml")
APP_ENV = {**os.environ, "GIT_SSH_COMMAND":
           f"ssh -i {HOME}/.ssh/sugarmaple-app-readonly -o IdentitiesOnly=yes -o BatchMode=yes "
           f"-o UserKnownHostsFile={HOME}/.ssh/known_hosts_github -o StrictHostKeyChecking=yes"}


class Stop(Exception):
    """A failure worth telling Stefan about."""


def log(*a):
    print(datetime.datetime.now(datetime.timezone.utc).strftime("%FT%TZ"), *a, flush=True)


def run(cmd, **kw):
    r = subprocess.run([str(c) for c in cmd], text=True, capture_output=True, **kw)
    if r.returncode:
        raise Stop(f"`{' '.join(str(c) for c in cmd[:4])}` failed: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout


def fetch(url):
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "curl/8"}), timeout=30) as r:
                return r.read().decode()
        except OSError as e:
            err = e
            time.sleep(3)
    raise Stop(f"could not fetch {url}: {err}")


# --- where each vendor publishes its checksum -------------------------------------------
def listed(url, filename):
    """The checksum of `filename` in a sha256sum-style list."""
    for line in fetch(url).splitlines():
        p = line.split()
        if len(p) == 2 and p[1].lstrip("*").removeprefix("./") == filename:
            return p[0]
    raise Stop(f"{filename} is not listed in {url}")


def go_sha(v):
    for r in json.loads(fetch("https://go.dev/dl/?mode=json&include=all")):
        if r["version"] == f"go{v}":
            return next(f["sha256"] for f in r["files"] if f["filename"] == f"go{v}.linux-amd64.tar.gz")
    raise Stop(f"Go {v} is not on go.dev")


def gh_asset_sha(repo, tag, name):
    """GitHub's own digest of a release file, for vendors that publish no checksum list."""
    for a in json.loads(fetch(f"https://api.github.com/repos/{repo}/releases/tags/{tag}"))["assets"]:
        if a["name"] == name and (a.get("digest") or "").startswith("sha256:"):
            return a["digest"][7:]
    raise Stop(f"no published checksum for {name} in {repo} {tag}")


GH = "https://github.com"
# list name -> (Dockerfile ARG prefix, checksum lookup or None when the installer checks it)
TOOLS = {
    "node": ("NODE", lambda v: listed(f"https://nodejs.org/dist/v{v}/SHASUMS256.txt", f"node-v{v}-linux-x64.tar.xz")),
    "pnpm": ("PNPM", lambda v: gh_asset_sha("pnpm/pnpm", f"v{v}", "pnpm-linux-x64")),
    "go": ("GO", go_sha),
    "playwright": ("PLAYWRIGHT", None),
    "kind": ("KIND", lambda v: listed(f"{GH}/kubernetes-sigs/kind/releases/download/v{v}/kind-linux-amd64.sha256sum", "kind-linux-amd64")),
    "kind-kubectl": ("KIND_KUBECTL", lambda v: fetch(f"https://dl.k8s.io/release/v{v}/bin/linux/amd64/kubectl.sha256").split()[0]),
    "doppler": ("DOPPLER", lambda v: listed(f"{GH}/DopplerHQ/cli/releases/download/{v}/checksums.txt", f"doppler_{v}_linux_amd64.tar.gz")),
    "golangci-lint": ("GOLANGCI_LINT", lambda v: listed(f"{GH}/golangci/golangci-lint/releases/download/v{v}/golangci-lint-{v}-checksums.txt", f"golangci-lint-{v}-linux-amd64.tar.gz")),
    "helm": ("HELM", lambda v: fetch(f"https://get.helm.sh/helm-v{v}-linux-amd64.tar.gz.sha256sum").split()[0]),
    "tilt": ("TILT", lambda v: listed(f"{GH}/tilt-dev/tilt/releases/download/v{v}/checksums.txt", f"tilt.{v}.linux.x86_64.tar.gz")),
}


# for the Slack summary: what CI uses it for, and the release notes
ABOUT = {
    "node": ("runs the app's code and tests", GH + "/nodejs/node/releases/tag/v{}"),
    "pnpm": ("installs the JavaScript packages", GH + "/pnpm/pnpm/releases/tag/v{}"),
    "go": ("builds git-service", "https://go.dev/doc/devel/release#go{}"),
    "playwright": ("drives the browser tests", GH + "/microsoft/playwright/releases/tag/v{}"),
    "kind": ("runs the E2E test cluster", GH + "/kubernetes-sigs/kind/releases/tag/v{}"),
    "kind-kubectl": ("controls the E2E test cluster", GH + "/kubernetes/kubernetes/releases/tag/v{}"),
    "doppler": ("fetches secrets", GH + "/DopplerHQ/cli/releases/tag/{}"),
    "golangci-lint": ("checks the Go code", GH + "/golangci/golangci-lint/releases/tag/v{}"),
    "helm": ("renders Kubernetes charts", GH + "/helm/helm/releases/tag/v{}"),
    "tilt": ("starts the app for E2E tests", GH + "/tilt-dev/tilt/releases/tag/v{}"),
    RUNNER: ("GitHub's program that runs our jobs", GH + "/actions/runner/releases/tag/v{}"),
}


def size(old, new):
    o, n = old.split("."), new.split(".")
    return "major" if o[0] != n[0] else "minor" if o[1] != n[1] else "patch"


def summary(changes):
    return "\n".join(f"• *{n}* {o} → {v} ({size(o, v)} update): {ABOUT[n][0]}. <{ABOUT[n][1].format(v)}|Release notes>"
                     for n, (o, v) in changes.items())


# --- reading versions ---------------------------------------------------------------------
def wanted_from_app():
    """The list from sugarmaple-app's main, or None while the script is not there yet."""
    if not (APP / ".git").exists():
        run(["git", "clone", "-q", "--depth", "1", "--branch", "main", APP_URL, APP], env=APP_ENV)
    run(["git", "-C", APP, "fetch", "-q", "--depth", "1", "origin", "main"], env=APP_ENV)
    run(["git", "-C", APP, "reset", "-q", "--hard", "FETCH_HEAD"])
    if not (APP / LIST).exists():
        return None
    # The repo's code runs without network, secrets or write access. (No no-new-privileges:
    # with the snap docker every exec then fails with "operation not permitted".)
    image = f"{REPO}:{live_tag()}"
    node = "exec $(ls -d /opt/baked-tools/node/*/x64/bin/node | tail -n1) "
    return run(["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--memory", "512m", "--pids-limit", "100",
                "-v", f"{APP}:/repo:ro", "-w", "/repo", "--entrypoint", "sh", image, "-c", node + LIST], timeout=120)


def parse(text):
    try:
        doc = json.loads(text)
        tools = doc["tools"]
        assert doc["schemaVersion"] == 1 and isinstance(tools, dict)
    except (ValueError, KeyError, TypeError, AssertionError):
        raise Stop("the version list from sugarmaple-app is not in the expected format")
    out = {}
    for name, v in tools.items():
        if name not in TOOLS:
            log(f"ignoring unknown tool {name!r}")
        elif not isinstance(v, str) or not VERSION.fullmatch(v):
            raise Stop(f"the version list has an unusable version for {name}")
        else:
            out[name] = v
    if not out:
        raise Stop("the version list from sugarmaple-app is empty")
    return out


def arg(dockerfile, name):
    m = re.findall(rf"^ARG {name}=(\S+)$", dockerfile, re.M)
    if len(m) != 1:
        raise Stop(f"expected exactly one `ARG {name}=` in the Dockerfile, found {len(m)}")
    return m[0]


def set_arg(dockerfile, name, value):
    arg(dockerfile, name)
    return re.sub(rf"^ARG {name}=\S+$", f"ARG {name}={value}", dockerfile, flags=re.M)


def live_tag():
    text = run(["git", "-C", INFRA, "show", f"origin/main:{MANIFESTS[0]}"])
    return re.search(rf"image: {re.escape(REPO)}:(\S+)", text)[1]


# --- the actions-runner base image ----------------------------------------------------------
RUNNER_IMAGE = "actions/actions-runner"
RUNNER_FROM = re.compile(rf"^FROM ghcr\.io/{RUNNER_IMAGE}:(\S+)$", re.M)


def runner_version(dockerfile):
    m = RUNNER_FROM.findall(dockerfile)
    if len(m) != 1 or not VERSION.fullmatch(m[0]):
        raise Stop("expected exactly one pinned actions-runner `FROM` line in the Dockerfile")
    return m[0]


def latest_runner():
    """GitHub's latest stable runner, or None while its container image is not published yet."""
    v = json.loads(fetch("https://api.github.com/repos/actions/runner/releases/latest"))["tag_name"].removeprefix("v")
    if not VERSION.fullmatch(v):
        raise Stop("the latest actions/runner release has an unusable version")
    token = json.loads(fetch(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{RUNNER_IMAGE}:pull"))["token"]
    req = urllib.request.Request(f"https://ghcr.io/v2/{RUNNER_IMAGE}/manifests/{v}", method="HEAD", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"})
    try:
        urllib.request.urlopen(req, timeout=30).close()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise Stop(f"could not look up the actions-runner {v} image: {e}")
    except OSError as e:
        raise Stop(f"could not look up the actions-runner {v} image: {e}")
    return v


def newer(a, b):
    return tuple(map(int, a.split("."))) > tuple(map(int, b.split(".")))


# --- preconditions --------------------------------------------------------------------------
def ci_busy():
    out = run(["kubectl", "get", "ephemeralrunner", "-n", "arc-runners", "-o",
               'jsonpath={range .items[*]}{.status.jobDisplayName}{"\\n"}{end}'])
    return any(line.strip() for line in out.splitlines())


def new_tag():
    tags = set(json.loads(fetch("http://localhost:5001/v2/ergonlabs/actions-runner/tags/list"))["tags"] or [])
    day = datetime.datetime.now(datetime.timezone.utc).strftime("%F")
    for suffix in ["", *"bcdefghijklmnopqrstuvwxyz"]:
        if day + suffix not in tags:
            return day + suffix
    raise Stop("no free image tag left for today")


def slack(text):
    sys.path.insert(0, str(HOME))
    import importlib
    importlib.import_module("ci-server-alert").send(text)


# --- going live ---------------------------------------------------------------------------
def clone_main(tmp):
    """A clean copy of arc-infra's main, so a half-edited checkout can never go live."""
    tree = pathlib.Path(tmp) / "arc-infra"
    run(["git", "clone", "-q", "--branch", "main", INFRA, tree])
    url = run(["git", "-C", INFRA, "remote", "get-url", "origin"]).strip()
    run(["git", "-C", tree, "remote", "set-url", "origin", url])
    run(["git", "-C", tree, "fetch", "-q", "origin"])
    run(["git", "-C", tree, "reset", "-q", "--hard", "origin/main"])
    for k in ("user.name", "user.email"):
        run(["git", "-C", tree, "config", k, run(["git", "-C", INFRA, "config", k]).strip()])
    return tree


def step(name, cmd, timeout):
    """Run one step with its output in a log file; returns (worked, output)."""
    out = STATE_DIR / f"{name}.log"
    with open(out, "w") as f:
        try:
            rc = subprocess.run([str(c) for c in cmd], stdout=f, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            f.write("\ntimed out\n")
            rc = 1
    return rc == 0, out.read_text()


def roll_back(tree, old):
    """Apply main's manifests again. No idle check: a bad image fails every job anyway."""
    run(["git", "-C", tree, "checkout", "-q", "origin/main", "--", *MANIFESTS])
    run(["kubectl", "apply", *(x for m in MANIFESTS for x in ("-f", tree / m))])
    for _ in range(60):
        time.sleep(5)
        pods = run(["kubectl", "get", "pods", "-n", "arc-runners", "-o",
                    'jsonpath={range .items[*]}{.status.phase}{" "}{.spec.containers[0].image}{"\\n"}{end}'])
        if f"Running {REPO}:{old}" in pods.splitlines():
            return True
    return False


def go_live(tag):
    """Returns "live", "waiting" (CI is busy, nothing changed) or a description of what failed."""
    with tempfile.TemporaryDirectory(prefix="rollout-", dir=STATE_DIR) as tmp:
        tree = clone_main(tmp)
        shutil.copy(INFRA / "config.env", tree / "config.env")  # verify.sh needs it; gitignored
        old = live_tag()
        run(["git", "-C", tree, "cherry-pick", f"origin/image/{tag}"])
        ok, out = step("rollout", [tree / "scripts/rollout-image.sh", tag], 900)
        if not ok and "applying at" not in out:
            if "CI is idle" in out:
                return "waiting"
            raise Stop(f"the rollout of {tag} could not start: {out.strip()[-300:]}")
        for attempt in (1, 2):  # a second look, so one slow answer does not undo a good image
            if ok:
                good, out = step("verify", [tree / "scripts/verify.sh"], 1200)
                if good:
                    break
        else:
            bad = [re.sub(r"\x1b\[[0-9;]*m", "", l).strip() for l in out.splitlines() if "FAIL" in l]
            log("rolling back to", old)
            try:
                back = roll_back(tree, old)
            except Stop as e:
                log("rollback error:", e)
                back = False
            why = "; ".join(bad)[:400] if ok and bad else f"see {STATE_DIR}/{'verify' if ok else 'rollout'}.log on the server"
            return (f"The live checks failed ({why}). " + (f"CI is back on `{old}`." if back else
                    f"*I also could not confirm that CI is back on `{old}`, so CI may be down.*"))
        run(["git", "-C", tree, "commit", "-qam", f"Roll out runner image {tag}\n\n"
             "Put live by scripts/image-autobuild.py after scripts/verify.sh passed."])
        for attempt in range(3):
            try:
                run(["git", "-C", tree, "push", "-q", "origin", "HEAD:main"])
                break
            except Stop:
                if attempt == 2:
                    raise
                run(["git", "-C", tree, "pull", "-q", "--rebase", "origin", "main"])
        # this image contains every older one's changes, so their branches are done too
        for b in run(["git", "-C", tree, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin/image/"]).split():
            if b <= f"image/{tag}":
                subprocess.run(["git", "-C", str(tree), "push", "-q", "origin", "--delete", b], capture_output=True)
    # keep the everyday checkout current, unless someone is working in it
    run(["git", "-C", INFRA, "fetch", "-q", "--prune", "origin"])
    if run(["git", "-C", INFRA, "branch", "--show-current"]).strip() == "main" and \
            not run(["git", "-C", INFRA, "status", "--porcelain", "--untracked-files=no"]).strip():
        subprocess.run(["git", "-C", str(INFRA), "merge", "-q", "--ff-only", "origin/main"], capture_output=True)
    return "live"


# --- old images ------------------------------------------------------------------------------
REGISTRY = ("registry", "http://localhost:5001")  # container, address
KEEP = 3
SINGLE = ("application/vnd.docker.distribution.manifest.v2+json", "application/vnd.oci.image.manifest.v1+json")
DATED = re.compile(r"\d{4}-\d{2}-\d{2}[a-z]?")


def manifest(tag):
    """(digest, parsed manifest) of a tag."""
    req = urllib.request.Request(f"{REGISTRY[1]}/v2/ergonlabs/actions-runner/manifests/{tag}", headers={"Accept": ", ".join(
        (*SINGLE, "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"))})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.headers.get_content_type() not in SINGLE:
            raise Stop(f"image {tag} is stored in a form the cleanup does not know; nothing was deleted")
        return r.headers["Docker-Content-Digest"], json.load(r)


def clean_registry(*needed):
    """Keep `needed` (the live and the previous image) and the newest up to KEEP; delete the rest.

    Only this repository's own entries are removed, then the registry's garbage collector frees
    layers no image uses. Not its --delete-untagged, which can break multi-part images.
    """
    name, url = REGISTRY
    tags = set(json.loads(fetch(f"{url}/v2/ergonlabs/actions-runner/tags/list"))["tags"] or [])
    if missing := set(needed) - tags:
        raise Stop(f"{', '.join(sorted(missing))} should be in the registry but is not; nothing was deleted")
    keep = set(needed)
    for t in sorted(filter(DATED.fullmatch, tags), reverse=True):
        if len(keep) < KEEP:
            keep.add(t)
    drop = sorted(tags - keep)
    if not drop:
        return []
    kept = {t: manifest(t) for t in keep}
    digests = {d.removeprefix("sha256:") for d, _ in kept.values()}
    base = "/var/lib/registry/docker/registry/v2/repositories/ergonlabs/actions-runner/_manifests"
    stored = run(["docker", "exec", name, "ls", f"{base}/revisions/sha256"]).split()
    if not digests <= set(stored) or not all(SHA.fullmatch(x) for x in stored):
        raise Stop("the registry's files are not laid out as expected; nothing was deleted")
    run(["docker", "exec", name, "rm", "-r", *(f"{base}/tags/{t}" for t in drop),
         *(f"{base}/revisions/sha256/{x}" for x in stored if x not in digests)])
    run(["docker", "exec", name, "registry", "garbage-collect", "/etc/docker/registry/config.yml"], timeout=600)
    run(["docker", "restart", name], timeout=120)  # it remembers deleted layers, which would break the next push
    for _ in range(30):
        try:
            urllib.request.urlopen(f"{url}/v2/", timeout=5).close()
            break
        except OSError:
            time.sleep(1)
    for t, (digest, m) in kept.items():
        if manifest(t)[0] != digest:
            raise Stop(f"image {t} changed during the registry cleanup")
        for part in (m["config"], *m["layers"]):
            req = urllib.request.Request(f"{url}/v2/ergonlabs/actions-runner/blobs/{part['digest']}", method="HEAD")
            with urllib.request.urlopen(req, timeout=30) as r:
                if int(r.headers["Content-Length"]) != part["size"]:
                    raise Stop(f"image {t} is damaged after the registry cleanup")
    log("deleted old images:", ", ".join(drop), "| kept:", ", ".join(sorted(keep)))
    return drop


# --- the build --------------------------------------------------------------------------------
def build(changes, trial):
    tidy = HOME / "prune-disk.sh"
    if shutil.disk_usage("/").free / 1e9 < TIDY_BELOW_GB and tidy.exists():
        log("tidying the main disk first")
        step("tidy", [tidy], 900)
    free = shutil.disk_usage("/").free / 1e9
    if free < MIN_FREE_GB:
        raise Stop(f"only {free:.0f} GB free on the server's main disk; the build needs {MIN_FREE_GB} GB")
    tag = "trial" if trial else new_tag()
    image = f"{REPO}:{tag}"
    with tempfile.TemporaryDirectory(prefix="build-", dir=STATE_DIR) as tmp:
        if trial:
            tree = pathlib.Path(tmp) / "arc-infra"
            run(["git", "clone", "-q", "--branch", "main", INFRA, tree])
        else:
            tree = clone_main(tmp)
        path = tree / "runner-image/Dockerfile"
        text = path.read_text()
        for name, (_, new) in changes.items():
            if name == RUNNER:
                text = RUNNER_FROM.sub(f"FROM ghcr.io/{RUNNER_IMAGE}:{new}", text)
                continue
            prefix, sha = TOOLS[name]
            text = set_arg(text, f"{prefix}_VERSION", new)
            if sha:
                digest = sha(new)
                if not SHA.fullmatch(digest):
                    raise Stop(f"the published checksum for {name} {new} looks wrong")
                text = set_arg(text, f"{prefix}_SHA256", digest)
        path.write_text(text)
        log("building", image)
        try:
            for name, cmd in (("build", ["docker", "build", "--progress=plain", "-t", image, tree / "runner-image"]),
                              ("smoke-test", [tree / "scripts/smoke-image.sh", image])):
                if not step(name, cmd, 1800)[0]:
                    raise Stop(f"the image {name} failed; the log is {STATE_DIR}/{name}.log on the server")
                log(name, "passed")
            if trial:
                return tag
            run(["git", "-C", tree, "checkout", "-q", "-b", f"image/{tag}"])
            title = ", ".join(f"{n} {new}" for n, (_, new) in changes.items())
            run(["git", "-C", tree, "commit", "-qam", f"Runner image {tag}: {title}\n\n"
                 "Built and smoke-tested by scripts/image-autobuild.py. Goes live separately."])
            run(["docker", "push", "-q", image])
            run(["git", "-C", tree, "push", "-q", "origin", f"image/{tag}"])
        finally:
            # the registry keeps what was pushed; the local copy only takes space on /
            subprocess.run(["docker", "rmi", image], capture_output=True)
    return tag


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--trial", metavar="FILE")
    a = ap.parse_args()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(STATE_DIR / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    try:
        state = json.loads(STATE.read_text())
    except (FileNotFoundError, ValueError):
        state = {}

    def save(**kw):
        state.update(kw)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1))
        tmp.replace(STATE)

    def notify(text):
        """Send now, or keep the message and try again on the next run."""
        try:
            slack(text)
            save(unsent=None)
        except Exception as e:
            log("could not send the Slack message, will retry:", e)
            save(unsent=text)

    def try_rollout(changes):
        tag, previous = state["tag"], live_tag()
        result = go_live(tag)
        if result == "live":
            save(live=tag, failed=None, told_waiting=None)
            log(tag, "is live")
            notify(f"CI now runs on the new runner image `{tag}`. All checks passed.\n*What was updated:*\n{summary(changes)}")
            try:
                clean_registry(tag, previous)
            except Exception as e:  # the rollout worked; this only costs disk space until it is fixed
                log("registry cleanup FAILED:", e)
                notify(f"CI is fine, but I could not clean up old runner images on `server`: {e}")
        elif result == "waiting":
            log("CI is busy; the rollout of", tag, "waits for the next run")
            if time.time() - state.get("built_at", time.time()) > WAIT_DAYS * 86400 and state.get("told_waiting") != tag:
                save(told_waiting=tag)
                notify(f"The new CI runner image `{tag}` has waited {WAIT_DAYS} days because CI is never idle when I check. "
                      f"I'll keep trying.\n*What it updates:*\n{summary(changes)}")
        else:
            save(rejected=state["built"])
            log(tag, "was rejected:", result)
            notify(f"The new CI runner image `{tag}` did not work, so I won't use it. {result}\n"
                  f"*What it would have updated:*\n{summary(changes)}")

    quiet = a.check or a.trial
    if not quiet and state.get("unsent"):
        notify(state["unsent"])
    key = "setup"
    try:
        listing = pathlib.Path(a.trial).read_text() if a.trial else wanted_from_app()
        if listing is None:
            if quiet or not state.get("waiting"):
                log(f"{LIST} is not on sugarmaple-app's main yet; checking only the actions-runner version")
            if not quiet:
                save(waiting=True)
        want = parse(listing) if listing is not None else {}
        run(["git", "-C", INFRA, "fetch", "-q", "origin", "main"])
        dockerfile = run(["git", "-C", INFRA, "show", "origin/main:runner-image/Dockerfile"])
        changes = {n: (cur, v) for n, v in want.items() if (cur := arg(dockerfile, f"{TOOLS[n][0]}_VERSION")) != v}
        current = runner_version(dockerfile)
        if a.trial:
            runner = json.loads(listing).get("runner", current)
            if not VERSION.fullmatch(runner):
                raise Stop("the trial file has an unusable runner version")
        else:
            latest = latest_runner()
            runner = latest if latest and newer(latest, current) else current
        if runner != current:
            changes[RUNNER] = (current, runner)
        if quiet:
            log("changes:", {n: f"{o} -> {v}" for n, (o, v) in changes.items()} or "none")
            if a.trial and changes:
                build(changes, True)
            return
        if not changes:
            if state.get("failed"):
                save(failed=None)
            return
        # one attempt per set of changes against one Dockerfile
        key = hashlib.sha256(json.dumps([changes, dockerfile], sort_keys=True).encode()).hexdigest()
        if state.get("rejected") == key:
            return
        if (state.get("failed") or {}).get("key") == key and state["failed"]["tries"] >= MAX_TRIES:
            return
        if state.get("built") == key:
            try_rollout(changes)
            return
        if ci_busy():
            log("CI is busy; the build waits for the next run")
            return
        log("changes:", changes)
        tag = build(changes, False)
        save(built=key, tag=tag, built_at=time.time(), failed=None)
        log("built", tag)
        try_rollout(changes)
    except Exception as e:
        log("FAILED:", e if isinstance(e, Stop) else repr(e))
        if quiet:
            sys.exit(1)
        prev = state.get("failed") or {}
        tries = prev["tries"] + 1 if prev.get("key") == key else 1
        save(failed={"key": key, "tries": tries, "error": str(e)})
        if tries == MAX_TRIES:
            notify(f"The automatic CI runner image update on `server` failed {MAX_TRIES} times, so I stopped trying: {e}\n"
                  "If this is about actions-runner, fix it within weeks: "
                  "GitHub stops sending jobs to old versions.")


if __name__ == "__main__":
    main()
