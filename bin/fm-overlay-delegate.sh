#!/usr/bin/env bash
# Supervisor entry point for bounded advisory analysis under an admitted worker.
# Usage: fm-overlay-delegate.sh subtask TASK REQUEST
#        fm-overlay-delegate.sh check
#        fm-overlay-delegate.sh impact TASK standalone|REQUEST influenced|not-influenced
# See overlay docs/scheduling.md for private authorization and evidence records.
set -eu

BIN=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
FM_ROOT=${FM_ROOT_OVERRIDE:-${BIN%/*}}
FM_HOME=${FM_HOME:-$FM_ROOT}
STATE=${FM_STATE_OVERRIDE:-$FM_HOME/state}
CONFIG=${FM_CONFIG_OVERRIDE:-$FM_HOME/config}
DATA=${FM_DATA_OVERRIDE:-$FM_HOME/data}
export FM_HOME

# shellcheck source=bin/fm-gate-refuse-lib.sh
. "$BIN/fm-gate-refuse-lib.sh"
fm_refuse_if_gate_agent

refuse() { echo "overlay delegation: $1; no model substitution" >&2; exit 1; }
[ -z "${FM_TASK_ID:-}${FM_BOUNDED_DELEGATION_CHILD:-}" ] || refuse supervisor-only
case "${1:-}" in
  -h|--help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 0 ;;
  check|impact) exec python3 -I "$BIN/fm-overlay-delegate.py" "$@" ;;
  standalone-admitted)
    [ "$#" -eq 5 ] && [ "${FM_OVERLAY_DELEGATE_ADMISSION:-}" = standalone ] || refuse requires-guarded-spawn ;;
  subtask) [ "$#" -eq 3 ] || refuse 'expected subtask TASK REQUEST' ;;
  *) refuse 'expected check, subtask, or impact' ;;
esac
ID=$2
[[ "$ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || refuse invalid-id

# shellcheck source=bin/fm-wake-lib.sh
. "$BIN/fm-wake-lib.sh"
# shellcheck source=bin/fm-tasks-axi-lib.sh
. "$BIN/fm-tasks-axi-lib.sh"
# shellcheck source=bin/fm-backlog-transition-lib.sh
. "$BIN/fm-backlog-transition-lib.sh"
# shellcheck source=bin/fm-lease-lib.sh
. "$BIN/fm-lease-lib.sh"
# shellcheck source=bin/fm-backend.sh
. "$BIN/fm-backend.sh"
fm_backlog_directory_present "$STATE" "state directory" || refuse state-unavailable
if [ "$(fm_lease_actor)" = main ] && fm_lease_away_relocated; then
  refuse supervision-relocated
fi
fm_lease_forbid_branch "bounded delegation" --away-relocated
if [ "$1" = standalone-admitted ]; then
  # The spawn already holds admission/meta locks. Never wait here for a lease
  # command that might itself be waiting for one of those locks.
  lock="$STATE/.fm-lease-command.lock"
  fm_lock_try_acquire "$lock" || refuse lease-busy
  trap 'fm_lock_release "$lock"' EXIT
  if fm_lease_live "$ID" && [ "$FM_LEASE_ACTOR" != "$(fm_lease_actor)" ]; then
    refuse lease-owned-by-other-actor
  fi
  shift
  python3 -I "$BIN/fm-overlay-delegate.py" admit "$@"
  exit
fi

# Use the parent worker's existing project and spend admission; this synchronous
# call never acquires another worker place. Honor lifecycle and lane gates.
REQUEST=$3
[[ "$REQUEST" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] && [ "$REQUEST" != standalone ] || refuse invalid-subtask
control_lock='' lane_lock=''
cleanup() {
  [ -z "$lane_lock" ] || fm_lock_release "$lane_lock"
  [ -z "$control_lock" ] || fm_lock_release "$control_lock"
  fm_lease_guard_release
}
trap cleanup EXIT
fm_lease_guard "$ID" "bounded subtask delegation"
lock="$STATE/.control-$ID.lock"
fm_lock_try_acquire "$lock" || refuse parent-busy
control_lock=$lock
meta="$STATE/$ID.meta"
fm_backlog_record_present "$meta" "task record" "$STATE" || refuse parent-unowned
case "$(fm_meta_get "$meta" kind)" in scout|ship) ;; *) refuse parent-not-worker ;; esac
for suffix in control-parked control-relaunch backlog-close overflow-handoff review-park; do
  [ ! -e "$STATE/$ID.$suffix" ] && [ ! -L "$STATE/$ID.$suffix" ] || refuse parent-not-active
done
[ -z "$(fm_meta_get "$meta" saved_inactive_at)" ] || refuse parent-not-active
project=$(fm_meta_get "$meta" project)
gen=$(fm_meta_get "$meta" spawn_gen)
[ -n "$project" ] && [ -n "$gen" ] || refuse parent-identity-unverified
fm_backlog_row_probe "$DATA" "$ID" && [ "$FM_BACKLOG_ROW_STATE" = 'in_flight no no' ] || refuse parent-not-in-flight
if [ -e "$CONFIG/lane-capacity" ] || [ -L "$CONFIG/lane-capacity" ]; then
  if FM_STATE_OVERRIDE="$STATE" FM_CONFIG_OVERRIDE="$CONFIG" "$BIN/fm-capacity.sh" --spawn-gate-enabled </dev/null; then
    root=$(fm_firstmate_root_home "$FM_HOME") || refuse lane-root-unverified
    lock="$root/state/.lane-admission.lock"
    fm_lock_try_acquire "$lock" || refuse lane-busy
    lane_lock=$lock
    if [ -e "$CONFIG/overlay-queue.json" ] || [ -L "$CONFIG/overlay-queue.json" ]; then
      FM_STATE_OVERRIDE="$STATE" FM_CONFIG_OVERRIDE="$CONFIG" "$BIN/fm-capacity.sh" --spawn-gate light </dev/null || refuse lane-deferred
    else
      FM_STATE_OVERRIDE="$STATE" FM_CONFIG_OVERRIDE="$CONFIG" "$BIN/fm-capacity.sh" --spawn-gate </dev/null || refuse lane-deferred
    fi
  else
    rc=$?
    [ "$rc" -eq 1 ] || refuse lane-policy-unverified
  fi
fi
FM_OVERLAY_DELEGATE_ADMISSION=subtask python3 -I "$BIN/fm-overlay-delegate.py" subtask-admitted "$ID" "${project##*/}" "$REQUEST" "$gen"
