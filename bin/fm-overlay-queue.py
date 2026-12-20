#!/usr/bin/env python3
"""Run one bounded backfill pass under a digest-bound away authorization."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BIN = Path(__file__).resolve().parent
HOME = Path(os.environ.get("FM_HOME") or os.environ.get("FM_ROOT_OVERRIDE") or BIN.parent)
STATE, CONFIG, DATA, PROJECTS = (
    Path(os.environ.get(f"FM_{name.upper()}_OVERRIDE") or HOME / name)
    for name in ("state", "config", "data", "projects")
)
PLAN = CONFIG / "overlay-queue.json"
AWAY = STATE / ".afk-contract"
JOURNAL = STATE / ".overlay-queue.json"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
CLASSES = ("light", "coding", "heavy")
BACKENDS = ("tmux", "herdr")
PRIVACY_SCOPES = ("public-only", "approved-private")
OVERFLOW_CMD = "fm-hetzner-overflow.sh"
RETRY = (60, 300, 900)
MAX_BYPASSES = 2


class Refusal(Exception):
    pass


def exists(path):
    return path.exists() or path.is_symlink()


def read(path, limit=1 << 20):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise Refusal("expected a regular file")
        data = f.read(limit + 1)
        if len(data) > limit:
            raise Refusal("input exceeds queue size limit")
        return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def load_plan():
    raw = read(PLAN)
    plan = json.loads(raw)
    required = {"version", "backend", "away_sha256", "tasks"}
    if (not isinstance(plan, dict) or not required.issubset(plan)
            or not set(plan).issubset(required | {"overflow"})
            or type(plan["version"]) is not int or plan["version"] != 1 or plan["backend"] not in BACKENDS
            or not matches(SHA, plan["away_sha256"]) or not isinstance(plan["tasks"], list)
            or len(plan["tasks"]) > 32):
        raise Refusal("invalid overlay queue plan")
    if "overflow" in plan:
        overflow = plan["overflow"]
        if (not isinstance(overflow, dict)
                or set(overflow) != {"provider", "max_cost_eur", "max_minutes", "privacy_scope", "require_verified_cleanup"}
                or overflow["provider"] != "hetzner"
                or type(overflow["max_cost_eur"]) not in (int, float)
                or not math.isfinite(overflow["max_cost_eur"]) or not (0 < overflow["max_cost_eur"] <= 100)
                or type(overflow["max_minutes"]) is not int or not (1 <= overflow["max_minutes"] <= 240)
                or overflow["privacy_scope"] not in PRIVACY_SCOPES
                or overflow["require_verified_cleanup"] is not True):
            raise Refusal("invalid overflow guard policy in overlay queue plan")
    ids = set()
    for row in plan["tasks"]:
        if (not isinstance(row, dict) or set(row) != {"id", "repo", "kind", "class", "brief_sha256", "overflow"}
                or not matches(NAME, row["id"]) or not matches(NAME, row["repo"]) or row["id"] in ids
                or row["kind"] not in ("scout", "ship") or row["class"] not in CLASSES
                or not matches(SHA, row["brief_sha256"]) or type(row["overflow"]) is not bool
                or (row["overflow"] and row["class"] != "heavy")):
            raise Refusal("invalid or duplicate task in overlay queue plan")
        ids.add(row["id"])
    return plan, digest(raw)


def call(name, *args, timeout=8, extra=None):
    env = dict(os.environ, FM_HOME=str(HOME), FM_STATE_OVERRIDE=str(STATE), FM_CONFIG_OVERRIDE=str(CONFIG),
               FM_DATA_OVERRIDE=str(DATA), FM_PROJECTS_OVERRIDE=str(PROJECTS))
    env.pop("FM_OVERLAY_PLAN", None)
    if extra:
        env.update(extra)
    try:
        return subprocess.run([BIN / name, *args], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout,
                              errors="replace", check=False)
    except subprocess.TimeoutExpired as exc:
        raise Refusal(f"{name} did not respond; recheck after it recovers") from exc


def away_matches(plan):
    if not exists(AWAY):
        return False
    return (digest(read(AWAY)) == plan["away_sha256"]
            and call("fm-afk-contract.sh", "mode").stdout.strip() == "away"
            and call("fm-afk-contract.sh", "validate").returncode == 0)


def ready_set(text=None):
    if text is None:
        result = call("fm-progress-sweep.sh", "--queue-ready")
        if result.returncode:
            raise Refusal("cannot read ready backlog rows")
        text = result.stdout
    return {tuple(line.split("\t")[:3]) for line in text.splitlines() if line}


def key(row):
    return row["id"], row["kind"], row["repo"]


def brief(row):
    return DATA / row["id"] / "brief.md"


def approved_bytes(row, path):
    if path != brief(row) or path.parent.is_symlink():
        return None
    try:
        raw = read(path)
        return raw if b"\0" not in raw and digest(raw) == row["brief_sha256"] else None
    except FileNotFoundError:
        return None


def check_binding(plan, epoch, task, project, kind, path, workload=None, for_launch=False):
    active = away_matches(plan)
    row = next((r for r in plan["tasks"] if key(r) == (task, kind, project)), None) if active else None
    raw = approved_bytes(row, Path(path)) if row else None
    selected = row["class"] if raw is not None else "unknown"
    expected = os.environ.get("FM_OVERLAY_PLAN")
    if expected is not None:
        if expected != epoch or not active or selected == "unknown":
            raise Refusal("queued authorization changed; refresh the plan")
    if workload is not None and workload != selected:
        raise Refusal("workload authorization changed during admission")
    if for_launch and (expected is None or row is None or key(row) not in ready_set()):
        raise Refusal("task is no longer an authorized ready row")
    return selected, raw


def overflow_args(policy):
    return [
        "--provider", policy["provider"],
        "--max-cost-eur", str(policy["max_cost_eur"]),
        "--max-minutes", str(policy["max_minutes"]),
        "--privacy-scope", policy["privacy_scope"],
        "--require-verified-cleanup",
    ]


def overflow_guards_ready(plan):
    policy = plan.get("overflow")
    if not policy:
        return False
    adapter = BIN / OVERFLOW_CMD
    if not exists(adapter) or not os.access(adapter, os.X_OK):
        return False
    try:
        result = call(OVERFLOW_CMD, "--check-guards", *overflow_args(policy), timeout=8)
    except (Refusal, OSError):
        return False
    if result.returncode != 0:
        return False
    try:
        attestation = json.loads(result.stdout)
    except ValueError:
        return False
    return (isinstance(attestation, dict)
            and attestation.get("provider") == policy["provider"]
            and all(attestation.get(k) is True
                    for k in ("cost_cap", "privacy", "authorization", "expiry", "verified_cleanup")))


def capacity(workload):
    result = call("fm-capacity.sh", "--spawn-gate", workload, timeout=5)
    if result.returncode == 0:
        return "fits"
    if result.returncode == 75:
        for line in result.stderr.splitlines():
            if re.fullmatch(r"overlay-lane:[a-z,-]+", line):
                return line.split(":", 1)[1]
    return "capacity-unverified"


def observations(plan, ready):
    if (read(CONFIG / "lane-capacity").splitlines()[:1] != [b"auto"]
            or call("fm-capacity.sh", "--spawn-gate-enabled").returncode):
        raise Refusal("enable auto lane-capacity and admit-spawns before backfilling")
    probes = {}
    overflow_ready = None
    queue = []
    count = call("fm-afk-contract.sh", "live-workers")
    cap = call("fm-afk-contract.sh", "field", "spend_max_concurrent_workers")
    if any(r.returncode or not r.stdout.strip().isdigit() for r in (count, cap)) or int(cap.stdout) <= 0:
        raise Refusal("cannot verify the away spend cap")
    for row in plan["tasks"]:
        task = row["id"]
        if (key(row) not in ready or exists(STATE / f"{task}.meta")
                or exists(STATE / f"{task}.backlog-close") or exists(STATE / f"{task}.overflow-handoff")):
            continue
        cls = row["class"]
        if approved_bytes(row, brief(row)) is None:
            reason = "brief-changed"
        elif int(count.stdout) >= int(cap.stdout):
            reason = "away-spend-cap"
        else:
            if cls not in probes:
                probes[cls] = capacity(cls)
            reason = probes[cls]
        if row["overflow"] and reason in ("memory", "cpu", "disk"):
            if overflow_ready is None:
                overflow_ready = overflow_guards_ready(plan)
            reason = "overflow" if overflow_ready else f"overflow-guard-unavailable:{reason}"
        queue.append((row, reason))
    return queue


def load_journal(epoch):
    if not exists(JOURNAL):
        return {}
    previous = json.loads(read(JOURNAL))
    if not isinstance(previous, dict) or not isinstance(previous.get("tasks"), dict):
        raise Refusal("unreadable retry journal; reconcile before retrying")
    return previous["tasks"] if previous.get("plan") == epoch else {}


def save(epoch, prior):
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, prefix=".overlay-queue.", delete=False) as out:
        target = Path(out.name)
        try:
            json.dump({"plan": epoch, "tasks": prior}, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(target, JOURNAL)
        finally:
            target.unlink(missing_ok=True)


def revision():
    # Don't key retries on timestamps or raw probe jitter. Opens/closures of
    # the live fit verdict are tracked separately from task occupancy changes.
    fields = [os.fsencode(os.environ.get("FM_BACKEND", ""))]
    for path in sorted(STATE.glob("*.meta")):
        try:
            raw = read(path)
        except FileNotFoundError:
            continue
        fields.append(os.fsencode(path.name))
        fields.extend(line for line in raw.splitlines() if line.startswith(
            (b"spawn_gen=", b"pr=", b"saved_inactive_at=")))
        park = path.with_suffix(".review-park")
        if exists(park):
            try:
                fields.extend(line for line in read(park).splitlines() if line.startswith((b"spawn_gen=", b"pending=")))
            except FileNotFoundError:
                pass
    for path in sorted(STATE.glob("*.overflow-handoff")):
        fields.append(os.fsencode(path.name))
    for name in ("backend", "project-capacity"):
        if exists(CONFIG / name):
            fields.extend((name.encode(), read(CONFIG / name)))
    return digest(b"\0".join(fields))


def actionable(reason, record, current, now):
    return (reason != record.get("observed") or current != record.get("revision")
            or (reason in ("fits", "overflow") and record.get("tries", 0) <= len(RETRY) and now >= record.get("next", 0)))


def save_overflow_receipt(task, receipt):
    target_path = STATE / f"{task}.overflow-handoff"
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, prefix=".overlay-overflow.", delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(receipt, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, target_path)
        finally:
            tmp.unlink(missing_ok=True)


def overflow_handoff(row, plan, epoch):
    task = row["id"]
    policy = plan.get("overflow")
    if not policy or not row["overflow"] or row["class"] != "heavy":
        return "overflow-guard-unavailable:policy"
    project = PROJECTS / row["repo"]
    if not project.is_dir() or project.is_symlink():
        return "missing-project"
    receipt_path = STATE / f"{task}.overflow-handoff"
    if exists(STATE / f"{task}.meta") or exists(STATE / f"{task}.backlog-close") or exists(receipt_path):
        return "overflow-already-recorded"
    if call("fm-lease.sh", "claim", task).returncode:
        return "lease-busy"
    if (load_plan()[1] != epoch or not away_matches(plan)
            or approved_bytes(row, brief(row)) is None or key(row) not in ready_set()):
        return "authorization-changed"
    if not overflow_guards_ready(plan):
        return "overflow-guard-unavailable:recheck"
    result = call(
        OVERFLOW_CMD, "--handoff", task, str(project), str(brief(row)),
        *overflow_args(policy), timeout=30, extra={"FM_OVERLAY_PLAN": epoch},
    )
    if result.returncode == 0:
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            payload = None
        job_id = payload.get("job_id") if isinstance(payload, dict) else None
        if (isinstance(payload, dict) and payload.get("status") == "handed-off"
                and payload.get("provider") == policy["provider"]
                and isinstance(job_id, str) and matches(NAME, job_id)):
            save_overflow_receipt(task, {
                "task": task,
                "plan": epoch,
                "provider": policy["provider"],
                "job_id": job_id,
                "max_cost_eur": policy["max_cost_eur"],
                "max_minutes": policy["max_minutes"],
                "privacy_scope": policy["privacy_scope"],
                "require_verified_cleanup": True,
            })
            return "overflow-handed-off"
        return "overflow-ownership-needs-reconciliation"
    if exists(receipt_path):
        return "overflow-ownership-needs-reconciliation"
    if result.returncode == 75:
        for line in result.stderr.splitlines():
            if re.fullmatch(r"overflow-refused:[a-z0-9-]+", line):
                return line
        return "overflow-refused:guard-deferred"
    return f"overflow-refused:{result.returncode}:inspect-overflow-handoff"


def spawn(row, epoch):
    task = row["id"]
    project = PROJECTS / row["repo"]
    if not project.is_dir() or project.is_symlink():
        return "missing-project"
    if call("fm-lease.sh", "claim", task).returncode:
        return "lease-busy"
    if call("fm-dispatch-resolve.sh", brief(row), "--project", row["repo"], timeout=30).returncode:
        return "route-unavailable"
    resolution = json.loads(read(brief(row).with_name("dispatch-resolution.json")))
    profile = resolution.get("profile") if isinstance(resolution, dict) else None
    if not isinstance(profile, dict) or resolution.get("task") != task or resolution.get("status") != "clear":
        return "route-not-clear"
    # The plan authorizes the effective runtime; it never overrides selection.
    args = [task, project]
    args += ["--scout"] if row["kind"] == "scout" else ["--mode", "no-mistakes", "--yolo", "off"]
    for field in ("harness", "model", "effort", "account", "hermes_profile"):
        value = profile.get(field)
        if value is not None:
            if not isinstance(value, str) or not value.isprintable() or not value or value.startswith("-"):
                return "invalid-profile"
            args += ["--" + field.replace("_", "-"), value]
    if "--harness" not in args:
        return "invalid-profile"
    # Don't kill a launch mid-transaction. The normal spawn owns compensation,
    # endpoint/slot rollback, and publication under the existing locks.
    result = call("fm-spawn.sh", *args, timeout=None, extra={"FM_OVERLAY_PLAN": epoch})
    if result.returncode == 0 and exists(STATE / f"{task}.meta"):
        return "started"
    if exists(STATE / f"{task}.meta"):
        return "ownership-needs-reconciliation"
    if result.returncode == 75:
        return "guard-deferred:recheck-project-lane-or-spawn-lock"
    if "overlay queue: configured runtime does not match the authorized queue backend" in result.stderr.splitlines():
        return "backend-mismatch:review-plan-and-configured-runtime"
    return f"spawn-refused:{result.returncode}:inspect-guarded-spawn"


def run(plan, epoch):
    if os.environ.get("FM_SUPERVISION_ACTOR") != "branch":
        raise Refusal("automatic queue passes require the existing supervision branch actor")
    lock = STATE / ".overlay-queue.lock"
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "r+") as held:
        if not stat.S_ISREG(os.fstat(held.fileno()).st_mode):
            raise Refusal("invalid overlay queue lock")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("queue: another pass is active")
            return
        prior = load_journal(epoch)
        considered = set()
        starts = 0
        while starts < 2 and len(considered) < 8:
            if load_plan()[1] != epoch or not away_matches(plan):
                raise Refusal("away authorization changed during queue pass")
            queue = observations(plan, ready_set())
            keep = {r["id"] for r, _ in queue}
            prior = {k: v for k, v in prior.items() if k in keep}
            # Age by successful bypasses, not by failed attempts or wall time.
            skipped = []
            attempted = False
            current = revision()
            for row, reason in queue:
                task = row["id"]
                rec = prior.setdefault(task, {})
                if rec.get("observed") != reason or rec.get("revision") != current:
                    rec.update(observed=reason, revision=current, tries=0, next=0)
                    if reason not in ("fits", "overflow"):
                        print(f"{task}: deferred:{reason}")
                if reason not in ("fits", "overflow"):
                    if reason in ("memory", "cpu", "disk") or reason.startswith("overflow-guard-unavailable:"):
                        if rec.get("bypasses", 0) >= MAX_BYPASSES:
                            print(f"{task}: reserved next fit; refit or explicitly reorder the plan if it cannot fit")
                            break
                        skipped.append(rec)
                    continue
                if task in considered or not actionable(reason, rec, current, time.time()):
                    continue
                considered.add(task)
                attempted = True
                # Record the attempt before side effects so an interrupted turn
                # doesn't hammer an unchanged refusal on re-entry.
                tries = rec["tries"] + 1
                rec.update(tries=tries, next=int(time.time()) + RETRY[min(tries - 1, len(RETRY) - 1)])
                save(epoch, prior)
                try:
                    outcome = spawn(row, epoch) if reason == "fits" else overflow_handoff(row, plan, epoch)
                except (Refusal, ValueError, OSError):
                    outcome = "attempt-unverified:reconcile-before-retry"
                print(f"{task}: {outcome}")
                if outcome in ("started", "overflow-handed-off"):
                    starts += 1
                    for missed in skipped:
                        missed["bypasses"] = missed.get("bypasses", 0) + 1
                    prior.pop(task, None)
                elif tries > len(RETRY):
                    print(f"{task}: retry budget exhausted; reconcile ownership or correct the plan")
                break  # Re-read ready and capacity between actual attempts.
            save(epoch, prior)
            if not attempted:
                break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run")
    backend = commands.add_parser("backend")
    backend.add_argument("resolved")
    wake = commands.add_parser("wake")
    wake.add_argument("productive", choices=("0", "1"))
    for name in ("class", "render", "check"):
        sub = commands.add_parser(name)
        for field in ("task", "project", "kind", "brief"):
            sub.add_argument(field)
        if name != "class":
            sub.add_argument("workload", choices=CLASSES)
    args = parser.parse_args()
    if args.command in ("wake", "run") and not exists(PLAN):
        return 3
    plan, epoch = load_plan()
    if args.command == "backend":
        if os.environ.get("FM_OVERLAY_PLAN") != epoch or not away_matches(plan):
            raise Refusal("queued authorization changed; refresh the plan")
        if args.resolved != plan["backend"]:
            raise Refusal("configured runtime does not match the authorized queue backend")
        return 0
    if args.command in ("class", "render", "check"):
        workload, raw = check_binding(plan, epoch, args.task, args.project, args.kind, args.brief,
                                      getattr(args, "workload", None), args.command == "check")
        if args.command == "class":
            print(workload)
        elif args.command == "render":
            sys.stdout.buffer.write(raw)
        return 0
    if not away_matches(plan):
        return 3
    if args.command == "run":
        run(plan, epoch)
    else:
        previous = load_journal(epoch)
        queue = observations(plan, ready_set(sys.stdin.read()))
        now = time.time()
        if not queue:
            return 0
        current = revision()
        for row, reason in queue:
            rec = previous.get(row["id"], {})
            if actionable(reason, rec, current, now):
                label = "overlay-queue-zero-progress" if args.productive == "0" else "overlay-queue-recheck"
                print(f"orphan\tfleet\t{label}")
                break
            if rec.get("bypasses", 0) >= MAX_BYPASSES and reason.startswith(("memory", "cpu", "disk", "overflow-")):
                break
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refusal as err:
        print(f"overlay queue: {err}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, TypeError, KeyError) as err:
        print(f"overlay queue: input or state unavailable ({type(err).__name__})", file=sys.stderr)
        sys.exit(1)
