#!/usr/bin/env python3
"""Replay idle-period capacity snapshots to compare vanilla pooled admission against the overlay.

Outputs simulated admission, backfill, and guarded overflow decisions. Replay results
are simulations over recorded or synthetic snapshots, never measured wall-clock savings.
"""

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = ROOT / "benchmarks/fixtures/synthetic-idle-periods.json"
FLOORS = {
    "light": {"mem_gb": 1.0, "cpu_cores": 0.5, "disk_gb": 1.0},
    "coding": {"mem_gb": 4.0, "cpu_cores": 1.0, "disk_gb": 3.0},
    "heavy": {"mem_gb": 12.0, "cpu_cores": 3.0, "disk_gb": 6.0},
}
MAX_STARTS_PER_PASS = 2
MAX_BYPASSES = 2
REPLAY_UNKNOWNS = [
    "actual task runtime duration and completion time",
    "post-startup peak memory, CPU, or disk variance",
    "transient host memory-pressure (PSI) bursts during execution",
    "external overflow provider latency, queue time, and actual billed cost",
    "whether historical queued tasks had operator authorization and brief digests",
]


def p90(values):
    ordered = sorted(values)
    idx = min(len(ordered) - 1, math.ceil(0.9 * len(ordered)) - 1)
    return ordered[idx]


def pooled_estimate(history):
    hm = [row["peak_mem_gb"] for row in history if row.get("peak_mem_gb") is not None]
    hc = [row["mean_cpu_cores"] for row in history if row.get("mean_cpu_cores") is not None]
    hd = [row["disk_gb"] for row in history if row.get("disk_gb") is not None]
    return {
        "mem_gb": max(p90(hm), 1.0) if len(hm) >= 5 else 4.0,
        "cpu_cores": max(p90(hc), 0.25) if len(hc) >= 5 else 1.0,
        "disk_gb": max(p90(hd), 0.5) if len(hd) >= 5 else 3.0,
    }


def overlay_costs(history):
    pooled = pooled_estimate(history)
    typed = {}
    for cls, floor in FLOORS.items():
        samples = [row for row in history if row.get("class") == cls]
        hm = [row["peak_mem_gb"] for row in samples if row.get("peak_mem_gb") is not None]
        hc = [row["mean_cpu_cores"] for row in samples if row.get("mean_cpu_cores") is not None]
        hd = [row["disk_gb"] for row in samples if row.get("disk_gb") is not None]
        typed[cls] = {
            "mem_gb": max(floor["mem_gb"], p90(hm)) if len(hm) >= 5 else floor["mem_gb"],
            "cpu_cores": max(floor["cpu_cores"], p90(hc)) if len(hc) >= 5 else floor["cpu_cores"],
            "disk_gb": max(floor["disk_gb"], p90(hd)) if len(hd) >= 5 else floor["disk_gb"],
        }
    all_costs = [pooled, *typed.values()]
    unknown = {
        "mem_gb": max(c["mem_gb"] for c in all_costs),
        "cpu_cores": max(c["cpu_cores"] for c in all_costs),
        "disk_gb": max(c["disk_gb"] for c in all_costs),
    }
    return pooled, typed, unknown


def admit_reason(host, cost, reservations, overlay):
    if host.get("reserve_flag"):
        return "reserve"
    if host.get("memory_pressure_closed"):
        return "memory-pressure"
    avail = host.get("mem_avail_gb")
    total = host.get("mem_total_gb")
    cores = host.get("cpu_cores")
    cpu_load = host.get("cpu_load")
    disk_free = host.get("disk_free_gb")
    max_lanes = host.get("max_lanes")
    machine_lanes = host.get("machine_lanes", 0)

    min_avail = host.get("min_avail_gb")
    if min_avail is None:
        min_avail = max(total * 0.10, 2.0) if total is not None else 2.0
    min_disk = host.get("min_disk_gb", 10.0)

    res_mem = sum(r["mem_gb"] for r in reservations)
    res_cpu = sum(r["cpu_cores"] for r in reservations)
    res_disk = sum(r["disk_gb"] for r in reservations)

    mem_open = None if avail is None else math.floor((avail - min_avail - res_mem) / cost["mem_gb"])
    cpu_open = (None if cores is None or cpu_load is None
                else math.floor((cores * 0.85 - cpu_load - res_cpu) / cost["cpu_cores"]))
    disk_open = None if disk_free is None else math.floor((disk_free - min_disk - res_disk) / cost["disk_gb"])
    ceil_open = None if max_lanes is None else max_lanes - machine_lanes

    if overlay and (mem_open is None or cpu_open is None or disk_open is None):
        return "unmeasurable"

    by = {"memory": mem_open, "cpu": cpu_open, "disk": disk_open, "ceiling": ceil_open}
    if avail is not None:
        present = [(k, v) for k, v in by.items() if v is not None]
        binding = min(present, key=lambda item: item[1]) if present else None
    elif ceil_open is not None and not overlay:
        binding = ("ceiling", ceil_open)
    else:
        binding = None

    if binding is None:
        return "unmeasurable"
    return "fits" if binding[1] >= 1 else binding[0]


