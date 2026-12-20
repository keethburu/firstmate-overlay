# Staging and workload scheduling

## Compatibility and rollback

`bin/stage.py /absolute/firstmate /absolute/new-export --rev REV` resolves `REV` to a commit and stages the overlay into an export of its committed files.
For vanilla upstream, use the exact Firstmate `main` commit in `patches/upstream.json`; staging also verifies its interface fingerprints before applying the upstream variant.
Earlier compatible bases still use the original full fingerprint set in `patches/base-files.json`.
Staging does not follow a moving upstream branch or accept another upstream commit just because the patch would apply.
It does not modify the source checkout, install hooks, start services, or copy local state.
It needs Python 3.10+, Git and tar; the staged scheduler also uses Firstmate's ordinary Bash and jq dependencies.
A changed fingerprint is an unsupported base, not permission to apply with fuzz.
For an upgrade, requalify the patch and guards against the new base in isolation before updating the fingerprints.
To rehearse rollback, use the same command with `--vanilla` and a different empty destination name.
A real rollout or rollback requires separate authorization and an attended cutover to one runtime root, with no pending starts or workload upgrades.
Do not overwrite or restore state from the export; keep task records, saved work, locks, and decisions in their original home.

## Opt-in authorization

Without `config/overlay-queue.json`, scheduling uses the vanilla path.
With it, require `config/lane-capacity` to start with `auto` and enable `admit-spawns`.
The plan is an operator authorization record, not a way to turn every ready task into authorized work.
Store it only in the owning home's private config.
The following illustrates the schema; fill both hashes from the exact file bytes before authorizing a pass.

```json
{
  "version": 1,
  "backend": "tmux",
  "away_sha256": "<sha256 of the current away record>",
  "tasks": [
    {
      "id": "example-scout",
      "repo": "example",
      "kind": "scout",
      "class": "light",
      "brief_sha256": "<sha256 of the task brief>",
      "overflow": false
    }
  ]
}
```

Order is the array order, not the order of probe results or backlog text, and a plan can list at most 32 distinct tasks.
Use `light` only for bounded investigations, `coding` for ordinary editing and focused checks, and `heavy` for authorized jobs with a substantial build or test footprint.
Automatic starts require a clear result from the base's dispatch resolver; a plan does not supply a fallback profile.
A ship must be eligible for ordinary `no-mistakes` intake with automatic landing off; the automated path does not choose a different delivery mode or override selection.
For automatic starts, the plan's `backend` must be `tmux` or `herdr` and match Firstmate's ordinary backend resolution.
The queue never passes a backend override; a mismatch refuses before runtime checks, and matching work still uses the selected backend's existing spawn guards.
Herdr route selection is covered synthetically, not by starting or changing a live Herdr session.
Workload-aware admission itself uses the shared spawn gate, regardless of runtime backend.

## Admission and recovery

The class estimate is the greater of its floor and a class-specific nearest-rank p90 once five measured samples exist for the resource.
The fixed light, coding and heavy floors are respectively **1, 4 and 12 GiB** memory, **0.5, 1 and 3 CPU cores**, and **1, 3 and 6 GiB** disk.
They are conservative starting estimates informed by attributed lane peaks and bounded-build budgets, not per-process limits or a promise that a workload fits.
Do not classify by scout/ship alone: an investigative task can still involve a heavy build.
Untyped, stale or missing declarations use the greater of all class costs and the original pooled estimate, resource by resource.

The gate checks live resource probes, floors, startup reservations, pressure hysteresis and the machine-wide ceiling under Firstmate's existing admission lock.
The watchdog uses light-class headroom as the growth allowance; each actual start must independently fit its own class.
Missing required probes cannot authorize a typed start.
Active workers remain counted and reflected in live resource readings; initial reservations cover the startup interval before their load is visible.
To increase demand, obtain a separately authorized heavy admission; replacing an active worker does not upgrade its reservation.
On bases with saved-work readmission, preserve the work through that process and seek readmission with updated authorization.
Where the base supplies a bounded local build wrapper, the overlay makes it reject tracked workers without heavy admission while retaining its lock, kernel limit and headroom checks.
Staging vanilla upstream does not add a build wrapper or a saved-work lifecycle.
This policy does not sandbox arbitrary commands a worker might run outside that wrapper.

