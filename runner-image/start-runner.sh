#!/bin/bash
# Runner container entrypoint. Links the tools baked into the image under
# /opt/baked-tools/<tool>/<version>/<arch> into the runner's tool cache (_work/_tool),
# which is a per-pod hostPath mount and so always starts empty. Best effort: if linking
# fails the setup-* actions download as before, so never block the runner from starting.
tools=/home/runner/_work/_tool
for src in /opt/baked-tools/*/*/*/; do
  src=${src%/}
  [ -d "$src" ] || continue
  dest="$tools/${src#/opt/baked-tools/}"
  [ -e "$dest" ] && continue
  mkdir -p "${dest%/*}" && ln -s "$src" "$dest" \
    || { echo "start-runner: could not link $src" >&2; continue; }
  # setup-node and setup-go only trust a version with this marker beside it
  [ ! -e "$src.complete" ] || touch "$dest.complete"
done
exec /home/runner/run.sh "$@"