def simulate_baseline(period):
    host = dict(period["host"])
    pooled = pooled_estimate(period.get("history", []))
    reservations = [pooled for _ in period.get("young_lanes", [])]
    live = host.get("live_workers", 0)
    spend_cap = host.get("spend_max_concurrent_workers")

    started = []
    deferred = []
    for row in period.get("queue", []):
        if len(started) >= MAX_STARTS_PER_PASS:
            break
        if spend_cap is not None and live >= spend_cap:
            deferred.append({"id": row["id"], "reason": "away-spend-cap"})
            continue
        reason = admit_reason(host, pooled, reservations, overlay=False)
        if reason == "fits":
            started.append(row["id"])
            reservations.append(pooled)
            host["machine_lanes"] = host.get("machine_lanes", 0) + 1
            live += 1
        else:
            deferred.append({"id": row["id"], "reason": reason})
    return {
        "local_starts": started,
        "overflow_handoffs": [],
        "deferred": deferred,
        "zero_progress": len(started) == 0 and len(period.get("queue", [])) > 0,
    }


def simulate_overlay(period):
    host = dict(period["host"])
    _, typed, unknown = overlay_costs(period.get("history", []))

    def cost_for(cls):
        return typed.get(cls, unknown)

    reservations = [cost_for(cls) for cls in period.get("young_lanes", [])]
    live = host.get("live_workers", 0)
    spend_cap = host.get("spend_max_concurrent_workers")
    guard_ready = bool(period.get("overflow_guard_ready", False))

    started = []
    overflowed = []
    deferred = []
    bypasses = {}
    remaining = list(period.get("queue", []))

    while len(started) + len(overflowed) < MAX_STARTS_PER_PASS:
        progressed = False
        skipped = []
        pass_deferred = []
        for idx, row in enumerate(remaining):
            task = row["id"]
            cls = row.get("class", "unknown")
            if spend_cap is not None and live >= spend_cap:
                reason = "away-spend-cap"
            else:
                reason = admit_reason(host, cost_for(cls), reservations, overlay=True)
            if row.get("overflow") and cls == "heavy" and reason in ("memory", "cpu", "disk"):
                reason = "overflow" if guard_ready else f"overflow-guard-unavailable:{reason}"

            if reason == "fits":
                started.append({"id": task, "class": cls})
                reservations.append(cost_for(cls))
                host["machine_lanes"] = host.get("machine_lanes", 0) + 1
                live += 1
                for missed in skipped:
                    bypasses[missed] = bypasses.get(missed, 0) + 1
                remaining.pop(idx)
                progressed = True
                break
            if reason == "overflow":
                overflowed.append({"id": task, "class": cls})
                live += 1
                for missed in skipped:
                    bypasses[missed] = bypasses.get(missed, 0) + 1
                remaining.pop(idx)
                progressed = True
                break

            pass_deferred.append({"id": task, "class": cls, "reason": reason})
            if reason in ("memory", "cpu", "disk") or reason.startswith("overflow-guard-unavailable:"):
                if bypasses.get(task, 0) >= MAX_BYPASSES:
                    pass_deferred[-1]["reserved_next_fit"] = True
                    break
                skipped.append(task)
        if not progressed:
            deferred = pass_deferred
            break
    else:
        for row in remaining:
            task = row["id"]
            cls = row.get("class", "unknown")
            reason = ("away-spend-cap" if spend_cap is not None and live >= spend_cap
                      else admit_reason(host, cost_for(cls), reservations, overlay=True))
            if row.get("overflow") and cls == "heavy" and reason in ("memory", "cpu", "disk"):
                reason = "overflow" if guard_ready else f"overflow-guard-unavailable:{reason}"
            entry = {"id": task, "class": cls, "reason": reason}
            if bypasses.get(task, 0) >= MAX_BYPASSES and (
                    reason in ("memory", "cpu", "disk") or reason.startswith("overflow-guard-unavailable:")):
                entry["reserved_next_fit"] = True
            deferred.append(entry)

    total_progressed = len(started) + len(overflowed)
    return {
        "local_starts": started,
        "overflow_handoffs": overflowed,
        "deferred": deferred,
        "zero_progress": total_progressed == 0 and len(period.get("queue", [])) > 0,
    }