On an away progress or handoff wake the supervision branch calls `fm-overlay-queue.py run` for the current plan.
That command rechecks readiness, the away record, the brief, occupancy and live capacity, and dispatches through the normal resolver, task lease and spawn transaction.
It does not start held, due-later, existing or saved tasks, or infer authority from a title.
A pass stops after two successful starts or eight launch attempts.
It backfills past resource deferrals, but after two successful bypasses the older item gets the next fit; if it cannot fit, correct the estimate or explicitly reconsider the order rather than bypassing it forever.
An unchanged launch refusal gets at most three retries (after 1, 5 and 15 minutes, on the next eligible wake).
A changed fit verdict or recorded occupancy reopens consideration without waiting for a worker message.
On vanilla upstream, enable its existing `config/progress-sweep` opt-in for watcher-driven queue rechecks.
If the queue needs reconsideration but no worker is verified working, the sweep emits a queue-level recovery wake, not a claim that a quiet worker can be freed.
No automatic recovery tears down a worker, edits a hold, releases an ambiguous place or restarts a shared validator.

The workload scheduler contains no remote worker handoff or provisioning paths.
For an explicitly overflow-authorized heavy row (`class: "heavy"`, `overflow: true`) with a local resource shortfall (`memory`, `cpu`, or `disk`), the queue defers with `overflow-guard-unavailable:<reason>` and leaves the row queued without invoking any external cloud command, submitting a VM, or transferring data.
Any existing `state/<task>.overflow-handoff` ownership evidence is preserved untouched and prevents the queue from re-launching that task locally.

## Bounded advisory delegation

Leave the ordinary Pi Sol route for implementation, stateful work, and mandatory validation.
A fresh, ready scout can instead return one bounded AGY Neon Low turn for an investigation, architecture critique, documentation question, or comparison.
The ordinary intake still owns dispatch approvals and overrides, project and lane admission, spend limits, and ownership.
An away queue must still pass its existing typed dispatch resolver and authorize the row as `light`.
Without a delegation approval or prior receipt, intake is unchanged.
Explicit worker overrides take precedence before any attempt; a typed dispatch that is not clear cannot authorize delegation.

In the owning home, put a trusted absolute path to the v1 `agent-delegate` executable in owner-only `config/overlay-delegation.json`:

```json
{"version": 1, "executable": "/absolute/bin/agent-delegate", "timeout_seconds": 75}
```

The turn budget defaults to 75 seconds and may be shortened to 1–75 seconds.
`bin/fm-overlay-delegate.sh check` runs only the toolkit's no-turn capability check; it may contact the native service for startup checks but sends no task or inference prompt.
The toolkit owns authentication, isolation, and the fixed AGY model; see its v1 documentation for prerequisites and data handling.
Set `AGENT_DELEGATE_AUTH_FILE` as the toolkit requires, without handing it the normal worker or supervisor environment.

For a standalone scout, the operator writes `data/<task>/delegate-standalone.approval.json` and a separate `delegate-standalone.txt` beside its ordinary `brief.md`.
Use private, owner-owned regular files (`0600`) for the approval and submission; the state, config, data and task directories and the local brief must not be group/world writable.
The submission is nonempty UTF-8 of at most 128 KiB and contains only the task and excerpts explicitly cleared for the native service.
The overlay sends the exact approved submission snapshot, never the task brief, project paths, conversation, or files referenced by the submission.
An existing `config/dispatch-never-send` adds a case-insensitive, whitespace-normalized literal veto on the submitted text; an unsafe or unreadable list also refuses.
No title, free-text instruction, or model judgment grants eligibility.

```json
{
  "version": 1,
  "task": "example-scout",
  "project": "example",
  "purpose": "advisory-read-only",
  "intent": "documentation",
  "brief_sha256": "<SHA-256 of exact brief.md bytes>",
  "input_sha256": "<SHA-256 of exact delegate-standalone.txt bytes>"
}
```

