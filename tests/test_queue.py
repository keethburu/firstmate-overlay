#!/usr/bin/env python3
"""Exercise the queue CLI with fake Firstmate process boundaries and no endpoints."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path
root = Path(os.environ['FM_HOME'])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
world = json.loads((root / 'world.json').read_text())
if name == 'fm-capacity.sh':
    if args[0] == '--spawn-gate-enabled': sys.exit(0)
    reason = world['capacity'].get(args[1], 'fits')
    if reason != 'fits':
        print('overlay-lane:' + reason, file=sys.stderr)
        sys.exit(75)
elif name == 'fm-afk-contract.sh':
    if args[0] == 'mode': print(world.get('away_mode', 'away'))
    elif args[0] == 'validate' and world.get('away_invalid'): sys.exit(1)
    elif args[0] == 'live-workers': print(world.get('live', 0))
    elif args[0] == 'field': print(world.get('spend', 10))
elif name == 'fm-hetzner-overflow.sh':
    cfg = world.get('overflow_adapter', {})
    if args[0] == '--check-guards':
        if cfg.get('check_fail'): sys.exit(1)
        print(json.dumps(cfg.get('guards', {
            'provider': 'hetzner', 'cost_cap': True, 'privacy': True,
            'authorization': True, 'expiry': True, 'verified_cleanup': True})))
    elif args[0] == '--handoff':
        task = args[1]
        with (root / 'overflow.log').open('a') as log: print(task, file=log)
        if cfg.get('handoff_refuse'):
            print('overflow-refused:' + cfg['handoff_refuse'], file=sys.stderr)
            sys.exit(75)
        if cfg.get('handoff_fail'):
            sys.exit(1)
        print(json.dumps({'status': 'handed-off', 'provider': 'hetzner', 'job_id': 'hz-' + task}))
    else:
        raise SystemExit('unexpected overflow fixture call')
elif name == 'fm-progress-sweep.sh':
    print(world['ready'])
elif name == 'fm-lease.sh':
    assert args[0] == 'claim'
elif name == 'fm-dispatch-resolve.sh':
    path = Path(args[0]); task = path.parent.name
    with (root / 'resolve.log').open('a') as log: print(task, file=log)
    if task in world.get('route_failed', []): sys.exit(1)
    (path.parent / 'dispatch-resolution.json').write_text(json.dumps({
        'task': task, 'status': 'clear', 'profile': {'harness': 'pi', 'model': 'sample', 'effort': 'low'}}))
    if task in world.get('hold_after_resolve', []):
        world['ready'] = '\n'.join(line for line in world['ready'].splitlines() if not line.startswith(task + '\t'))
        (root / 'world.json').write_text(json.dumps(world))
elif name == 'fm-spawn.sh':
    task, project = args[0], Path(args[1]).name
    assert '--backend' not in args and not any(arg.startswith('--backend=') for arg in args)
    selected = (root / 'config/backend').read_text().strip()
    kind = 'scout' if '--scout' in args else 'ship'
    assert kind == 'scout' or args[2:6] == ['--mode', 'no-mistakes', '--yolo', 'off']
    brief = root / 'data' / task / 'brief.md'
    queue = Path(__file__).parent / 'fm-overlay-queue.py'
    prefix = [queue]; request = [task, project, kind, brief]
    backend = subprocess.run(prefix + ['backend', selected], check=False)
    if backend.returncode: sys.exit(backend.returncode)
    cls = subprocess.check_output(prefix + ['class'] + request, text=True).strip()
    subprocess.run(prefix + ['check'] + request + [cls], check=True)
    if task in world.get('project_full', []): sys.exit(75)
    if world.get('slow_spawn'):
        (root / 'spawn-entered').touch()
        for _ in range(250):
            if (root / 'spawn-release').exists(): break
            time.sleep(.02)
        else: sys.exit(1)
    with (root / 'starts.log').open('a') as log: print(task, file=log)
    (root / 'state' / (task + '.meta')).write_text('kind=' + kind + '\nworkload_class=' + cls + '\nbackend=' + selected + '\n')
else:
    raise SystemExit('unexpected fixture call')
'''


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class QueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / 'bin'
        self.plan = self.home / 'config/overlay-queue.json'
        self.world = self.home / 'world.json'
        self.away = self.home / 'state/.afk-contract'
        self.journal = self.home / 'state/.overlay-queue.json'
        for name in ('bin', 'config', 'state', 'data', 'projects/demo'):
            (self.home / name).mkdir(parents=True)
        self.away.write_text('fixture authority\n')
        (self.home / 'config/lane-capacity').write_text('auto\nadmit-spawns\n')
        (self.home / 'config/backend').write_text('tmux\n')
        self.queue = self.bin / 'fm-overlay-queue.py'
        shutil.copy2(ROOT / 'bin/fm-overlay-queue.py', self.queue)
        stub = self.bin / 'fixture.py'
        stub.write_text(FAKE)
        stub.chmod(0o700)
        for cmd in ('fm-capacity.sh', 'fm-afk-contract.sh', 'fm-progress-sweep.sh',
                    'fm-dispatch-resolve.sh', 'fm-lease.sh', 'fm-spawn.sh'):
            (self.bin / cmd).symlink_to(stub.name)
        self.env = {'FM_HOME': str(self.home), 'FM_SUPERVISION_ACTOR': 'branch', 'PATH': os.defpath}

    def approve(self, *rows, backend='tmux', overflow_policy=None):
        tasks = []
        for task, cls in rows:
            brief = self.home / 'data' / task / 'brief.md'
            brief.parent.mkdir()
            brief.write_text('Fixture task\n')
            tasks.append(dict(id=task, repo='demo', kind='scout', **{'class': cls},
                              brief_sha256=sha(brief), overflow=(cls == 'heavy')))
        doc = dict(version=1, backend=backend, away_sha256=sha(self.away), tasks=tasks)
        if overflow_policy is not None:
            doc['overflow'] = overflow_policy
        self.plan.write_text(json.dumps(doc))

    def install_overflow_adapter(self):
        adapter = self.bin / 'fm-hetzner-overflow.sh'
        if not adapter.exists():
            adapter.symlink_to('fixture.py')

    def inputs(self, ready, **kwargs):
        self.world.write_text(json.dumps(dict(capacity={}, ready='\n'.join(f'{task}\tscout\tdemo' for task in ready)) | kwargs))

    def call(self, cmd='run', *args, status=0, **kwargs):
        out = subprocess.run([self.queue, cmd, *args], env=self.env, text=True, capture_output=True, timeout=15, **kwargs)
        self.assertEqual(out.returncode, status, out.stderr)
        return out.stdout

    def wake(self, productive='0'):
        return self.call('wake', productive, input=json.loads(self.world.read_text())['ready'])

    def log(self, name='starts'):
        file = self.home / (name + '.log')
        return file.read_text().splitlines() if file.exists() else []

    def test_backfill_recovers_without_ignoring_the_oldest(self):
        self.approve(('large', 'heavy'), ('busy', 'coding'), ('first', 'light'), ('second', 'light'),
                     ('third', 'light'), ('held', 'light'), ('saved', 'light'))
        (self.home / 'state/saved.meta').write_text('kind=scout\nsaved_inactive_at=42\n')
        ready = ['second', 'first', 'third', 'busy', 'large', 'unapproved', 'saved']
        self.inputs(ready, capacity={'heavy': 'memory'}, project_full=['busy'])
        self.assertEqual(self.wake(), 'orphan\tfleet\toverlay-queue-zero-progress\n')
        report = self.call()
        self.assertIn('overflow-guard-unavailable:memory', report)
        self.assertIn('recheck-project-lane-or-spawn-lock', report)
        self.assertEqual(self.log(), ['first', 'second'])
        self.assertTrue(self.wake())  # the two publications changed occupancy
        self.assertIn('reserved next fit', self.call())
        self.assertEqual(self.wake(), '')
        self.assertEqual(self.log(), ['first', 'second'])
        self.inputs(ready, project_full=['busy'])
        self.assertEqual(self.wake('1'), 'orphan\tfleet\toverlay-queue-recheck\n')
        self.call()
        self.assertEqual(self.log(), ['first', 'second', 'large', 'third'])
        self.call()
        self.assertEqual(self.log(), ['first', 'second', 'large', 'third'])
        self.assertNotIn('unapproved', self.log('resolve'))

    def test_refusals_backoff_and_occupancy_change_rearms(self):
        self.approve(('item', 'light'))
        self.inputs(['item'], route_failed=['item'])
        self.assertIn('route-unavailable', self.call())
        self.assertEqual(self.wake(), '')
        self.call()
        self.assertEqual(self.log('resolve'), ['item'])
        for _ in range(3):
            journal = json.loads(self.journal.read_text())
            journal['tasks']['item']['next'] = 1  # advance the persisted retry deadline
            self.journal.write_text(json.dumps(journal))
            report = self.call()
        self.assertIn('retry budget exhausted', report)
        self.call()
        self.assertEqual(self.log('resolve'), ['item'] * 4)
        self.inputs(['item'])
        self.assertEqual(self.wake(), '')
        (self.home / 'state/other.meta').write_text('kind=ship\npr=fixture\n')
        self.assertTrue(self.wake())
        self.call()
        self.assertEqual(self.log(), ['item'])

    def test_lost_authority_or_readiness_cannot_start(self):
        self.approve(('hold', 'light'), ('changed', 'coding'))
        self.inputs(['hold', 'changed'], hold_after_resolve=['hold'])
        (self.home / 'data/changed/brief.md').write_text('Different brief\n')
        self.assertEqual(self.call('class', 'changed', 'demo', 'scout', str(self.home / 'data/changed/brief.md')), 'unknown\n')
        self.assertIn('brief-changed', self.call())
        self.assertEqual(self.log(), [])
        self.assertEqual(self.log('resolve'), ['hold'])
        self.away.write_text('different authority\n')
        self.call(status=3)
        self.assertEqual(self.log(), [])

    def test_away_spend_cap_cannot_be_backfilled(self):
        self.approve(('first', 'light'), ('second', 'light'))
        self.inputs(['first', 'second'], live=4, spend=4)
        self.assertTrue(self.wake())
        self.assertIn('away-spend-cap', self.call())
        self.assertEqual(self.log('resolve'), [])
        self.assertEqual(self.wake(), '')
        self.inputs(['first', 'second'], live=3, spend=4)
        self.assertTrue(self.wake())

    def test_configured_herdr_routes_without_an_override(self):
        self.approve(('item', 'light'), backend='herdr')
        self.inputs(['item'])
        self.assertIn('backend-mismatch', self.call())
        self.assertEqual(self.log(), [])
        (self.home / 'config/backend').write_text('herdr\n')
        self.assertIn('item: started', self.call())
        self.assertIn('backend=herdr', (self.home / 'state/item.meta').read_text())
        self.assertEqual(self.log(), ['item'])

    def test_passes_serialize_through_publication(self):
        self.approve(('item', 'light'))
        self.inputs(['item'], slow_spawn=True)
        with subprocess.Popen([self.queue, 'run'], env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                for _ in range(250):
                    if (self.home / 'spawn-entered').exists():
                        break
                    time.sleep(.02)
                self.assertTrue((self.home / 'spawn-entered').exists())
                self.assertIn('another pass is active', self.call())
            finally:
                (self.home / 'spawn-release').touch()
                _, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, err)
        self.call()
        self.assertEqual(self.log(), ['item'])
        self.assertEqual(self.log('resolve'), ['item'])

    def test_stale_plan_falls_back_to_unknown_without_expected_plan(self):
        self.approve(('item', 'light'))
        self.inputs(['item'])
        brief = str(self.home / 'data/item/brief.md')
        self.assertEqual(self.call('class', 'item', 'demo', 'scout', brief), 'light\n')
        self.assertEqual(self.call('render', 'item', 'demo', 'scout', brief, 'light'), 'Fixture task\n')

        self.inputs(['item'], away_mode='attended')
        self.assertEqual(self.call('class', 'item', 'demo', 'scout', brief), 'unknown\n')
        self.call('render', 'item', 'demo', 'scout', brief, 'light', status=1)

        self.inputs(['item'], away_invalid=True)
        self.assertEqual(self.call('class', 'item', 'demo', 'scout', brief), 'unknown\n')
        self.call('render', 'item', 'demo', 'scout', brief, 'light', status=1)

        self.inputs(['item'])
        self.away.write_text('stale away authority\n')
        self.assertEqual(self.call('class', 'item', 'demo', 'scout', brief), 'unknown\n')
        self.call('render', 'item', 'demo', 'scout', brief, 'light', status=1)

        self.away.unlink()
        self.assertEqual(self.call('class', 'item', 'demo', 'scout', brief), 'unknown\n')
        self.call('render', 'item', 'demo', 'scout', brief, 'light', status=1)

    def test_guarded_hetzner_overflow_handoff_and_no_duplicate_provisioning(self):
        policy = {
            'provider': 'hetzner',
            'max_cost_eur': 2.5,
            'max_minutes': 45,
            'privacy_scope': 'public-only',
            'require_verified_cleanup': True,
        }
        self.approve(('build', 'heavy'), overflow_policy=policy)
        self.install_overflow_adapter()
        self.inputs(['build'], capacity={'heavy': 'memory'})
        self.assertEqual(self.wake(), 'orphan\tfleet\toverlay-queue-zero-progress\n')
        report = self.call()
        self.assertIn('build: overflow-handed-off', report)
        self.assertEqual(self.log('overflow'), ['build'])
        self.assertEqual(self.log(), [])
        receipt = json.loads((self.home / 'state/build.overflow-handoff').read_text())
        self.assertEqual(receipt['job_id'], 'hz-build')
        self.assertEqual(receipt['provider'], 'hetzner')
        self.assertTrue(receipt['require_verified_cleanup'])
        self.assertEqual(self.wake(), '')
        self.call()
        self.assertEqual(self.log('overflow'), ['build'])

    def test_overflow_refuses_missing_controls_or_host_safety_blocks(self):
        policy = {
            'provider': 'hetzner',
            'max_cost_eur': 2.5,
            'max_minutes': 45,
            'privacy_scope': 'public-only',
            'require_verified_cleanup': True,
        }
        self.approve(('build', 'heavy'), overflow_policy=policy)
        self.install_overflow_adapter()
        for missing in ('cost_cap', 'privacy', 'authorization', 'expiry', 'verified_cleanup'):
            guards = {
                'provider': 'hetzner', 'cost_cap': True, 'privacy': True,
                'authorization': True, 'expiry': True, 'verified_cleanup': True,
            }
            guards[missing] = False
            self.journal.unlink(missing_ok=True)
            self.inputs(['build'], capacity={'heavy': 'memory'}, overflow_adapter={'guards': guards})
            self.assertIn('deferred:overflow-guard-unavailable:memory', self.call())
        self.assertEqual(self.log('overflow'), [])

        self.journal.unlink(missing_ok=True)
        self.inputs(['build'], capacity={'heavy': 'reserve'})
        self.assertIn('deferred:reserve', self.call())
        self.assertEqual(self.log('overflow'), [])

        self.journal.unlink(missing_ok=True)
        self.inputs(['build'], capacity={'heavy': 'memory'}, live=4, spend=4)
        self.assertIn('deferred:away-spend-cap', self.call())
        self.assertEqual(self.log('overflow'), [])

        self.journal.unlink(missing_ok=True)
        self.inputs(['build'], capacity={'heavy': 'memory'}, overflow_adapter={'handoff_refuse': 'cost-cap'})
        self.assertIn('build: overflow-refused:cost-cap', self.call())
        self.assertFalse((self.home / 'state/build.overflow-handoff').exists())

        bad_policy = dict(policy, require_verified_cleanup=False)
        self.approve(('bad', 'heavy'), overflow_policy=bad_policy)
        self.call(status=1)


if __name__ == '__main__':
    unittest.main()