def replay(dataset, evidence_kind_override=None):
    if dataset.get("schema") != "fm-overlay-benchmark.v1" or not isinstance(dataset.get("periods"), list):
        raise ValueError("expected schema fm-overlay-benchmark.v1 with a periods list")
    evidence_kind = evidence_kind_override or dataset.get("evidence_kind") or "unclassified-replay"
    results = []
    for period in dataset["periods"]:
        base = simulate_baseline(period)
        cand = simulate_overlay(period)
        results.append({
            "id": period["id"],
            "description": period.get("description", ""),
            "baseline": base,
            "overlay": cand,
            "simulated_recovered_from_zero_progress": base["zero_progress"] and not cand["zero_progress"],
        })

    summary = {
        "total_periods": len(results),
        "baseline_zero_progress_periods": sum(1 for r in results if r["baseline"]["zero_progress"]),
        "overlay_zero_progress_periods": sum(1 for r in results if r["overlay"]["zero_progress"]),
        "simulated_recovered_periods": sum(1 for r in results if r["simulated_recovered_from_zero_progress"]),
        "simulated_local_starts_baseline": sum(len(r["baseline"]["local_starts"]) for r in results),
        "simulated_local_starts_overlay": sum(len(r["overlay"]["local_starts"]) for r in results),
        "simulated_overflow_handoffs_overlay": sum(len(r["overlay"]["overflow_handoffs"]) for r in results),
        "safety_refusals_preserved": sum(
            1 for r in results
            if r["baseline"]["zero_progress"] and r["overlay"]["zero_progress"]
            and any(d["reason"] in ("reserve", "memory-pressure", "away-spend-cap", "unmeasurable")
                    for d in r["overlay"]["deferred"])
        ),
        "overflow_guard_deferrals": sum(
            1 for r in results for d in r["overlay"]["deferred"]
            if d["reason"].startswith("overflow-guard-unavailable:")
        ),
    }
    return {
        "schema": "fm-overlay-benchmark-report.v1",
        "evidence_kind": evidence_kind,
        "measurement_status": "simulated-replay-not-measured-savings",
        "unknowns": REPLAY_UNKNOWNS,
        "summary": summary,
        "periods": results,
    }


def format_text(report):
    s = report["summary"]
    lines = [
        f"Benchmark replay ({report['evidence_kind']} | {report['measurement_status']})",
        f"Periods: {s['total_periods']} total; baseline zero-progress: {s['baseline_zero_progress_periods']}; "
        f"overlay zero-progress: {s['overlay_zero_progress_periods']}; "
        f"simulated recovered: {s['simulated_recovered_periods']}.",
        f"Simulated starts: baseline local={s['simulated_local_starts_baseline']}, "
        f"overlay local={s['simulated_local_starts_overlay']}, "
        f"overlay guarded overflow={s['simulated_overflow_handoffs_overlay']}.",
        f"Safety preserved: {s['safety_refusals_preserved']} blocked periods; "
        f"unguarded overflow deferrals: {s['overflow_guard_deferrals']}.",
        "Periods:",
    ]
    for item in report["periods"]:
        b_cnt = len(item["baseline"]["local_starts"])
        o_loc = len(item["overlay"]["local_starts"])
        o_ovf = len(item["overlay"]["overflow_handoffs"])
        status = "recovered" if item["simulated_recovered_from_zero_progress"] else "unchanged"
        lines.append(f"  - {item['id']}: baseline={b_cnt} local, overlay={o_loc} local + {o_ovf} overflow ({status})")
    lines.append("Unknowns (not measured by replay):")
    for u in report["unknowns"]:
        lines.append(f"  - {u}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", type=Path, default=DEFAULT_FIXTURE,
                        help="path to a fm-overlay-benchmark.v1 JSON file")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--evidence-kind", default=None,
                        help="label for the input source (e.g. synthetic-fixture or private-observation-replay)")
    args = parser.parse_args()
    dataset = json.loads(args.input.read_text())
    report = replay(dataset, evidence_kind_override=args.evidence_kind)
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
