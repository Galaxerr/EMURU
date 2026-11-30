#!/bin/bash
# Run guarded Telegram, pinned Hermes and the restricted checker without network or credentials.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
image=${1:-emuru:ticket02-qualification}
daemon_root=$root
if [[ ${ACT:-} == true ]]; then
    # The host Docker daemon can only see files under the runner's workspace mount.
    daemon_root=$(python3 - "$root" <<'PY'
import runpy
import sys
from pathlib import Path

root = Path(sys.argv[1])
print(runpy.run_path(str(root / "scripts/hermes/container-check.py"))["docker_workspace"](root))
PY
    )
    mkdir -p "$root/.runtime"
    exchange=$(mktemp -d "$root/.runtime/repository-dispatch.XXXXXXXXXX")
    daemon_exchange=$daemon_root/${exchange#"$root"/}
else
    exchange=$(mktemp -d)
    daemon_exchange=$exchange
fi
coder="emuru-dispatch-fixture-${exchange##*.}"
owner_uid=$(id -u)
owner_gid=$(id -g)
cleanup() {
    docker rm -f "$coder" >/dev/null 2>&1 || true
    if [[ -S "$exchange/dispatch.sock" ]]; then
        unlink "$exchange/dispatch.sock"
    fi
    rmdir "$exchange"
}
trap cleanup EXIT
chmod 1733 "$exchange"

common=(
    --pull=never --network none --ipc none --read-only --cap-drop ALL
    --security-opt no-new-privileges
    --tmpfs /tmp:rw,noexec,nodev,nosuid,size=64m,nr_inodes=1024,mode=1777
    --mount "type=bind,src=$daemon_root/src,dst=/opt/emuru/src,readonly"
    --mount "type=bind,src=$daemon_root/infra/hermes,dst=/opt/emuru/infra/hermes,readonly"
    --entrypoint /opt/hermes/.venv/bin/python -e HOME=/tmp
)
docker run -d --init --name "$coder" "${common[@]}" \
    --user 20001:20001 --pids-limit 64 --memory 512m --memory-swap 512m --cpus 1 \
    -e "EMURU_REPOSITORY_OWNER_UID=$owner_uid" -e "EMURU_REPOSITORY_OWNER_GID=$owner_gid" \
    --mount "type=bind,src=$daemon_exchange,dst=/run/emuru-coder" \
    "$image" -I -B /opt/emuru/infra/hermes/repository-coder.py >/dev/null
for _ in {1..100}; do
    [[ ! -S "$exchange/dispatch.sock" ]] || break
    sleep 0.1
done
[[ -S "$exchange/dispatch.sock" ]]
docker run --rm "${common[@]}" --user "$owner_uid:$owner_gid" \
    --mount "type=bind,src=$daemon_exchange,dst=/run/emuru-coder,readonly" \
    --mount "type=bind,src=$daemon_root/tests/fixtures/repository-recovery.py,dst=/opt/emuru/tests/fixtures/repository-recovery.py,readonly" \
    "$image" -I -B /opt/emuru/tests/fixtures/repository-recovery.py
docker run --rm "${common[@]}" --user "$owner_uid:$owner_gid" \
    --mount "type=bind,src=$daemon_exchange,dst=/run/emuru-coder,readonly" \
    --mount "type=bind,src=$daemon_root/tests/fixtures/telegram-repository-admission.py,dst=/opt/emuru/tests/fixtures/telegram-repository-admission.py,readonly" \
    --mount "type=bind,src=$daemon_root/tests/fixtures/repository-dispatch.py,dst=/opt/emuru/tests/fixtures/repository-dispatch.py,readonly" \
    -e EMURU_FIXTURE_REPOSITORY_DISPATCH=1 \
    "$image" -I -B /opt/emuru/tests/fixtures/telegram-repository-admission.py /opt/emuru
docker run --rm "${common[@]}" --user "$owner_uid:$owner_gid" \
    --mount "type=bind,src=$daemon_root/tests/scout_board_case.py,dst=/opt/emuru/tests/scout_board_case.py,readonly" \
    "$image" -I -B -c '
import os, runpy, sys, tempfile
from pathlib import Path
sys.path.insert(0, os.environ["EMURU_HERMES_ROOT"])
case = runpy.run_path("/opt/emuru/tests/scout_board_case.py")["run"]
with tempfile.TemporaryDirectory() as directory:
    home = Path(directory) / "profile"
    case(home, "run")
    case(home, "reopen")
'
