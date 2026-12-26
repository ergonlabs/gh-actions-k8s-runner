#!/usr/bin/env python3
"""Build and test a new runner image when sugarmaple-app's tool versions change or GitHub
releases a new actions-runner (it stops sending jobs to old ones: outage of 2026-12-25).

Runs from cron on the server. Reads the version list from sugarmaple-app's main and the
latest actions/runner release, compares them with runner-image/Dockerfile on arc-infra's
main and, if they differ, builds and
smoke-tests an image, pushes it to the local registry and commits the Dockerfile to branch
image/<tag>. It NEVER changes the live image: it sends Stefan a Slack message, and after
their yes someone merges the branch and runs scripts/rollout-image.sh <tag>.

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
    text = (INFRA / "manifests/20-scale-set.yaml").read_text()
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


# --- the build --------------------------------------------------------------------------------
def build(changes, trial):
    free = shutil.disk_usage("/").free / 1e9
    if free < MIN_FREE_GB:
        raise Stop(f"only {free:.0f} GB free on the server's main disk; the build needs {MIN_FREE_GB} GB")
    tag = "trial" if trial else new_tag()
    image = f"{REPO}:{tag}"
    with tempfile.TemporaryDirectory(prefix="build-", dir=STATE_DIR) as tmp:
        tree = pathlib.Path(tmp) / "arc-infra"
        run(["git", "clone", "-q", "--branch", "main", INFRA, tree])
        if not trial:
            url = run(["git", "-C", INFRA, "remote", "get-url", "origin"]).strip()
            run(["git", "-C", tree, "remote", "set-url", "origin", url])
            run(["git", "-C", tree, "fetch", "-q", "origin", "main"])
            run(["git", "-C", tree, "reset", "-q", "--hard", "origin/main"])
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
            for step, cmd in (("build", ["docker", "build", "--progress=plain", "-t", image, tree / "runner-image"]),
                              ("smoke test", [tree / "scripts/smoke-image.sh", image])):
                out = STATE_DIR / f"{step.replace(' ', '-')}.log"
                with open(out, "w") as f:
                    rc = subprocess.run([str(c) for c in cmd], stdout=f, stderr=subprocess.STDOUT, timeout=1800).returncode
                if rc:
                    raise Stop(f"the image {step} failed; the log is {out} on the server")
                log(step, "passed")
            if trial:
                return tag
            for k in ("user.name", "user.email"):
                run(["git", "-C", tree, "config", k, run(["git", "-C", INFRA, "config", k]).strip()])
            run(["git", "-C", tree, "checkout", "-q", "-b", f"image/{tag}"])
            summary = ", ".join(f"{n} {new}" for n, (_, new) in changes.items())
            run(["git", "-C", tree, "commit", "-qam", f"Runner image {tag}: {summary}\n\n"
                 "Built and smoke-tested by scripts/image-autobuild.py. Not live until rolled out."])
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
        if state.get("built") == key:
            return
        if (state.get("failed") or {}).get("key") == key and state["failed"]["tries"] >= MAX_TRIES:
            return
        if ci_busy():
            log("CI is busy; the build waits for the next run")
            return
        log("changes:", changes)
        tag = build(changes, False)
        save(built=key, tag=tag, failed=None)
        lines = "\n".join(f"• {n}: {o} → {v}" for n, (o, v) in changes.items())
        notify(f"A new CI runner image, `{tag}`, is built and passed its tests. It is *not live yet*.\n{lines}\n"
              f"To switch CI to it, tell the Claude session on `server`: \"roll out image {tag}\".")
        log("built", tag)
    except Exception as e:
        log("FAILED:", e if isinstance(e, Stop) else repr(e))
        if quiet:
            sys.exit(1)
        prev = state.get("failed") or {}
        tries = prev["tries"] + 1 if prev.get("key") == key else 1
        save(failed={"key": key, "tries": tries, "error": str(e)})
        if tries == MAX_TRIES:
            notify(f"The automatic CI runner image build on `server` failed {MAX_TRIES} times: {e}\n"
                  "The live image is unchanged. If this is about actions-runner, fix it within weeks: "
                  "GitHub stops sending jobs to old versions.")


if __name__ == "__main__":
    main()
