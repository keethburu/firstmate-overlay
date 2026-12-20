# firstmate-overlay

A heavy build is next in the queue, but the machine doesn't have enough free memory for it. A ready, authorized investigation that only needs to read code can still fit. `firstmate-overlay` lets Firstmate start that investigation without treating the whole queue as blocked or starting the build anyway.

- **Opt-in admission:** An operator authorizes specific tasks as light, coding, or heavy. Firstmate checks each start against live local capacity. Without an overlay queue plan, scheduling stays vanilla.
- **Bounded backfill and stall recovery:** Work that fits can pass a resource-blocked task, but only a limited number of times. Capacity or occupancy changes can reopen consideration. If work is queued and no worker is verified as working, the watcher requests another scheduling pass without freeing or restarting workers.
- **Independent updates:** The overlay is staged into a separate export from a compatible Firstmate revision; it doesn't patch the source checkout. Update vanilla Firstmate separately and recheck compatibility before staging a new revision. Changed fingerprints are unsupported until requalified.

This is for Firstmate operators who queue a mix of light investigations, coding tasks, and heavier builds on the same machine.
If your workloads are similar or vanilla scheduling already works for you, skip it.
The overlay schedules workers locally and doesn't provision remote workers.
Benchmark replays simulate scheduling decisions, not measured speedups.
An [optional bounded delegation route](docs/scheduling.md#bounded-advisory-delegation) sends only explicitly approved excerpts to AGY Neon without starting a worker or replacing a validation gate.

See [staging and workload scheduling](docs/scheduling.md) for compatibility, operator controls, isolated verification, and rollback.

## Copy-paste prompt for your agent

```text
Evaluate firstmate-overlay for my Firstmate setup without changing anything live.
Inspect https://github.com/keethburu/firstmate-overlay and read docs/scheduling.md.
Identify my Firstmate revision, check the documented prerequisites and backend
requirements, and verify the revision against the overlay's pinned fingerprints.
Stop and report any mismatch; don't force the patch or change the fingerprints.

Stage the overlay and a --vanilla export of the same revision in separate new
scratch directories. Run the documented isolated verification checks with
synthetic inputs only. Don't copy live state or start services or workers.

Report the revisions, compatibility verdict, and check results. Outline an
attended cutover and a rollback to vanilla that preserves the original state
and uses only one runtime root at a time. Stop before any live change: don't
install, enable, or switch anything without separate approval.
```
