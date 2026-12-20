#!/usr/bin/env bash
# Exercise the real baseline and staged overlay with synthetic resource probes.
# Usage: bash tests/capacity.test.sh /absolute/vanilla-export /absolute/overlay-export
set -euo pipefail
baseline=${1:?vanilla export}/bin
candidate=${2:?overlay export}/bin
case "$baseline:$candidate" in /*:/*) ;; *) exit 2 ;; esac
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
home=$fixture/home
mkdir -p "$home"/{state,projects,config} "$fixture"/{proc,sys,fakebin}
export HOME=$home FM_HOME=$home FM_CONFIG_OVERRIDE=$home/config FM_STATE_OVERRIDE=$home/state
export FM_DATA_OVERRIDE=$home/data FM_PROJECTS_OVERRIDE=$home/projects
export FM_PROC_ROOT_OVERRIDE=$fixture/proc FM_SYS_ROOT_OVERRIDE=$fixture/sys
export PATH="$fixture/fakebin:$PATH"
export FM_LANE_CAPACITY_PUBLISH_INTERVAL=0
printf '#!/bin/sh\necho Linux\n' > "$fixture/fakebin/uname"
printf '#!/bin/sh\necho 16\n' > "$fixture/fakebin/getconf"
printf '#!/bin/sh\nprintf "Filesystem 1024-blocks Used Available Capacity Mounted on\\nfixture 100000000 100000 90000000 1%%%% /\\n"\n' > "$fixture/fakebin/df"
chmod +x "$fixture/fakebin/"*
printf '0.5 0.5 0.5 1/100 1\n' > "$fixture/proc/loadavg"
mkdir -p "$fixture/proc/sys/kernel/random"
printf 'fixture\n' > "$fixture/proc/sys/kernel/random/boot_id"
printf 'MemTotal: 16777216 kB\nMemAvailable: 6291456 kB\n' > "$fixture/proc/meminfo"
printf 'auto\nadmit-spawns\nmin-avail-gb 4\nmax-lanes 9\nreserve-flag %s\n' "$home/reserve" > "$home/config/lane-capacity"
printf '{"version":1,"backend":"tmux","away_sha256":"%064d","tasks":[]}\n' 0 > "$home/config/overlay-queue.json"
jq -nc '{schema:"fm-lane-footprint.v1",lanes:{},history:[range(5)|{peak_mem_gb:8,mean_cpu_cores:2,disk_gb:5}]}' > "$home/state/lane-footprint.json"

check() {
  local expected=$1 reason=$2 desc=$3 status=0 out
  shift 3
  out=$("$@" 2>&1) || status=$?
  if [[ $status != "$expected" || $out != *"$reason"* ]]; then
    printf 'FAIL: %s (expected %s, got %s)\n' "$desc" "$expected" "$status" >&2
    exit 1
  fi
  printf 'PASS: %s\n' "$desc"
}
check 75 'a lane needs 8 GB' 'pooled p90 locks out a cheap task' "$baseline/fm-capacity.sh" --spawn-gate
check 0 '' 'light class fits beyond the same reserve' "$candidate/fm-capacity.sh" --spawn-gate light
check 75 'overlay-lane:memory' 'coding class cannot borrow the reserve' "$candidate/fm-capacity.sh" --spawn-gate coding
check 75 'overlay-lane:memory' 'heavy class cannot borrow the reserve' "$candidate/fm-capacity.sh" --spawn-gate heavy
check 75 'overlay-lane:memory' 'unknown is not treated as a light task' "$candidate/fm-capacity.sh" --spawn-gate
for task in first second; do
  printf 'kind=ship\nspawn_gen=s%s.1.1\nworkload_class=light\n' "$(date +%s)" > "$home/state/$task.meta"
  if [[ $task = first ]]; then
    check 0 '' 'one starting light reservation leaves one more' "$candidate/fm-capacity.sh" --spawn-gate light
  fi
done
check 75 'overlay-lane:memory' 'two starting reservations consume all available headroom' "$candidate/fm-capacity.sh" --spawn-gate light
printf 'saved_inactive_at=42\n' >> "$home/state/second.meta"
if [[ -f $baseline/fm-worker-occupancy-lib.sh ]]; then
  check 0 '' 'verified saved worker does not spend the startup budget' "$candidate/fm-capacity.sh" --spawn-gate light
else
  check 75 'overlay-lane:memory' 'a base without saved-work admission still counts that worker' "$candidate/fm-capacity.sh" --spawn-gate light
  rm -f -- "$home/state/second.meta"
fi
: > "$home/reserve"
check 75 'overlay-lane:reserve' 'reserve flag defeats every class' "$candidate/fm-capacity.sh" --spawn-gate light
rm -f -- "$home/reserve" "$fixture/proc/meminfo"
check 75 'overlay-lane:unmeasurable' 'unknown memory cannot fall back to the ceiling' "$candidate/fm-capacity.sh" --spawn-gate light
printf 'MemTotal: 16777216 kB\nMemAvailable: 6291456 kB\n' > "$fixture/proc/meminfo"
mkdir -p "$fixture/proc/pressure"
printf 'some avg10=15.00 avg60=10.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' > "$fixture/proc/pressure/memory"
"$candidate/fm-capacity.sh" --publish > /dev/null
check 75 'overlay-lane:memory-pressure' 'host PSI overrides a fitting class' "$candidate/fm-capacity.sh" --spawn-gate light
printf 'some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' > "$fixture/proc/pressure/memory"
for _ in 1 2; do
  "$candidate/fm-capacity.sh" --publish > /dev/null
  check 75 'overlay-lane:memory-pressure' 'a clean read alone cannot reopen pressure gate' "$candidate/fm-capacity.sh" --spawn-gate light
done
"$candidate/fm-capacity.sh" --publish > /dev/null
check 0 '' 'third clean publish recovers admission' "$candidate/fm-capacity.sh" --spawn-gate light
if [[ -x $baseline/fm-heavy-build.sh ]]; then
  check 75 'heavy build requires verified saved-work readmission' 'light worker cannot escalate in place' \
    env FM_TASK_ID=first "$candidate/fm-heavy-build.sh" "$home/state/lock" -- false
  [[ ! -e $home/state/lock ]]
else
  [[ ! -e $candidate/fm-heavy-build.sh ]]
fi
rm -f -- "$home/state/first.meta" "$home/state/second.meta" "$home/state/lane-capacity.json"
cp "$home/state/lane-footprint.json" "$fixture/original-ledger"
jq '.history += [range(5)|{class:"light",peak_mem_gb:3,mean_cpu_cores:0.1,disk_gb:0.2}]' \
  "$fixture/original-ledger" > "$home/state/lane-footprint.json"
check 75 'a lane needs 3 GB' 'measured class peaks can raise the light floor' "$candidate/fm-capacity.sh" --spawn-gate light
mv "$fixture/original-ledger" "$home/state/lane-footprint.json"
rm -f -- "$home/config/overlay-queue.json"
check 75 'a lane needs 8 GB' 'opt-out restores the pooled gate' "$candidate/fm-capacity.sh" --spawn-gate
[[ $("$baseline/fm-capacity.sh") = "$("$candidate/fm-capacity.sh")" ]]
printf 'PASS: pooled opt-out reports agree with the base\n'
