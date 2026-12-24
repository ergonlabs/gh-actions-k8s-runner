#!/bin/bash
# Runner container entrypoint. Links the tools baked into the image under
# /opt/baked-tools into the runner's tool cache (_work/_tool), which is a per-pod
# hostPath mount and so always starts empty. Best effort: if linking fails the
# setup-* actions download as before, so never block the runner from starting.
tools=/home/runner/_work/_tool
for v in /opt/baked-tools/*/*; do
  [ -e "$v/x64.complete" ] || continue
  dest="$tools/${v#/opt/baked-tools/}"
  if [ ! -e "$dest" ]; then
    mkdir -p "$dest" && ln -s "$v/x64" "$dest/x64" && touch "$dest/x64.complete" \
      || echo "start-runner: could not link $v" >&2
  fi
done
exec /home/runner/run.sh "$@"
