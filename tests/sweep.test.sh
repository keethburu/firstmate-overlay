#!/usr/bin/env bash
# Drive the staged progress sweep and backend selector without runtime endpoints.
# Usage: bash tests/sweep.test.sh /absolute/vanilla-export /absolute/overlay-export
set -euo pipefail
baseline=${1:?vanilla export}/bin
candidate=${2:?overlay export}/bin
case "$baseline:$candidate" in /*:/*) ;; *) exit 2 ;; esac
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
home=$fixture/home
mkdir -p "$home"/{state,config,data/item} "$fixture/fakebin"
cp -R "$baseline" "$fixture/baseline"
cp -R "$candidate" "$fixture/candidate"

for bin in "$fixture/baseline" "$fixture/candidate"; do
  # Stub the structured backlog process and resource verdict only. The sweep
  # parser, away validation, queue authorization and backend selection are real.
  rm -f -- "$bin/fm-tasks-axi.sh" "$bin/fm-capacity.sh"
  printf '#!/bin/sh\nexit 0\n' > "$bin/fm-capacity.sh"
  cat > "$bin/fm-tasks-axi.sh" <<'SH'
#!/bin/sh
case "$1" in
  list)
    [ "${FAIL_INFLIGHT:-0}" = 0 ] || { echo 'fixture inflight unavailable' >&2; exit 1; }
    printf '%s\n' 'tasks[1]{id,title,kind,repo,blocked,held,hold_kind}:' '  active,Active fixture,ship,demo,no,no,-'
    ;;
  ready)
    if [ "${ONLY_FOLLOWUPS:-0}" = 0 ]; then
      printf '%s\n' 'ready[1]{id,title,kind,repo,priority}:' '  item,"A title, with a comma",scout,demo,-'
    fi
    printf '%s\n' 'ready_public_followups[1]{id,title,kind,repo,priority}:' '  item,Public follow-up,scout,demo,-'
    ;;
  *) exit 9 ;;
esac
SH
  chmod +x "$bin/fm-tasks-axi.sh" "$bin/fm-capacity.sh"
done
cat > "$fixture/fakebin/crew-state" <<'SH'
#!/bin/sh
[ "$1" = active ] || exit 9
printf 'state: working · source: %s · fixture\n' "${WORKING_SOURCE:-status-log}"
SH
cat > "$fixture/fakebin/forbidden" <<'SH'
#!/bin/sh
printf '%s\n' "$0 $*" >> "$FM_HOME/runtime-called"
exit 91
SH
chmod +x "$fixture/fakebin/crew-state" "$fixture/fakebin/forbidden"
for name in tmux herdr hc herdr-core treehouse curl ssh gh gh-axi hcloud; do
  ln -s forbidden "$fixture/fakebin/$name"
done
printf 'kind=ship\n' > "$home/state/active.meta"
printf 'auto\nadmit-spawns\n' > "$home/config/lane-capacity"
printf '# Fixture task\n' > "$home/data/item/brief.md"

isolated() {
  env -i PATH="$fixture/fakebin:$PATH" HOME="$home" FM_HOME="$home" \
    FM_CREW_STATE_BIN="$fixture/fakebin/crew-state" "$@"
}
base=$fixture/baseline/fm-progress-sweep.sh
sweep=$fixture/candidate/fm-progress-sweep.sh
[[ $(isolated "$base" --all) = "$(isolated "$sweep" --all)" ]]
printf 'PASS: without a plan the ordinary sweep matches the base\n'
[[ $(isolated FAIL_INFLIGHT=1 "$sweep" --queue-ready) = $'item\tscout\tdemo' ]]
[[ -z $(isolated ONLY_FOLLOWUPS=1 "$sweep" --queue-ready) ]]
printf 'PASS: queue readiness is independent of In-flight reads and excludes public follow-ups\n'

cat > "$home/state/.afk-contract" <<'RECORD'
version: 2
entered: 2025-01-01T00:00:00Z
entered_epoch: 1735689600
expected_return: -
reach_channels: none
reach_announced: Fixture only.
spend_max_concurrent_workers: 4
confirmed: 2025-01-01T00:00:00Z
confirmed_epoch: 1735689600
words: |-
  Run the fixture task.
RECORD
plan=$(python3 - "$home" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

home = Path(sys.argv[1])

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

away = sha(home / 'state/.afk-contract')
brief = sha(home / 'data/item/brief.md')
plan = home / 'config/overlay-queue.json'
plan.write_text(json.dumps({'version': 1, 'backend': 'herdr', 'away_sha256': away, 'tasks': [
    {'id': 'item', 'repo': 'demo', 'kind': 'scout', 'class': 'light', 'brief_sha256': brief, 'overflow': False},
]}))
print(sha(plan))
PY
)
[[ $(isolated "$sweep") = $'orphan\tfleet\toverlay-queue-zero-progress' ]]
[[ $(isolated WORKING_SOURCE=pane "$sweep") = $'orphan\tfleet\toverlay-queue-recheck' ]]
[[ -z $(isolated ONLY_FOLLOWUPS=1 "$sweep") ]]
printf 'PASS: only a live worker signal changes the authorized queue recovery wake\n'

: > "$home/config/progress-sweep"
watch_reason=$(isolated bash -c '
  . "$1"
  progress_orphans_enqueue && progress_orphans_enqueue && printf "%s\n" "$PROGRESS_ORPHAN_REASON"
' bash "$fixture/candidate/fm-watch.sh")
[[ $watch_reason = 'check: progress-orphan fleet overlay-queue-zero-progress' ]]
awk -F '\t' '$3 == "check" && $4 == "progress-orphan:fleet" { n++ } END { exit n != 1 }' "$home/state/.wake-queue"
printf 'PASS: the heartbeat queues one recovery wake without duplicating an unacknowledged wake\n'

printf 'herdr\n' > "$home/config/backend"
queue=$fixture/candidate/fm-overlay-queue.py
resolve() {
  isolated "$@" bash -c '. "$1"; fm_backend_name' bash "$fixture/candidate/fm-backend.sh"
}
selected=$(resolve)
[[ $selected = herdr ]]
isolated FM_OVERLAY_PLAN="$plan" "$queue" backend "$selected"
selected=$(resolve FM_BACKEND=tmux)
[[ $selected = tmux ]]
if out=$(isolated FM_OVERLAY_PLAN="$plan" "$queue" backend "$selected" 2>&1); then exit 1; fi
[[ $out = *'does not match the authorized queue backend'* ]]
printf 'PASS: queue checks normal Herdr selection and rejects an effective backend mismatch\n'

printf '  Changed words.\n' >> "$home/state/.afk-contract"
[[ $(isolated "$sweep" --all) = "$(isolated "$base" --all)" ]]
[[ ! -e $home/state/.overlay-queue.json && ! -e $home/runtime-called ]]
printf 'PASS: stale authorization falls back to baseline without runtime or queue mutation\n'
