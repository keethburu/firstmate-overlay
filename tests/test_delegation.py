#!/usr/bin/env python3
"""Offline v1 boundary tests and optional real staged intake tests (no runtime endpoints)."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPORT = os.environ.get("FM_OVERLAY_TEST_EXPORT")
FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
scenario = (here / 'scenario').read_text()
operation, flag, budget, *rest = sys.argv[1:]
assert flag == '--timeout' and 1 <= int(budget) <= 75
assert not {'FM_HOME', 'FM_TASK_ID', 'OPENAI_API_KEY', 'PI_API_KEY'} & os.environ.keys()
assert os.environ['FM_BOUNDED_DELEGATION_CHILD'] == '1'
assert os.environ['AGENT_DELEGATE_AUTH_FILE'] == '/synthetic-native-session'
if operation == 'check':
    assert not rest
else:
    assert len(rest) == 2 and rest[0] == '--brief'
    brief = Path(rest[1])
    assert brief.parent == Path.cwd() and brief.stat().st_mode & 0o077 == 0
    assert brief.read_text() == 'Authorized excerpt only.\n'
with (here / 'calls').open('a') as log:
    print(operation, file=log)
wire = dict(version=1, status='ok', reason='ok', result='' if operation == 'check' else 'Synthetic finding.',
            model='gemini-4-neon-low', elapsed_ms=1200, usage=None)
if scenario == 'unavailable':
    wire.update(status='unavailable', reason='auth_unavailable', result='')
elif scenario == 'failed':
    wire.update(status='failed', reason='tool_denied', result='')
elif scenario == 'other-model':
    wire['model'] = 'silent-substitute'
elif scenario == 'extra-output':
    print('private diagnostics')
elif scenario == 'oversized':
    print('x' * 300000)
elif scenario == 'stall':
    time.sleep(20)
    (here / 'escaped-deadline').touch()
elif scenario == 'usage':
    wire['usage'] = dict(input_tokens=42, trace='private identifier', account_quota=[
        dict(remaining_fraction=0.25, remaining_amount=7, account='private label')])
elif scenario == 'duplicate':
    print('{"status":"ok",' + json.dumps(wire)[1:])
    sys.exit(0)
print('private stderr', file=sys.stderr)
print(json.dumps(wire))
sys.exit(1 if wire['status'] != 'ok' or scenario == 'exit-mismatch' else 0)
'''


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def private(path, data):
    path.write_text(data)
    path.chmod(0o600)


class Fixture:
    def make_home(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        for name in ('state', 'config', 'data', 'projects/demo', 'fakebin'):
            (self.home / name).mkdir(parents=True, mode=0o700)
        self.fakebin = self.home / 'fakebin'
        self.env = {'HOME': str(self.home), 'FM_HOME': str(self.home),
                    'PATH': f'{self.fakebin}:{os.defpath}', 'AGENT_DELEGATE_AUTH_FILE': '/synthetic-native-session',
                    'OPENAI_API_KEY': 'must-not-inherit', 'FM_SPAWN_NO_GUARD': '1', 'FM_BACKEND': 'tmux'}
        self.fake = self.install(self.home / 'agent-delegate', FAKE)
        self.config = self.home / 'config/overlay-delegation.json'
        private(self.config, json.dumps(dict(version=1, executable=str(self.fake))))
        self.scenario('ok')

    def install(self, path, text):
        path.write_text(text)
        path.chmod(0o700)
        return path

    def scenario(self, value):
        (self.home / 'scenario').write_text(value)

    def calls(self):
        path = self.home / 'calls'
        return path.read_text().splitlines() if path.exists() else []

    def approve(self, task='test-scout', intent='investigate', request=None, **fields):
        directory = self.home / 'data' / task
        directory.mkdir(exist_ok=True, mode=0o700)
        brief = directory / 'brief.md'
        if not brief.exists():
            private(brief, '# Task\n## Captain\'s intent\nFixture investigation.\n'
                    '## Firstmate spec\nAnalyze the synthetic evidence only.\n')
        stem = directory / ('delegate-standalone' if request is None else f'delegate-subtask.{request}')
        approved, evidence = Path(f'{stem}.approval.json'), Path(f'{stem}.txt')
        private(evidence, 'Authorized excerpt only.\n')
        grant = dict(version=1, task=task, project='demo', purpose='advisory-read-only', intent=intent,
                     brief_sha256=sha(brief), input_sha256=sha(evidence))
        if request is not None:
            grant.update(request=request, spawn_gen='synthetic-generation')
        private(approved, json.dumps(grant | fields))
        return approved, evidence, Path(f'{stem}.result.json')

    def cmd(self, *args, status=0, **env):
        result = subprocess.run(args, env=self.env | env, cwd=self.home, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertNotIn('private stderr', result.stderr)
        return result

    def report(self, path):
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        return json.loads(path.read_text())


class BoundaryTest(Fixture, unittest.TestCase):
    def setUp(self):
        self.make_home()
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        self.cli = self.bin / 'fm-overlay-delegate.py'
        shutil.copy2(ROOT / 'bin' / self.cli.name, self.cli)
        self.install(self.bin / 'fm-progress-sweep.sh', '#!/bin/sh\n[ "$1" = --queue-ready ] || exit 9\n'
                     'test -f "$FM_HOME/ready" && exec cat "$FM_HOME/ready"\n')

    def admit(self, task='test-scout', status=76, route='auto', **env):
        return self.cmd('python3', '-I', self.cli, 'admit', task, 'demo', 'light', route, status=status,
                        FM_OVERLAY_DELEGATE_ADMISSION='standalone', **env)

    def ready(self, task='test-scout'):
        (self.home / 'ready').write_text(f'{task}\tscout\tdemo\n')

    def test_no_turn_check_and_optional_tool(self):
        result = self.cmd('python3', '-I', self.cli, 'check')
        self.assertEqual(self.calls(), ['check'])
        self.assertFalse(json.loads(result.stdout)['turn_started'])
        self.config.unlink()
        result = self.cmd('python3', '-I', self.cli, 'check', status=1)
        self.assertEqual(json.loads(result.stdout)['reason'], 'delegate_not_configured')
        self.assertEqual(self.calls(), ['check'])

    def test_actual_evidence_once_and_explicit_impact(self):
        approval, _, record = self.approve(intent='documentation')
        self.ready()
        self.scenario('usage')
        result = self.admit()
        self.assertNotIn('Synthetic finding.', result.stdout + result.stderr)
        evidence = self.report(record)
        self.assertEqual(evidence['result'], 'Synthetic finding.')
        self.assertTrue(evidence['eligible'] and evidence['invoked'] and evidence['turn_started'])
        self.assertEqual(evidence['elapsed_ms'], 1200)
        self.assertEqual(evidence['usage'], {'input_tokens': 42, 'account_quota': [
            {'remaining_fraction': 0.25, 'remaining_amount': 7}]})
        self.assertEqual(evidence['impact'], 'unknown')
        self.cmd('python3', '-I', self.cli, 'impact', 'test-scout', 'standalone', 'influenced')
        self.assertEqual(self.report(record)['impact'], 'influenced')
        approval.unlink()
        self.admit(route='override')
        self.assertEqual(self.calls(), ['investigate'])

    def test_refusals_do_not_substitute_or_retry(self):
        cases = [('unavailable', 'auth_unavailable', False), ('failed', 'tool_denied', None),
                 *[(bad, 'delegate_contract_mismatch', None) for bad in
                   ('other-model', 'extra-output', 'oversized', 'duplicate', 'exit-mismatch')]]
        for index, (scenario, reason, turn_started) in enumerate(cases):
            with self.subTest(scenario=scenario):
                task = f'case-{index}'
                _, _, record = self.approve(task, intent='compare')
                self.ready(task)
                self.scenario(scenario)
                out = self.admit(task)
                self.assertIn(reason, out.stderr)
                self.assertNotIn('private diagnostics', out.stderr + out.stdout)
                evidence = self.report(record)
                self.assertEqual(evidence['reason'], reason)
                self.assertIs(evidence['turn_started'], turn_started)
                self.assertEqual(evidence['impact'], 'unknown')
                self.assertTrue(evidence['invoked'])
                self.admit(task)
        self.assertEqual(self.calls(), ['compare'] * len(cases))

    def test_gates_refuse_before_invocation(self):
        _, evidence, record = self.approve()
        self.admit(status=1)  # No ready row.
        self.ready()
        self.admit(status=0, route='override')
        self.admit(status=1, route='approval-unresolved')
        never = self.home / 'config/dispatch-never-send'
        private(never, '# fixture\n  AUTHORIZED   Excerpt\n')
        self.assertIn('privacy-denied', self.admit(status=1).stderr)
        never.unlink()
        never.symlink_to(self.home / 'config/missing')
        self.assertIn('privacy-unverified', self.admit(status=1).stderr)
        never.unlink()
        (self.home / 'state/test-scout.overflow-handoff').touch()
        self.admit(status=1)
        (self.home / 'state/test-scout.overflow-handoff').unlink()
        evidence.write_text('Changed after approval.\n')
        self.assertIn('approval-input-mismatch', self.admit(status=1).stderr)
        self.assertFalse(record.exists())
        self.assertEqual(self.calls(), [])

    def test_missing_tool_records_eligible_not_invoked(self):
        _, _, record = self.approve()
        self.ready()
        self.fake.unlink()
        self.admit()
        evidence = self.report(record)
        self.assertEqual(evidence['reason'], 'delegate_not_executable')
        self.assertTrue(evidence['eligible'])
        self.assertFalse(evidence['invoked'])

    def test_outer_deadline_preserves_unknown_turn_and_never_retries(self):
        _, _, record = self.approve()
        self.ready()
        private(self.config, json.dumps(dict(version=1, executable=str(self.fake), timeout_seconds=1)))
        self.scenario('stall')
        self.admit()
        evidence = self.report(record)
        self.assertEqual(evidence['reason'], 'delegate_deadline')
        self.assertIsNone(evidence['turn_started'])
        self.assertGreaterEqual(evidence['elapsed_ms'], 1000)
        self.assertFalse((self.home / 'escaped-deadline').exists())
        self.admit()
        self.assertEqual(self.calls(), ['investigate'])

    def test_pending_marker_is_not_a_retry_permit(self):
        _, _, record = self.approve()
        private(record, '{"status":"pending"}')
        self.admit()
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.report(record)['status'], 'pending')

    def test_clear_dispatch_profile_verification_and_pins(self):
        _, _, record = self.approve()
        self.ready()
        brief = record.parent / 'brief.md'
        (self.home / 'config/crew-dispatch.json').write_text('{}')
        route = record.parent / 'dispatch-resolution.json'
        full_profile = {'harness': 'pi', 'model': 'fixture-sol', 'effort': 'low',
                        'account': 'acct-a', 'hermes_profile': 'prof-a'}
        route.write_text(json.dumps(dict(task='test-scout', project='demo', status='clear',
                                         brief_sha256=sha(brief), profile=full_profile)))
        full_env = dict(
            FM_OVERLAY_CLI_HARNESS='pi', FM_OVERLAY_EFFECTIVE_HARNESS='pi',
            FM_OVERLAY_CLI_MODEL_SET='1', FM_OVERLAY_CLI_MODEL='fixture-sol',
            FM_OVERLAY_CLI_EFFORT_SET='1', FM_OVERLAY_CLI_EFFORT='low',
            FM_OVERLAY_CLI_ACCOUNT_SET='1', FM_OVERLAY_CLI_ACCOUNT='acct-a',
            FM_OVERLAY_CLI_HERMES_PROFILE_SET='1', FM_OVERLAY_CLI_HERMES_PROFILE='prof-a',
        )
        self.assertIn('ordinary-dispatch-not-clear', self.admit(status=1, route='auto').stderr)
        for override_env in (
            dict(FM_OVERLAY_CLI_ACCOUNT='acct-b'),
            dict(FM_OVERLAY_CLI_ACCOUNT_SET='0', FM_OVERLAY_CLI_ACCOUNT=''),
            dict(FM_OVERLAY_CLI_HERMES_PROFILE='prof-b'),
            dict(FM_OVERLAY_CLI_HERMES_PROFILE_SET='0', FM_OVERLAY_CLI_HERMES_PROFILE=''),
            dict(FM_OVERLAY_CLI_HARNESS='codex'),
        ):
            out = self.admit(status=1, route='clear-dispatch', **(full_env | override_env))
            self.assertIn('dispatch-profile-mismatch', out.stderr)
        route.write_text(json.dumps(dict(task='test-scout', project='demo', status='clear',
                                         brief_sha256='0' * 64, profile=full_profile)))
        self.assertIn('ordinary-dispatch-not-clear',
                      self.admit(status=1, route='clear-dispatch', **full_env).stderr)
        route.write_text(json.dumps(dict(task='test-scout', project='other', status='clear',
                                         profile=full_profile)))
        self.assertIn('ordinary-dispatch-not-clear',
                      self.admit(status=1, route='clear-dispatch', **full_env).stderr)
        real_route = self.home / 'real-resolution.json'
        real_route.write_text(json.dumps(dict(task='test-scout', status='clear', profile=full_profile)))
        route.unlink()
        route.symlink_to(real_route)
        self.assertIn('ordinary-dispatch-not-clear',
                      self.admit(status=1, route='clear-dispatch', **full_env).stderr)
        route.unlink()
        # Explicit operator pins on unconstrained fields override delegation without losing required constraints.
        route.write_text(json.dumps(dict(task='test-scout', status='clear',
                                         profile={'harness': 'pi', 'model': 'fixture-sol'})))
        base_env = dict(FM_OVERLAY_CLI_HARNESS='pi', FM_OVERLAY_EFFECTIVE_HARNESS='pi',
                        FM_OVERLAY_CLI_MODEL_SET='1', FM_OVERLAY_CLI_MODEL='fixture-sol')
        self.admit(status=0, route='clear-dispatch',
                   **(base_env | dict(FM_OVERLAY_CLI_ACCOUNT_SET='1', FM_OVERLAY_CLI_ACCOUNT='pinned-acct')))
        self.admit(status=0, route='clear-dispatch',
                   **(base_env | dict(FM_OVERLAY_CLI_HERMES_PROFILE_SET='1', FM_OVERLAY_CLI_HERMES_PROFILE='pinned-prof')))
        route.write_text(json.dumps(dict(task='test-scout', status='clear',
                                         profile={'harness': 'pi', 'account': 'acct-a'})))
        self.assertIn('dispatch-profile-mismatch', self.admit(
            status=1, route='clear-dispatch',
            FM_OVERLAY_CLI_HARNESS='pi', FM_OVERLAY_EFFECTIVE_HARNESS='pi',
            FM_OVERLAY_CLI_HERMES_PROFILE_SET='1', FM_OVERLAY_CLI_HERMES_PROFILE='pinned-prof').stderr)
        self.assertFalse(record.exists())
        self.assertEqual(self.calls(), [])
        # Exact match including account and hermes_profile delegates.
        route.write_text(json.dumps(dict(task='test-scout', project='demo', status='clear',
                                         brief_sha256=sha(brief), profile=full_profile)))
        self.admit(status=76, route='clear-dispatch', **full_env)
        self.assertEqual(self.report(record)['status'], 'ok')
        self.assertEqual(self.calls(), ['investigate'])

    def test_subtask_lane_gate_without_and_with_queue_plan(self):
        shutil.copy2(ROOT / 'bin/fm-overlay-delegate.sh', self.bin / 'fm-overlay-delegate.sh')
        self.install(self.bin / 'fm-gate-refuse-lib.sh', 'fm_refuse_if_gate_agent() { :; }\n')
        self.install(self.bin / 'fm-wake-lib.sh',
                     'fm_lock_try_acquire() { :; }\nfm_lock_release() { :; }\n'
                     'fm_meta_get() { sed -n "s/^$2=//p" "$1"; }\n')
        self.install(self.bin / 'fm-tasks-axi-lib.sh', ':;\n')
        self.install(self.bin / 'fm-backlog-transition-lib.sh',
                     'fm_backlog_directory_present() { [ -d "$1" ]; }\n'
                     'fm_backlog_record_present() { [ -f "$1" ]; }\n'
                     'fm_backlog_row_probe() { FM_BACKLOG_ROW_STATE="in_flight no no"; }\n')
        self.install(self.bin / 'fm-lease-lib.sh',
                     'fm_lease_actor() { echo main; }\nfm_lease_away_relocated() { return 1; }\n'
                     'fm_lease_forbid_branch() { :; }\nfm_lease_guard() { :; }\n'
                     'fm_lease_guard_release() { :; }\n')
        self.install(self.bin / 'fm-backend.sh', 'fm_firstmate_root_home() { echo "$FM_HOME"; }\n')
        self.install(self.bin / 'fm-capacity.sh', '''#!/usr/bin/env bash
set -eu
if [ "${1:-}" = --spawn-gate-enabled ]; then exit 0; fi
printf '%s\\n' "$*" >> "$FM_HOME/capacity-args"
if [ "$#" -gt 1 ] && [ ! -e "$FM_CONFIG_OVERRIDE/overlay-queue.json" ] && [ ! -L "$FM_CONFIG_OVERRIDE/overlay-queue.json" ]; then
  echo 'error: workload policy is not enabled' >&2
  exit 2
fi
[ ! -e "$FM_HOME/capacity-deny" ] || exit 75
exit 0
''')
        (self.home / 'config/lane-capacity').write_text('auto\nadmit-spawns\n')
        (self.home / 'state/parent-ship.meta').write_text(
            f'kind=ship\nproject={self.home / "projects/demo"}\nspawn_gen=synthetic-generation\n')
        _, _, first_record = self.approve('parent-ship', request='no-plan', intent='compare')
        (self.home / 'capacity-deny').touch()
        out = self.cmd(self.bin / 'fm-overlay-delegate.sh', 'subtask', 'parent-ship', 'no-plan', status=1)
        self.assertIn('lane-deferred', out.stderr)
        self.assertFalse(first_record.exists())
        (self.home / 'capacity-deny').unlink()
        self.cmd(self.bin / 'fm-overlay-delegate.sh', 'subtask', 'parent-ship', 'no-plan')
        self.assertEqual(self.report(first_record)['status'], 'ok')
        _, _, second_record = self.approve('parent-ship', request='with-plan', intent='compare')
        (self.home / 'config/overlay-queue.json').write_text('{}')
        self.cmd(self.bin / 'fm-overlay-delegate.sh', 'subtask', 'parent-ship', 'with-plan')
        self.assertEqual(self.report(second_record)['status'], 'ok')
        self.assertEqual((self.home / 'capacity-args').read_text().splitlines(),
                         ['--spawn-gate', '--spawn-gate', '--spawn-gate light'])
        self.assertEqual(self.calls(), ['compare', 'compare'])


@unittest.skipUnless(EXPORT, 'set FM_OVERLAY_TEST_EXPORT to a qualified staged overlay')
class StagedIntakeTest(Fixture, unittest.TestCase):
    def setUp(self):
        self.make_home()
        self.bin = Path(EXPORT).resolve() / 'bin'
        self.spawn = self.bin / 'fm-spawn.sh'
        self.delegate = self.bin / 'fm-overlay-delegate.sh'
        self.tasks = self.bin / 'fm-tasks-axi.sh'
        for name in ('tasks-axi', 'jq'):
            actual = shutil.which(name)
            self.assertIsNotNone(actual, f'{name} required for real staged intake')
            (self.fakebin / name).symlink_to(actual)
        self.install(self.fakebin / 'forbidden', '#!/bin/sh\nprintf "%s %s\\n" "$0" "$*" >> "$FM_HOME/runtime"\nexit 91\n')
        for name in ('tmux', 'treehouse', 'herdr', 'herdr-core', 'agy', 'curl', 'ssh', 'gh', 'gh-axi'):
            (self.fakebin / name).symlink_to('forbidden')
        self.install(self.fakebin / 'pi', '#!/bin/sh\nif [ "$*" = --help ]; then echo "Pi fixture --approve"; exit 0; fi\n'
                     'exec "${0%/*}/forbidden" "$@"\n')
        (self.home / 'config/crew-harness').write_text('pi\n')
        (self.home / 'config/backend').write_text('tmux\n')
        (self.home / 'data/backlog.md').write_text('# Backlog\n\n## In flight\n\n## Queued\n\n## Done\n')
        (self.home / '.tasks.toml').write_text('backend = "markdown"\n[markdown]\npath = "data/backlog.md"\n')
        self.project = self.home / 'projects/demo'
        self.cmd('git', '-C', self.project, 'init', '-q', '-b', 'main')
        self.cmd('git', '-C', self.project, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '-qm', 'Fixture', '--allow-empty')

    def test_staged_scout_handoff_and_no_second_review(self):
        approval, _, record = self.approve(intent='critique')
        self.cmd(self.tasks, 'add', 'test-scout', 'Fixture architecture', '--kind', 'scout', '--repo', 'demo')
        self.assertIn('review untrusted evidence', self.cmd(self.spawn, 'test-scout', self.project, '--scout', status=76).stderr)
        self.assertEqual(self.report(record)['status'], 'ok')
        approval.unlink()
        self.cmd(self.spawn, 'test-scout', self.project, '--scout', status=76)
        self.assertEqual(self.calls(), ['critique'])
        marker = self.home / 'runtime'
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else '')
        self.assertFalse((self.home / 'state/test-scout.meta').exists())
        sweep = self.bin / 'fm-progress-sweep.sh'
        self.assertIn('test-scout\tscout\tdemo', self.cmd(sweep, '--queue-ready').stdout)
        self.assertIn('progressing\ttest-scout\tbounded-delegation-awaiting-review', self.cmd(sweep, '--all').stdout)
        self.assertNotIn('test-scout', self.cmd(sweep).stdout)

    def test_staged_away_queue_uses_guarded_intake_without_starting_worker(self):
        _, _, record = self.approve()
        self.cmd(self.tasks, 'add', 'test-scout', 'Fixture investigation', '--kind', 'scout', '--repo', 'demo')
        away = self.home / 'state/.afk-contract'
        away.write_text('version: 2\nentered: 2025-01-01T00:00:00Z\nentered_epoch: 1735689600\n'
                        'expected_return: -\nreach_channels: none\nreach_announced: Fixture only.\n'
                        'spend_max_concurrent_workers: 4\nconfirmed: 2025-01-01T00:00:00Z\n'
                        'confirmed_epoch: 1735689600\nwords: |-\n  Run the fixture task.\n')
        (self.home / 'config/overlay-queue.json').write_text(json.dumps({
            'version': 1, 'backend': 'tmux', 'away_sha256': sha(away), 'tasks': [
                {'id': 'test-scout', 'repo': 'demo', 'kind': 'scout', 'class': 'light',
                 'overflow': False, 'brief_sha256': sha(record.parent / 'brief.md')}]}))
        (self.home / 'config/crew-dispatch.json').write_text(json.dumps({
            'shared_quota': True, 'rules': [{'when': 'fixture', 'use': {'harness': 'pi', 'provider': 'codex'}}]}))
        (self.fakebin / 'curl').unlink()  # Fake the existing dispatch classifier's HTTP boundary only.
        self.install(self.fakebin / 'curl', '''#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
assert 'http://fixture.invalid/v1/systemone' in args
assert json.load(sys.stdin)['model'] == 'fixture'
Path(args[args.index('-o') + 1]).write_text(json.dumps({'model':'fixture','answers':{'rule':{
    'choice':'rule_1','confidence':1,'probabilities':{'rule_1':1,'default':0}}}}))
print('200', end='')
''')
        proc, sysroot = self.home / 'proc', self.home / 'sys'
        proc.mkdir()
        sysroot.mkdir()
        (proc / 'meminfo').write_text('MemTotal: 16777216 kB\nMemAvailable: 12582912 kB\n')
        (proc / 'loadavg').write_text('0.5 0.5 0.5 1/100 1\n')
        self.install(self.fakebin / 'uname', '#!/bin/sh\necho Linux\n')
        self.install(self.fakebin / 'getconf', '#!/bin/sh\necho 16\n')
        self.install(self.fakebin / 'df', '#!/bin/sh\necho "Filesystem 1024-blocks Used Available Capacity Mounted on"\n'
                     'echo "fixture 100000000 100000 90000000 1% /"\n')
        (self.home / 'config/lane-capacity').write_text('auto\nadmit-spawns\nmax-lanes 9\n')
        env = dict(FM_DISPATCH_PROVIDER='systemone', FM_DISPATCH_MODEL='fixture',
                   FM_DISPATCH_BASE_URL='http://fixture.invalid', FM_SUPERVISION_ACTOR='branch',
                   FM_PROC_ROOT_OVERRIDE=str(proc), FM_SYS_ROOT_OVERRIDE=str(sysroot))
        queue = self.bin / 'fm-overlay-queue.py'
        outcome = self.cmd(queue, 'run', **env)
        self.assertIn('delegation-recorded:review-private-evidence', outcome.stdout)
        self.assertEqual(self.report(record)['status'], 'ok')
        self.assertEqual(self.cmd(queue, 'run', **env).stdout, '')
        self.assertEqual(self.calls(), ['investigate'])
        self.assertFalse((self.home / 'runtime').exists())
        self.assertFalse((self.home / 'state/test-scout.meta').exists())

    def test_staged_intake_honors_route_approval_and_lane_gate(self):
        _, _, record = self.approve()
        self.cmd(self.tasks, 'add', 'test-scout', 'Fixture investigation', '--kind', 'scout', '--repo', 'demo')
        (self.home / 'config/crew-dispatch.json').write_text('{}')
        route = record.parent / 'dispatch-resolution.json'
        route.write_text(json.dumps(dict(task='test-scout', status='escalate', profile=None)))
        args = (self.spawn, 'test-scout', self.project, '--scout', '--harness', 'pi')
        self.assertIn('ordinary-dispatch-not-clear', self.cmd(*args, status=1).stderr)
        route.write_text(json.dumps(dict(task='test-scout', status='clear', profile={'harness': 'pi', 'model': 'fixture-sol'})))
        self.assertIn('do not match the clear dispatch selection', self.cmd(*args, status=1).stderr)
        args += ('--model', 'fixture-sol')
        reserve = self.home / 'capacity-reserve'
        reserve.touch()
        (self.home / 'config/lane-capacity').write_text(f'auto\nadmit-spawns\nreserve-flag {reserve}\n')
        self.cmd(*args, status=75)
        self.assertEqual(self.calls(), [])
        self.assertFalse(record.exists())
        (self.home / 'config/lane-capacity').unlink()
        route.write_text(json.dumps(dict(task='test-scout', status='clear', profile={
            'harness': 'pi', 'model': 'fixture-sol', 'account': 'acct-a', 'hermes_profile': 'prof-a'})))
        for bad_args in (args, args + ('--account', 'acct-b', '--hermes-profile', 'prof-a')):
            err = self.cmd(*bad_args, status=1).stderr
            self.assertTrue('dispatch-profile-mismatch' in err or 'do not match the clear dispatch selection' in err, err)
        self.assertEqual(self.calls(), [])
        self.assertFalse(record.exists())
        self.cmd(*args, '--account', 'acct-a', '--hermes-profile', 'prof-a', status=76)
        self.assertEqual(self.calls(), ['investigate'])

    def test_staged_ship_cannot_use_scout_grant_to_bypass_delivery(self):
        _, _, record = self.approve('fixture-ship')
        self.cmd(self.tasks, 'add', 'fixture-ship', 'Fixture implementation', '--kind', 'ship', '--repo', 'demo')
        brief = record.parent / 'brief.md'
        brief.write_text(brief.read_text() + '\n# Definition of done\nDelivery contract: mode=no-mistakes\n')
        self.assertIn('ship spawns require --mode', self.cmd(self.spawn, 'fixture-ship', self.project, status=1).stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(record.exists())

    def test_staged_subtask_preserves_worker_and_needs_its_generation(self):
        _, _, record = self.approve('parent-ship', request='bounded-review', intent='compare')
        self.cmd(self.tasks, 'add', 'parent-ship', 'Fixture ship', '--kind', 'ship', '--repo', 'demo')
        self.cmd(self.tasks, 'start', 'parent-ship')
        meta = self.home / 'state/parent-ship.meta'
        stale = f'kind=ship\nmode=no-mistakes\nproject={self.project}\nspawn_gen=stale-generation\n'
        meta.write_text(stale)
        self.cmd(self.delegate, 'subtask', 'parent-ship', 'bounded-review', status=1)
        self.assertFalse(record.exists())
        active = stale.replace('stale-generation', 'synthetic-generation')
        meta.write_text(active)
        self.cmd(self.delegate, 'subtask', 'parent-ship', 'bounded-review', status=1, FM_TASK_ID='parent-ship')
        proc, sysroot = self.home / 'proc', self.home / 'sys'
        proc.mkdir()
        sysroot.mkdir()
        (proc / 'meminfo').write_text('MemTotal: 16777216 kB\nMemAvailable: 12582912 kB\n')
        (proc / 'loadavg').write_text('0.5 0.5 0.5 1/100 1\n')
        self.install(self.fakebin / 'uname', '#!/bin/sh\necho Linux\n')
        self.install(self.fakebin / 'getconf', '#!/bin/sh\necho 16\n')
        self.install(self.fakebin / 'df', '#!/bin/sh\necho "Filesystem 1024-blocks Used Available Capacity Mounted on"\n'
                     'echo "fixture 100000000 100000 90000000 1% /"\n')
        reserve = self.home / 'capacity-reserve'
        reserve.touch()
        (self.home / 'config/lane-capacity').write_text(f'auto\nadmit-spawns\nmax-lanes 9\nreserve-flag {reserve}\n')
        cap_env = dict(FM_PROC_ROOT_OVERRIDE=str(proc), FM_SYS_ROOT_OVERRIDE=str(sysroot))
        self.assertIn('lane-deferred', self.cmd(self.delegate, 'subtask', 'parent-ship', 'bounded-review',
                                                status=1, **cap_env).stderr)
        self.assertFalse(record.exists())
        reserve.unlink()
        self.cmd(self.delegate, 'subtask', 'parent-ship', 'bounded-review', **cap_env)
        self.assertEqual(self.report(record)['status'], 'ok')
        self.assertEqual(self.calls(), ['compare'])
        self.assertEqual(meta.read_text(), active)
        self.assertFalse((self.home / 'runtime').exists())


if __name__ == '__main__':
    unittest.main()
