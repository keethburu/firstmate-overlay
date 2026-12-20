#!/usr/bin/env python3
"""Private admission and evidence for the optional agent-delegate v1 command."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BIN = Path(__file__).resolve().parent
HOME = Path(os.environ.get("FM_HOME") or os.environ.get("FM_ROOT_OVERRIDE") or BIN.parent)
STATE, CONFIG, DATA = (Path(os.environ.get(f"FM_{name.upper()}_OVERRIDE") or HOME / name)
                       for name in ("state", "config", "data"))
SETTINGS = CONFIG / "overlay-delegation.json"
MODEL = "gemini-4-neon-low"
OPERATIONS = {"investigate": "investigate", "critique": "critique", "documentation": "investigate", "compare": "compare"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
LIMIT = 128 * 1024
HANDLED = 76  # Not spawned. The supervisor owns review/reconciliation.
TOKEN_FIELDS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
REASONS = {
    "ok": {"ok"},
    "unavailable": {"agy_missing", "agy_unsupported", "auth_unavailable", "containment_unavailable",
                    "containment_unverified", "model_unavailable", "model_unverified", "preflight_timeout"},
    "failed": {"invalid_arguments", "invalid_brief", "tool_denied", "agy_fallback", "agy_failed",
               "model_mismatch", "invalid_output", "timeout", "interrupted"},
}


class Refusal(Exception):
    pass


def exists(path):
    return path.exists() or path.is_symlink()


def read(path, limit=LIMIT, private=False, mode_mask=None):
    mask = (0o077 if private else 0o022) if mode_mask is None else mode_mask
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & mask:
            raise Refusal("unsafe-file")
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise Refusal("oversize-file")
    return raw


def obj(raw):
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError
        return out

    def no_constant(_):
        raise ValueError

    out = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=no_constant)
    if not isinstance(out, dict):
        raise ValueError
    return out


def version_one(value):
    return type(value.get("version")) is int and value["version"] == 1


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def safe_dir(path):
    info = path.lstat()
    if not path.is_absolute() or path != path.resolve() or not stat.S_ISDIR(info.st_mode) or (
            info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise Refusal("unsafe-directory")


def save(path, record):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".delegate-", delete=False) as file:
        try:
            json.dump(record, file, ensure_ascii=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            os.replace(file.name, path)
            # Keep the no-retry marker durable before any external submission.
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(file.name).unlink(missing_ok=True)


def request_paths(task, request):
    if not NAME.fullmatch(task) or (request != "standalone" and not NAME.fullmatch(request)):
        raise Refusal("invalid-id")
    directory = DATA / task
    stem = "delegate-standalone" if request == "standalone" else f"delegate-subtask.{request}"
    return tuple(directory / (stem + ext) for ext in (".approval.json", ".txt", ".result.json"))


def settings():
    if not exists(SETTINGS):
        return None, 75
    safe_dir(CONFIG)
    value = obj(read(SETTINGS, private=True))
    executable = value.get("executable")
    timeout = value.get("timeout_seconds", 75)
    if (not version_one(value) or set(value) - {"version", "executable", "timeout_seconds"}
            or not isinstance(executable, str) or not Path(executable).is_absolute() or "\0" in executable
            or type(timeout) is not int or not 1 <= timeout <= 75):
        raise Refusal("invalid-settings")
    return executable, timeout


def normalized(text):
    return " ".join(text.casefold().split())


def approved_input(approval, source, task, project, request, generation):
    grant = obj(read(approval, private=True))
    parent = approval.parent / "brief.md"
    fields = {"version", "task", "project", "purpose", "intent", "brief_sha256", "input_sha256"}
    if generation is not None:
        fields.update(("spawn_gen", "request"))
    if (not version_one(grant) or set(grant) != fields or grant["task"] != task or grant["project"] != project
            or grant["purpose"] != "advisory-read-only" or grant.get("spawn_gen") != generation
            or (generation is not None and grant["request"] != request)
            or not isinstance(grant["intent"], str) or grant["intent"] not in OPERATIONS):
        raise Refusal("invalid-approval")
    raw = read(source, private=True)
    text = raw.decode("utf-8")
    if (not text.strip() or "\0" in text or sha(raw) != grant["input_sha256"]
            or sha(read(parent, limit=1 << 20)) != grant["brief_sha256"]):
        raise Refusal("approval-input-mismatch")
    never = CONFIG / "dispatch-never-send"
    if exists(never):
        try:
            patterns = read(never).decode("utf-8").splitlines()
        except (OSError, ValueError, Refusal):
            raise Refusal("privacy-unverified") from None
        payload = normalized(text)
        if any(pattern and not pattern.startswith("#") and pattern in payload
               for pattern in map(normalized, patterns)):
            raise Refusal("privacy-denied")
    return grant["intent"], raw


def integer(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def usage_of(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError
    usage = {key: value[key] for key in TOKEN_FIELDS if key in value and integer(value[key])}
    buckets = value.get("account_quota")
    if isinstance(buckets, list):
        meters = []
        for bucket in buckets[:8]:
            if not isinstance(bucket, dict):
                continue
            fraction, amount = bucket.get("remaining_fraction"), bucket.get("remaining_amount")
            meter = {}
            if type(fraction) in (float, int) and 0 <= fraction <= 1:
                meter["remaining_fraction"] = fraction
            if integer(amount):
                meter["remaining_amount"] = amount
            if meter:
                meters.append(meter)
        if meters:
            usage["account_quota"] = meters
    return usage or None


def verdict(status, reason, elapsed=None, model=None, result="", usage=None):
    return dict(status=status, reason=reason, elapsed_ms=elapsed, model=model, result=result, usage=usage)


def validate(raw, code, check):
    wire = obj(raw)
    status, reason, answer = (wire[k] for k in ("status", "reason", "result"))
    if (not version_one(wire) or wire["model"] != MODEL or status not in REASONS or reason not in REASONS[status]
            or (status == "ok") != (code == 0) or not integer(wire["elapsed_ms"]) or not isinstance(answer, str)
            or "\0" in answer or len(answer.encode("utf-8")) > 32 * 1024
            or (not check and status == "ok" and not answer.strip())
            or ((check or status != "ok") and answer != "")):
        raise ValueError
    return verdict(status, reason, wire["elapsed_ms"], MODEL, answer, usage_of(wire["usage"]))


def invoke(executable, timeout, directory, operation, raw=None):
    if executable is None:
        return False, verdict("unavailable", "delegate_not_configured")
    started = time.monotonic()
    env = {"PATH": os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p)),
           "AGENT_DELEGATE_AUTH_FILE": os.environ.get("AGENT_DELEGATE_AUTH_FILE", ""),
           "FM_BOUNDED_DELEGATION_CHILD": "1"}
    argv = [executable, operation, "--timeout", str(timeout)]
    with tempfile.TemporaryDirectory(prefix=".delegate-", dir=directory) as temp:
        if raw is not None:
            path = Path(temp) / "brief.txt"
            path.write_bytes(raw)  # 0600 under the private directory (main sets umask).
            argv += ["--brief", str(path)]
        try:
            proc = subprocess.Popen(argv, cwd=temp, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return False, verdict("unavailable", "delegate_not_executable")
        with proc:
            try:
                deadline = started + timeout + 3  # Toolkit owns the tighter turn deadline.
                reply = bytearray()
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while selector.select(max(0, deadline - time.monotonic())):
                        if time.monotonic() >= deadline:
                            break
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
                            if code < 0:
                                return True, verdict("failed", "delegate_interrupted", int((time.monotonic() - started) * 1000))
                            return True, validate(reply, code, operation == "check")
                        reply.extend(chunk)
                        if len(reply) > 256 * 1024:
                            raise ValueError
                raise subprocess.TimeoutExpired(argv, timeout)
            except subprocess.TimeoutExpired:
                reason = "delegate_deadline"
            except KeyboardInterrupt:
                reason = "delegate_interrupted"
            except (ValueError, KeyError, TypeError, RecursionError, OSError):
                reason = "delegate_contract_mismatch"
            finally:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            return True, verdict("failed", reason, int((time.monotonic() - started) * 1000))


def run(task, project, request, generation):
    approval, source, record = request_paths(task, request)
    safe_dir(STATE)
    safe_dir(DATA)
    safe_dir(record.parent)
    with os.fdopen(os.open(STATE / ".overlay-delegate.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600), "r+") as held:
        info = os.fstat(held.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refusal("unsafe-lock")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("delegation-busy") from None
        if exists(record):
            return handoff(record)
        intent, raw = approved_input(approval, source, task, project, request, generation)
        executable, timeout = settings()
        observation = dict(version=1, eligible=True, invoked=None, turn_started=None, impact="unknown",
                           intent=intent, scope="standalone" if generation is None else "subtask",
                           **verdict("pending", "outcome_unverified"))
        save(record, observation)
        invoked, result = invoke(executable, timeout, record.parent, OPERATIONS[intent], raw)
        observation.update(result, invoked=invoked,
                           turn_started=True if result["status"] == "ok" else
                           False if not invoked or result["status"] == "unavailable" or
                           result["reason"] in ("invalid_arguments", "invalid_brief") else None)
        save(record, observation)
        return handoff(record, result["reason"])


def handoff(record, reason="existing-delegation-record"):
    print(f"overlay delegation: {reason}; no worker started or substituted; review untrusted evidence at {record}", file=sys.stderr)
    return HANDLED


def verify_clear_dispatch(task, project):
    if not exists(CONFIG / "crew-dispatch.json"):
        raise Refusal("ordinary-dispatch-not-clear")
    directory = DATA / task
    safe_dir(DATA)
    safe_dir(directory)
    resolution_path = directory / "dispatch-resolution.json"
    if not exists(resolution_path):
        raise Refusal("ordinary-dispatch-not-clear")
    try:
        resolution = obj(read(resolution_path, mode_mask=0o002))
    except (OSError, ValueError, Refusal):
        raise Refusal("ordinary-dispatch-not-clear") from None
    profile = resolution.get("profile")
    if (resolution.get("task") != task or resolution.get("status") != "clear"
            or not isinstance(profile, dict)):
        raise Refusal("ordinary-dispatch-not-clear")
    if "project" in resolution and resolution["project"] is not None and resolution["project"] != project:
        raise Refusal("ordinary-dispatch-not-clear")
    if "brief_sha256" in resolution and resolution["brief_sha256"] is not None:
        try:
            brief_sha = sha(read(directory / "brief.md", limit=1 << 20))
        except (OSError, Refusal):
            raise Refusal("ordinary-dispatch-not-clear") from None
        if resolution["brief_sha256"] != brief_sha:
            raise Refusal("ordinary-dispatch-not-clear")
    expected = {}
    for field in ("harness", "model", "effort", "account", "hermes_profile"):
        value = profile.get(field)
        if value is not None:
            if not isinstance(value, str) or not value or not value.isprintable() or value.startswith("-"):
                raise Refusal("ordinary-dispatch-not-clear")
            expected[field] = value
    if "harness" not in expected:
        raise Refusal("ordinary-dispatch-not-clear")
    cli_harness = os.environ.get("FM_OVERLAY_CLI_HARNESS", "")
    effective_harness = os.environ.get("FM_OVERLAY_EFFECTIVE_HARNESS", "")
    if (cli_harness or effective_harness) != expected["harness"]:
        raise Refusal("dispatch-profile-mismatch")
    explicit_pin = False
    for field in ("model", "effort", "account", "hermes_profile"):
        key = field.upper()
        flag_set = os.environ.get(f"FM_OVERLAY_CLI_{key}_SET", "0")
        if flag_set not in ("0", "1"):
            raise Refusal("dispatch-profile-mismatch")
        cli_value = os.environ.get(f"FM_OVERLAY_CLI_{key}", "")
        expected_value = expected.get(field)
        if expected_value is not None:
            if flag_set != "1" or cli_value != expected_value:
                raise Refusal("dispatch-profile-mismatch")
        elif flag_set == "1":
            explicit_pin = True
    return "override" if explicit_pin else "auto"


def standalone(args):
    approval, _, record = request_paths(args.task, "standalone")
    if exists(record):
        return handoff(record)
    if args.route == "override":
        return 0
    if not exists(approval):
        raise Refusal("approval-disappeared")
    if args.route == "clear-dispatch":
        if verify_clear_dispatch(args.task, args.project) == "override":
            return 0
    elif args.route != "auto" or exists(CONFIG / "crew-dispatch.json"):
        raise Refusal("ordinary-dispatch-not-clear")
    if args.workload not in ("light", "unknown", "") or any(
            exists(STATE / f"{args.task}.{suffix}") for suffix in ("meta", "overflow-handoff", "backlog-close")):
        raise Refusal("standalone-not-unowned-light-work")
    # The staged ready adapter owns held, due-later, and backlog addressing.
    checked = subprocess.run([BIN / "fm-progress-sweep.sh", "--queue-ready"], check=False,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
    row = f"{args.task}\tscout\t{args.project}".encode()
    if checked.returncode or row not in checked.stdout.splitlines():
        raise Refusal("standalone-not-ready")
    return run(args.task, args.project, "standalone", None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    admit = cmds.add_parser("admit", help="internal: called under the guarded scout spawn transaction")
    for arg in ("task", "project", "workload"):
        admit.add_argument(arg)
    admit.add_argument("route", choices=("auto", "clear-dispatch", "override", "approval-unresolved"))
    sub = cmds.add_parser("subtask-admitted", help="internal: use fm-overlay-delegate.sh subtask")
    for arg in ("task", "project", "request", "generation"):
        sub.add_argument(arg)
    cmds.add_parser("check", help="capability check only; submits no turn")
    impact = cmds.add_parser("impact", help="record an explicit evaluation of successful findings")
    impact.add_argument("task")
    impact.add_argument("request")
    impact.add_argument("value", choices=("influenced", "not-influenced"))
    args = parser.parse_args()
    os.umask(0o077)
    if os.environ.get("FM_BOUNDED_DELEGATION_CHILD") or os.environ.get("NO_MISTAKES_GATE") or os.environ.get("FM_TASK_ID"):
        raise Refusal("supervisor-only")
    if args.command == "admit":
        if os.environ.get("FM_OVERLAY_DELEGATE_ADMISSION") != "standalone":
            raise Refusal("requires-guarded-spawn")
        return standalone(args)
    if args.command == "subtask-admitted":
        if os.environ.get("FM_OVERLAY_DELEGATE_ADMISSION") != "subtask":
            raise Refusal("requires-guarded-subtask")
        if args.request == "standalone" or not args.generation:
            raise Refusal("invalid-subtask")
        code = run(args.task, args.project, args.request, args.generation)
        # Unlike spawn, the explicit subtask CLI succeeds only for findings.
        record = request_paths(args.task, args.request)[2]
        return 0 if code == HANDLED and obj(read(record, limit=256 * 1024, private=True))["status"] == "ok" else 1
    if args.command == "check":
        executable, timeout = settings()
        invoked, result = invoke(executable, timeout, None, "check")
        print(json.dumps(dict(version=1, invoked=invoked, turn_started=False, **result)))
        return 0 if result["status"] == "ok" else 1
    record = request_paths(args.task, args.request)[2]
    safe_dir(record.parent)
    observation = obj(read(record, limit=256 * 1024, private=True))
    if not version_one(observation) or observation.get("status") != "ok":
        raise Refusal("no-successful-findings-to-evaluate")
    observation["impact"] = args.value
    save(record, observation)
    return 0


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        sys.exit(main())
    except Refusal as err:
        print(f"overlay delegation: {err}; no model substitution", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError, KeyboardInterrupt):
        print("overlay delegation: input or evidence unavailable; no model substitution", file=sys.stderr)
        sys.exit(1)
