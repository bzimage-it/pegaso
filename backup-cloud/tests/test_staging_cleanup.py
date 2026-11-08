import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import backup_guard as bg
from test_backup_cloud import Sandbox


@unittest.skipUnless(shutil.which('rclone'), 'rclone non disponibile')
class StagingCleanupTests(Sandbox):
    def orphan(self, number=1, marker=True, status='partial'):
        run_id = '20200101T000000Z-' + f'{number:012x}'
        job = bg.Job(self.cfg())
        candidate = bg.normalize_inventory([{'Path': 'payload.txt', 'IsDir': False, 'Size': 8}])
        record = {'run_id': run_id, 'job_id': self.config['job_id'], 'identity_hash': job.identity_hash,
                  'candidate': candidate, 'candidate_hash': bg.digest(candidate), 'status': status,
                  'staging_protocol': 1, 'rclone_lock_inherited': True}
        job.save(job.pending_path(run_id), record)
        root = self.destination / '.backup-cloud/staging' / run_id
        (root / 'data').mkdir(parents=True)
        (root / 'data/payload.txt').write_text('partial temporary copy')
        if marker:
            (root / '.owner.json').write_text(json.dumps({'schema_version': 1, 'job_id': self.config['job_id'],
                'identity_hash': job.identity_hash, 'run_id': run_id, 'candidate_hash': bg.digest(candidate)}))
        return job, run_id, root

    def test_preview_and_cleanup_recognize_new_and_legacy_runs_preserve_unknown(self):
        _, first, first_root = self.orphan()
        _, second, second_root = self.orphan(2, marker=False)
        unknown = self.destination / '.backup-cloud/staging/private-notes'
        unknown.mkdir()
        (unknown / 'keep.txt').write_text('keep')
        current = self.destination / 'current'
        current.mkdir()
        (current / 'keep.txt').write_text('current')
        history = self.destination / 'history'
        history.mkdir()
        (history / 'keep.txt').write_text('history')
        _, preview = self.command('staging-preview', expected=bg.WARNING)
        self.assertEqual({x['run_id'] for x in preview['eligible']}, {first, second})
        self.assertTrue(first_root.exists())
        _, result = self.command('staging-clean', expected=bg.WARNING)
        self.assertEqual(len(result['deleted']), 2)
        self.assertFalse(first_root.exists())
        self.assertFalse(second_root.exists())
        self.assertTrue((unknown / 'keep.txt').exists())
        self.assertEqual((current / 'keep.txt').read_text(), 'current')
        self.assertEqual((history / 'keep.txt').read_text(), 'history')

    def test_cleanup_refuses_a_busy_backup_lock(self):
        job, _, root = self.orphan()
        with bg.locked(job.root / 'operation.lock'):
            self.command('staging-clean', expected=bg.LOCKED)
        self.assertTrue(root.exists())

    def test_old_unfinished_run_without_child_lock_proof_is_not_deleted(self):
        job, run_id, root = self.orphan(marker=False, status='transferring')
        record = job.load(job.pending_path(run_id))
        record.pop('staging_protocol')
        record.pop('rclone_lock_inherited')
        job.save(job.pending_path(run_id), record)
        _, output = self.command('staging-clean', expected=bg.WARNING)
        self.assertEqual(output['skipped'][0]['reason'], 'legacy_run_may_have_a_live_child')
        self.assertTrue(root.exists())

    def test_interrupted_new_run_and_partial_payload_are_recognized(self):
        _, _, root = self.orphan(status='transferring')
        (root / 'data/payload.txt.incomplete').write_text('partial file')
        _, result = self.command('staging-clean', expected=0)
        self.assertEqual(len(result['deleted']), 1)
        self.assertFalse(root.exists())

    def test_marker_mismatch_legacy_extra_file_and_foreign_report_are_preserved(self):
        job, run_id, root = self.orphan()
        owner = json.loads((root / '.owner.json').read_text())
        owner['identity_hash'] = 'foreign'
        (root / '.owner.json').write_text(json.dumps(owner))
        _, _, legacy = self.orphan(2, marker=False)
        (legacy / 'data/unrelated.txt').write_text('unknown')
        foreign_job, foreign_id, foreign = self.orphan(3)
        record = foreign_job.load(foreign_job.pending_path(foreign_id))
        record['identity_hash'] = 'foreign'
        foreign_job.save(foreign_job.pending_path(foreign_id), record)
        _, result = self.command('staging-clean', expected=bg.WARNING)
        self.assertEqual(len(result['eligible']), 0)
        self.assertEqual(len(result['skipped']), 3)
        self.assertTrue(root.exists() and legacy.exists() and foreign.exists())

    def test_symlink_blocks_before_any_directory_is_deleted(self):
        _, _, first = self.orphan()
        _, _, second = self.orphan(2)
        (second / 'data/link').symlink_to(self.source)
        self.command('staging-clean', expected=bg.SOURCE)
        self.assertTrue(first.exists() and second.exists())

    def test_staging_changed_after_plan_is_not_deleted(self):
        job, _, root = self.orphan()
        original = job.staging_inventory
        calls = 0
        def changing(path):
            nonlocal calls
            calls += 1
            if calls == 2:
                (root / 'data/new-file').write_text('changed')
            return original(path)
        with patch.object(job, 'staging_inventory', side_effect=changing), self.assertRaises(bg.BackupError) as failure:
            job.cleanup_staging()
        self.assertEqual(failure.exception.code, bg.STAGING)
        self.assertTrue(root.exists())

    def test_cleanup_does_not_require_source_access_or_free_space(self):
        _, _, root = self.orphan()
        self.config['min_free_bytes'] = 10**30
        with patch.object(bg.Rclone, 'initialize_drive', side_effect=AssertionError('source must not be consulted')):
            self.command('staging-clean', expected=0)
        self.assertFalse(root.exists())

    def test_lock_lives_in_child_after_parent_descriptor_is_closed(self):
        lock_path = self.base / 'operation.lock'
        process = None
        try:
            with bg.locked(lock_path) as fd:
                process = subprocess.Popen([sys.executable, '-c', "import sys; print('ready', flush=True); sys.stdin.read()"],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(fd,))
                self.assertEqual(process.stdout.readline(), b'ready\n')
            with self.assertRaises(bg.BackupError) as failure:
                with bg.locked(lock_path):
                    pass
            self.assertEqual(failure.exception.code, bg.LOCKED)
            process.communicate(timeout=5)
            with bg.locked(lock_path):
                pass
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate()

    def test_rclone_receives_lock_descriptors(self):
        client = bg.Rclone(self.cfg())
        with bg.locked(self.base / 'test.lock') as fd:
            client.lock_fds = (fd,)
            with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'[]', b'')) as call:
                client.call(['lsjson', str(self.source)])
            self.assertEqual(call.call_args.kwargs['pass_fds'], (fd,))
