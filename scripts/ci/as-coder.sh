#!/usr/bin/env bash
set -euo pipefail

runner=(.venv/bin/python)
mkdir -p .runtime

if [ "$(id -u)" -eq 0 ]; then
  uid=$(id -u nobody)
  gid=$(id -g nobody)

  runtime_uid=$(stat -c %u .runtime)
  test "$runtime_uid" -eq 0 || test "$runtime_uid" -eq "$uid"
  install -d -o "$uid" -g "$gid" -m 700 .runtime

  home=$(mktemp -d "${RUNNER_TEMP:-/tmp}/coder-home.XXXXXX")
  chown "$uid:$gid" "$home"
  trap 'rm -rf -- "$home"' EXIT

  runner=(env HOME="$home" setpriv
    --reuid="$uid" --regid="$gid"
    --groups="$(stat -c %g /var/run/docker.sock)" .venv/bin/python)
fi

"${runner[@]}" "$@"