Supported intents are `investigate`, `critique`, `documentation`, and `compare`; `documentation` uses the toolkit's `investigate` operation.
This approval is only for an evidence-based answer, not for modifying files, navigating live systems, or satisfying any required review.
To ask the same tool for a bounded subtask, a supervisor uses `bin/fm-overlay-delegate.sh subtask PARENT REQUEST` while the ordinary parent worker is active and unheld.
The files are `data/<parent>/delegate-subtask.<request>.approval.json` and `delegate-subtask.<request>.txt` with the same approval fields plus `request` and the parent's current `spawn_gen`.
The parent retains its assignment and validation gates; a saved, held, or replaced parent does not authorize the call.

`fm-spawn.sh` returns 76 for an intercepted scout with durable `delegate-standalone.result.json`, even on a refusal or uncertain completion; it starts no worker and does not change the backlog row.
Subtasks return success only for valid findings, stored in the matching `delegate-subtask.<request>.result.json`.
The queue and sweep leave standalone receipts for supervisor reconciliation rather than redispatching them.
The supervisor reads the result as untrusted evidence, verifies it against the supplied material, and follows the ordinary approval and backlog completion rules using a reviewed `data/<task>/report.md`, not raw model output.
A pending, unavailable, or failed receipt is not a successful report, a retry permit, or permission to substitute a model.
Before rollback or any separately authorized disposition, reconcile these receipts privately rather than deleting them to reopen automatic intake.

Each admitted approval leaves one private receipt with `eligible`, `invoked`, `turn_started`, `status`, `reason`, `elapsed_ms`, available sanitized `usage`, and the evidence string on success.
Count `eligible` receipts against known `invoked` wrapper runs and `turn_started: true` confirmed turns; receipts do not count backlog rows that were never admitted.
An `unavailable` toolkit response establishes that no inference prompt was sent; most `failed` responses do not establish whether a turn began, so `turn_started` remains null.
A pending receipt means the wrapper outcome was not confirmed, and missing usage is unknown, not zero.
No raw diagnostics, account labels, or telemetry are retained or published; anonymous quota buckets are account-level observations, not the turn's cost.
`impact` starts as `unknown`; after evaluating successful findings, the supervisor may explicitly record `bin/fm-overlay-delegate.sh impact TASK standalone|REQUEST influenced|not-influenced`.

## Isolated verification and benchmark replay

Run `python3 tests/test_queue.py` for the queue protocol, stale-plan binding, local backfill/safety rules, and absence of cloud side effects.
Run `python3 tests/test_benchmark.py` or `python3 benchmarks/replay.py` to replay the synthetic public idle-period fixtures (`benchmarks/fixtures/synthetic-idle-periods.json`) comparing vanilla pooled admission against local workload-aware admission, backfilling, and heavy-job deferral.
To evaluate private historical idle periods, run `python3 benchmarks/replay.py /path/to/private-observations.json --evidence-kind private-observation-replay` outside the repository so private observations, project names, and paths stay out of the repo and PR.
Replay outputs are simulated admission decisions over recorded or synthetic snapshots and explicitly list unknowns; they are not measured production wall-clock savings.
Against a qualified base staged both ways, run `bash tests/capacity.test.sh /absolute/vanilla-export /absolute/overlay-export` for admission and `bash tests/sweep.test.sh /absolute/vanilla-export /absolute/overlay-export` for ready-row isolation and recovery.
These checks drive the staged gates and sweep with synthetic probes and records; no provider, real workers, cloud resources, or deployment is required.
Run `python3 -B tests/test_delegation.py` for offline toolkit response and refusal fixtures.
With `jq` and `tasks-axi` available, run `FM_OVERLAY_TEST_EXPORT=/absolute/overlay-export python3 -B tests/test_delegation.py StagedIntakeTest` against each qualified staged base to exercise the real spawn, backlog, and subtask intake with synthetic evidence and fake runtime executables.
