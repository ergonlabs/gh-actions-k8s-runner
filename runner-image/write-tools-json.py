#!/usr/bin/env python3
"""Build step: record the tool versions present in this image in /opt/arc/tools.json."""
import json, os, re, subprocess

BAKED = "/opt/baked-tools"
OUT = "/opt/arc/tools.json"
ON_PATH = {
    "go": ["go", "version"],
    "pnpm": ["pnpm", "--version"],
    "helm": ["helm", "version", "--short"],
    "kubectl": ["kubectl", "version", "--client=true"],
    "kustomize": ["kustomize", "version"],
    "kind": ["kind", "version"],
    "tilt": ["tilt", "version"],
    "yq": ["yq", "--version"],
    "doppler": ["doppler", "--version"],
    "golangci-lint": ["golangci-lint", "version"],
    "gh": ["gh", "--version"],
    "docker": ["docker", "--version"],
    "buildx": ["docker", "buildx", "version"],
}


def version_of(cmd):
    out = subprocess.run(cmd, cwd="/", capture_output=True, text=True, check=True).stdout
    # the first x.y.z printed; build metadata such as "+g1ad6e68" is dropped
    m = re.search(r"(?<![\d.])(\d+\.\d+\.\d+)", out)
    if not m:
        raise SystemExit(f"no version in output of {cmd}: {out!r}")
    return m.group(1)


tools, default = {}, {}
for name, cmd in ON_PATH.items():
    default[name] = version_of(cmd)
    tools[name] = {default[name]}
for name in os.listdir(BAKED):
    tools.setdefault(name, set()).update(v.lstrip("v") for v in os.listdir(f"{BAKED}/{name}"))
for v in tools["node"]:
    assert version_of([f"{BAKED}/node/{v}/x64/bin/node", "--version"]) == v

# Browser builds are tied to the exact Playwright version, which the browsers do not record.
tools["playwright"] = {os.environ["PLAYWRIGHT_VERSION"]}
for d in os.listdir(os.environ["PLAYWRIGHT_BROWSERS_PATH"]):
    m = re.fullmatch(r"chromium-(\d+)", d)
    if m:
        tools.setdefault("chromium", set()).add(m.group(1))
assert tools.get("chromium"), "no Chromium build found"

doc = {"schemaVersion": 1, "tools": {k: sorted(v) for k, v in sorted(tools.items())}, "default": default}
with open(OUT, "w") as f:
    json.dump(doc, f, indent=1)
os.chmod(OUT, 0o644)
print(json.dumps(doc))
