"""Drive fixture: IDs and exports simulated; actual rclone moves/copies use isolated local files."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

import backup_guard as bg
from drive_mapping import MappingError, map_inventory, suffixed
from test_backup_cloud import Sandbox


def row(path, ident, directory=False):
    return {'Path': path, 'ID': ident, 'IsDir': directory, 'Size': -1 if directory else 8}


def mapped(rows, seed=None, folders=None):
    return map_inventory(rows, seed, lambda ident: (folders or {})[ident], bg.normalize_inventory)


class NameMapTests(unittest.TestCase):
    def test_duplicated_names_are_stable_independently_of_listing_order(self):
        rows = [row('Report.docx', 'id-A'), row('Report.docx', 'id-B')]
        inventory, state = mapped(rows)
        reversed_inventory, reversed_state = mapped(list(reversed(rows)))
        self.assertEqual(inventory, reversed_inventory)
        self.assertEqual(state, reversed_state)
        self.assertEqual(set(inventory), {'Report__gdrive_id-A.docx', 'Report__gdrive_id-B.docx'})
        single, state = mapped(rows[:1], state)
        self.assertEqual(set(single), {'Report__gdrive_id-A.docx'})
        added, _ = mapped([row('Report.docx', 'id-C'), *rows], state)
        self.assertTrue(set(inventory) <= set(added))
        self.assertIn('Report__gdrive_id-C.docx', added)

    def test_plain_existing_name_and_deleted_reservations_are_never_reassigned(self):
        first, state = mapped([row('Report.txt', 'old')])
        self.assertIn('Report.txt', first)
        second, state = mapped([row('Report.txt', 'new'), row('Report.txt', 'old')], state)
        self.assertIn('Report.txt', second)
        self.assertEqual(second['Report.txt']['id'], 'old')
        _, state = mapped([], state)
        third, _ = mapped([row('Report.txt', 'another')], state)
        self.assertIn('Report__gdrive_another.txt', third)
        self.assertNotIn('Report.txt', third)

    def test_duplicate_folders_are_relisted_by_id_without_merging_children(self):
        rows = [row('Folder', 'dir-A', True), row('Folder', 'dir-B', True), row('Folder/ambiguous.txt', 'untrusted')]
        folders = {'dir-A': [row('same.txt', 'file-A')], 'dir-B': [row('same.txt', 'file-B')]}
        inventory, _ = mapped(rows, folders=folders)
        self.assertEqual(inventory['Folder__gdrive_dir-A/same.txt']['id'], 'file-A')
        self.assertEqual(inventory['Folder__gdrive_dir-B/same.txt']['id'], 'file-B')
        self.assertNotIn('untrusted', {item['id'] for item in inventory.values()})
        self.assertEqual(inventory['Folder__gdrive_dir-A/same.txt']['source_path'], 'Folder/same.txt')

    def test_nested_duplicate_folders_case_unicode_and_file_directory_conflicts(self):
        rows = [row('A', 'dir-A', True), row('a', 'dir-B', True),
                row('A/café.txt', 'file-A'), row('A/cafe\u0301.txt', 'file-B'),
                row('a/child', 'child-A', True), row('a/child', 'child-B', True)]
        folders = {'child-A': [row('x', 'x-A')], 'child-B': [row('x', 'x-B')]}
        inventory, _ = mapped(rows, folders=folders)
        self.assertEqual(len(inventory), 8)
        self.assertIn('A__gdrive_dir-A/café__gdrive_file-A.txt', inventory)
        self.assertIn('a__gdrive_dir-B/child__gdrive_child-B/x', inventory)
        inventory, _ = mapped([row('node', 'file'), row('node', 'dir', True), row('node/x', 'x')])
        self.assertIn('node__gdrive_file', inventory)
        self.assertIn('node__gdrive_dir/x', inventory)

    def test_export_collisions_natural_suffix_collision_and_long_unicode_name(self):
        rows = [row('Report.docx', 'native'), row('Report.docx', 'uploaded'), row('Report__gdrive_native.docx', 'natural')]
        rows[0]['Size'] = -1
        inventory, _ = mapped(rows)
        self.assertIn('Report__gdrive_native__1.docx', inventory)
        self.assertEqual(inventory['Report__gdrive_native__1.docx']['export'], 'docx')
        self.assertIn('Report__gdrive_native.docx', inventory)
        long_name = 'à' * 110 + '.txt'
        generated = suffixed(long_name, 'full-provider-id-12345', False)
        self.assertLessEqual(len(generated.encode()), 255)
        self.assertIn('full-provider-id-12345', generated)
        self.assertTrue(generated.endswith('.txt'))
        inventory, _ = mapped([row('界' * 100 + '.txt', 'long-id')])
        self.assertLessEqual(len(next(iter(inventory)).encode()), 255)
        self.assertIn('long-id', next(iter(inventory)))

    def test_missing_repeated_unsafe_ids_and_cycles_block(self):
        for rows in ([row('x', None)], [row('x', '../bad')], [row('x', 'same'), row('x', 'same')],
                     [row('d', 'cycle', True), row('d/again', 'cycle\tshortcut', True)],
                     [row('missing/child', 'child')]):
            with self.subTest(rows=rows), self.assertRaises(MappingError):
                mapped(rows)

    def test_dangling_shortcut_is_a_distinct_descriptor_with_original_provenance(self):
        shortcut = {**row('missing', 'shortcut'), 'Size': 0, 'MimeType': 'application/vnd.google-apps.shortcut.dangling'}
        inventory, state = mapped([shortcut, row('missing.gdrive-shortcut.json', 'real-file')])
        descriptor = next((p, e) for p, e in inventory.items() if e.get('representation'))
        self.assertTrue(descriptor[0].endswith('.json'))
        self.assertEqual(descriptor[1]['source_path'], 'missing')
        self.assertEqual(descriptor[1]['source_size'], 0)
        self.assertIsNone(descriptor[1]['size'])
        self.assertEqual(len(inventory), 2)
        again, _ = mapped([shortcut, row('missing.gdrive-shortcut.json', 'real-file')], state)
        self.assertEqual(inventory, again)

    def test_rename_changes_path_and_retains_id_and_child_assignments(self):
        first, state = mapped([row('old', 'folder', True), row('old/report', 'file')])
        second, _ = mapped([row('new', 'folder', True), row('new/report', 'file')], state)
        self.assertEqual(first['old/report']['mapping_key'], second['new/report']['mapping_key'])
        self.assertEqual(second['new/report']['source_path'], 'new/report')

    def test_timestamps_compare_instants_not_timezone_spelling(self):
        self.assertTrue(bg.same_mtime('2026-01-01T10:00:00.123456Z', '2026-01-01T11:00:00.123456789+01:00'))
        self.assertFalse(bg.same_mtime('2026-01-01T10:00:00Z', '2026-01-01T10:00:01Z'))

    def test_nested_source_root_requires_unique_directory_ids(self):
        cfg = {'source': 'Drive:one/two', 'export_formats': ['docx'], 'exclude': []}
        client = bg.Rclone(cfg)
        with patch.object(client, 'json', side_effect=[[row('one', 'dir-one', True)], [row('two', 'dir-two', True)]]):
            client.resolve_drive_root()
        self.assertEqual(client.drive_root_id, 'dir-two')
        with patch.object(client, 'json', return_value=[row('one', 'a', True), row('one', 'b', True)]), self.assertRaises(bg.BackupError):
            client.resolve_drive_root()

    def test_corrupt_manifest_cannot_assign_an_unsafe_or_shared_name(self):
        _, state = mapped([row('x', 'file')])
        record = next(iter(state['records'].values()))
        record['backup_name'] = '../unsafe'
        with self.assertRaises(MappingError):
            mapped([row('x', 'file')], state)


@unittest.skipUnless(shutil.which('rclone'), 'rclone non disponibile')
class MappedDriveIntegrationTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.config['source'] = 'Drive test:'
        self.config['thresholds'] = {'deleted_files_pct_block': 100, 'deleted_files_absolute_block': 100,
                                     'total_bytes_reduction_pct_block': 100, 'modified_files_pct_warn': 100,
                                     'renamed_files_pct_block': 100, 'extension_changes_pct_block': 100}
        self.objects = {}
        self.paths = {}
        self.directories = []
        self.folder_rows = {}
        self.reverse = False
        self.copies = []
        self.after_copy = None
        self.fail_commit = False
        self.failed_ids = set()
        self.add_file('id-A', 'Report.txt', 'first document\n')
        self.add_file('id-B', 'Report.txt', 'second document\n')
        original = bg.Rclone.call
        owner = self

        def fake_call(instance, args, code=bg.SOURCE, allow_missing=False, input_data=None):
            if args[0] == 'listremotes':
                return b'Drive test:\n'
            if args[:3] == ['backend', 'features', 'Drive test:']:
                return json.dumps({'Name': 'Drive test', 'Root': '', 'Features': {'IsLocal': False, 'Command': True,
                                        'CanHaveEmptyDirectories': True, 'Copy': True, 'Move': True}}).encode()
            if args[:3] == ['backend', 'help', 'Drive test:']:
                return b'### copyid\n### exportformats\n'
            if args[:2] == ['lsjson', 'Drive test:']:
                if '--drive-root-folder-id' in args:
                    ident = args[args.index('--drive-root-folder-id') + 1]
                    rows = owner.folder_rows[ident]
                    if callable(rows):
                        rows = rows()
                else:
                    rows = owner.source_rows()
                return json.dumps(list(reversed(rows)) if owner.reverse else rows).encode()
            if args[:3] == ['backend', 'copyid', 'Drive test:']:
                start = args.index('--') + 1
                ident, destination = args[start:start + 2]
                if owner.objects[ident].get('dangling'):
                    raise AssertionError('Un collegamento dangling non deve essere scaricato')
                owner.copies.append(ident)
                if ident in owner.failed_ids:
                    raise bg.BackupError('Oggetto non scaricabile (404 simulato)', bg.TRANSFER)
                result = original(instance, ['copyto', str(owner.paths[ident]), destination, '--ignore-times'], code)
                if owner.after_copy:
                    owner.after_copy(destination)
                return result
            if args[0] == 'move' and owner.fail_commit:
                owner.fail_commit = False
                original(instance, args, code, allow_missing, input_data)
                raise bg.BackupError('Interruzione simulata dopo il commit dei dati', bg.TRANSFER)
            return original(instance, args, code, allow_missing, input_data)
        self.patcher = patch.object(bg.Rclone, 'call', fake_call)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        super().tearDown()

    def add_file(self, ident, path, content, unknown=False):
        payload = self.source / ident
        payload.write_text(content)
        self.paths[ident] = payload
        self.objects[ident] = {'path': path, 'unknown': unknown}

    def source_rows(self):
        rows = deepcopy(self.directories)
        for ident, obj in self.objects.items():
            payload = self.paths[ident]
            data = payload.read_bytes()
            entry = {'Path': obj['path'], 'ID': ident, 'IsDir': False,
                         'Size': -1 if obj['unknown'] else len(data),
                         'Hashes': {} if obj['unknown'] else {'MD5': hashlib.md5(data).hexdigest()},
                         'ModTime': datetime.fromtimestamp(payload.stat().st_mtime, timezone.utc).isoformat()}
            if obj.get('dangling'):
                entry.update(Size=0, Hashes={}, MimeType='application/vnd.google-apps.shortcut.dangling')
            rows.append(entry)
        return rows

    def test_collect_failures_and_reuse_prepared_exports_after_restart(self):
        self.add_file('export', 'Native.docx', 'export bytes', unknown=True)
        self.failed_ids = {'id-A', 'id-B'}
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.command('approve', pending['run_id'], expected=0)
        with patch.object(bg.Job, 'retention') as retention:
            _, failed = self.command('run', '--approved', pending['run_id'], expected=bg.TRANSFER)
            retention.assert_not_called()
        self.assertEqual({f['source_id'] for f in failed['failed_files']}, {'id-A', 'id-B'})
        self.assertIn('export', self.copies)
        self.assertFalse((self.destination / 'current').exists())
        self.assertFalse((bg.state_root() / 'test/baseline.json').exists())
        self.failed_ids.clear()
        self.copies.clear()
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.command('approve', pending['run_id'], expected=0)
        _, completed = self.command('run', '--approved', pending['run_id'], expected=0)
        self.assertNotIn('export', self.copies)
        self.assertIn('export', {f['source_id'] for f in completed['reused_files']})
        self.assertEqual((self.destination / 'current/Native.docx').read_text(), 'export bytes')

    def test_corrupt_prepared_content_is_downloaded_again(self):
        self.failed_ids = {'id-A'}
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.command('approve', pending['run_id'], expected=0)
        _, failed = self.command('run', '--approved', pending['run_id'], expected=bg.TRANSFER)
        stage = self.destination / '.backup-cloud/staging' / failed['run_id'] / 'data'
        next(stage.glob('*.txt')).write_text('corrupt cached bytes')
        self.failed_ids.clear()
        self.copies.clear()
        self.initialize_existing_destination()
        self.assertIn('id-B', self.copies)

    def initialize_existing_destination(self, expected=0):
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.command('approve', pending['run_id'], expected=0)
        return self.command('run', '--approved', pending['run_id'], expected=expected)

    def test_legacy_known_hash_is_reused_but_unknown_export_is_downloaded(self):
        self.add_file('export', 'Native.docx', 'export bytes', unknown=True)
        self.failed_ids = {'id-A'}
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.command('approve', pending['run_id'], expected=0)
        _, failed = self.command('run', '--approved', pending['run_id'], expected=bg.TRANSFER)
        shutil.rmtree(bg.state_root() / 'test/prepared' / failed['run_id'])
        self.failed_ids.clear()
        self.copies.clear()
        self.initialize_existing_destination()
        self.assertNotIn('id-B', self.copies)
        self.assertIn('export', self.copies)

    def test_source_change_invalidates_prepared_receipt(self):
        self.add_file('export', 'Native.docx', 'old export', unknown=True)
        self.failed_ids = {'id-A'}
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.command('approve', pending['run_id'], expected=0)
        self.command('run', '--approved', pending['run_id'], expected=bg.TRANSFER)
        self.paths['export'].write_text('new export content')
        self.failed_ids.clear()
        self.copies.clear()
        self.initialize_existing_destination()
        self.assertIn('export', self.copies)
        self.assertEqual((self.destination / 'current/Native.docx').read_text(), 'new export content')

    def test_file_failure_preserves_existing_baseline_current_and_history(self):
        self.initialize()
        baseline = (bg.state_root() / 'test/baseline.json').read_bytes()
        self.paths['id-A'].write_text('changed first file')
        self.paths['id-B'].write_text('changed second file')
        self.failed_ids = {'id-A'}
        with patch.object(bg.Job, 'retention') as retention:
            self.command('run', expected=bg.TRANSFER)
            retention.assert_not_called()
        self.assertEqual((bg.state_root() / 'test/baseline.json').read_bytes(), baseline)
        self.assertEqual((self.destination / 'current/Report__gdrive_id-B.txt').read_text(), 'second document\n')
        self.assertFalse((self.destination / 'history').exists())

    def test_explicit_id_exclusion_requires_approval_and_archives_previous_copy(self):
        self.initialize()
        baseline = (bg.state_root() / 'test/baseline.json').read_bytes()
        self.failed_ids = {'id-A'}
        reason = 'Documento non accessibile, verificato manualmente'
        self.config['exclude_drive_ids'] = [{'id': 'id-A', 'reason': reason}]
        _, blocked = self.command('run', expected=bg.BLOCK)
        self.assertEqual((bg.state_root() / 'test/baseline.json').read_bytes(), baseline)
        self.assertIn('drive_exclusions_changed', {r['code'] for r in blocked['rules']})
        self.assertEqual(blocked['excluded_files'][0]['source_id'], 'id-A')
        self.assertEqual(blocked['excluded_files'][0]['reason'], reason)
        self.assertEqual(blocked['exclude_drive_ids'], self.config['exclude_drive_ids'])
        self.command('approve', blocked['run_id'], expected=0)
        self.copies.clear()
        _, completed = self.command('run', '--approved', blocked['run_id'], expected=bg.WARNING)
        self.assertNotIn('id-A', self.copies)
        self.assertFalse((self.destination / 'current/Report__gdrive_id-A.txt').exists())
        self.assertTrue((self.destination / 'history' / completed['run_id'] / 'Report__gdrive_id-A.txt').exists())
        self.command('run', expected=bg.WARNING)
        self.config['exclude_drive_ids'] = []
        self.command('run', expected=bg.BLOCK)

    def test_individual_reasons_in_report_and_changed_reason_invalidates_approval(self):
        self.add_file('id-C', 'Kept.txt', 'Content to back up')
        exclusions = [{'id': 'id-A', 'reason': 'Not accessible'},
                      {'id': 'id-B', 'reason': 'Temporary document'},
                      {'id': 'missing-id', 'reason': 'Currently absent'}]
        self.config['exclude_drive_ids'] = exclusions
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.assertEqual(pending['exclude_drive_ids'], exclusions)
        self.assertEqual({f['source_id']: f['reason'] for f in pending['excluded_files']},
                         {'id-A': 'Not accessible', 'id-B': 'Temporary document'})
        self.assertEqual(self.copies, [])
        self.command('approve', pending['run_id'], expected=0)
        self.config['exclude_drive_ids'][0]['reason'] = 'Changed justification'
        self.command('run', '--approved', pending['run_id'], expected=bg.BLOCK)
        blocked = bg.read_json(bg.state_root() / 'test/last_report.json')
        self.assertEqual(blocked['status'], 'approval_invalid')
        self.assertFalse((self.destination / 'current').exists())
        self.assertFalse((bg.state_root() / 'test/baseline.json').exists())

    def test_legacy_exclusions_migrate_without_resetting_baseline(self):
        self.config['exclude_drive_ids'] = ['id-A']
        self.config['exclusion_reason'] = 'Unavailable document'
        _, report = self.initialize_existing_destination(expected=bg.WARNING)
        self.assertEqual(report['excluded_files'][0]['reason'], 'Unavailable document')
        baseline = bg.read_json(bg.state_root() / 'test/baseline.json')
        self.assertEqual(baseline['exclude_drive_ids'], ['id-A'])
        self.config['exclude_drive_ids'] = [{'id': 'id-A', 'reason': 'Unavailable document'}]
        self.config.pop('exclusion_reason')
        _, completed = self.command('run', expected=bg.WARNING)
        self.assertNotIn('drive_exclusions_changed', {r['code'] for r in completed['rules']})
        self.assertEqual(completed['plan']['removed'], [])

    def test_dangling_shortcut_is_preserved_without_reading_target_and_emits_warning(self):
        self.add_file('dangling', 'Broken link', 'not-readable')
        self.objects['dangling']['dangling'] = True
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.assertIn('dangling_shortcuts', {r['code'] for r in pending['rules']})
        self.command('approve', pending['run_id'], expected=0)
        self.command('run', '--approved', pending['run_id'], expected=bg.WARNING)
        descriptor = self.destination / 'current/Broken link.gdrive-shortcut.json'
        content = json.loads(descriptor.read_text())
        self.assertEqual(content['source_id'], 'dangling')
        self.assertEqual(content['source_path'], 'Broken link')
        self.assertFalse(content['target_content_copied'])
        self.assertEqual(content['target_status'], 'unavailable')
        self.assertNotIn('dangling', self.copies)
        self.copies.clear()
        _, report = self.command('run', expected=bg.WARNING)
        self.assertEqual(report['plan']['modified'], [])
        self.assertEqual(self.copies, [])
        self.command('verify', expected=bg.WARNING)

    def test_previously_readable_shortcut_becoming_dangling_requires_approval(self):
        cfg = self.cfg()
        before = {'Target.txt': {'dir': False, 'id': 'target\tshortcut', 'size': 8,
                                'hashes': {}, 'mtime': None}}
        candidate, _ = mapped([{**row('Target.txt', 'shortcut'), 'Size': 0, 'MimeType': 'application/vnd.google-apps.shortcut.dangling'}])
        _, _, rules = bg.evaluate(before, candidate, {}, cfg, [])
        rule = next(r for r in rules if r['code'] == 'shortcut_target_unavailable')
        self.assertEqual(rule['severity'], 'BLOCK')

    def state(self):
        return bg.read_json(bg.state_root() / 'test/drive-state.json')

    def test_bootstrap_all_omonimi_incremental_and_stable_after_process_restart(self):
        self.initialize()
        self.assertEqual((self.destination / 'current/Report__gdrive_id-A.txt').read_text(), 'first document\n')
        self.assertEqual((self.destination / 'current/Report__gdrive_id-B.txt').read_text(), 'second document\n')
        saved = self.state()
        self.reverse = True
        self.copies.clear()
        self.command('run', expected=0)
        self.assertEqual(self.copies, [])
        self.assertEqual(self.state()['name_map'], saved['name_map'])
        self.command('verify', expected=0)
        self.assertTrue((self.destination / '.backup-cloud/name-map.json').exists())

    def test_modified_and_removed_duplicate_versions_restore_from_history(self):
        self.initialize()
        previous_mapping = self.state()['name_map']
        self.paths['id-A'].write_text('updated first document\n')
        self.objects.pop('id-B')
        _, report = self.command('run', expected=0)
        history = self.destination / 'history' / report['run_id']
        self.assertEqual((history / 'Report__gdrive_id-A.txt').read_text(), 'first document\n')
        self.assertEqual((history / 'Report__gdrive_id-B.txt').read_text(), 'second document\n')
        self.assertFalse((self.destination / 'current/Report__gdrive_id-B.txt').exists())
        self.assertTrue((self.destination / 'current/Report__gdrive_id-A.txt').exists())
        manifest = bg.read_json(bg.state_root() / 'test/archives' / (report['run_id'] + '.json'))
        self.assertEqual(manifest['previous_drive_state']['name_map'], previous_mapping)
        self.command('run', expected=0)

    def test_unknown_size_export_is_captured_once_and_verified_against_saved_receipt(self):
        self.objects['id-A']['unknown'] = True
        self.objects['id-A']['path'] = 'Report.docx'
        self.objects['id-B']['path'] = 'Report.docx'
        self.initialize()
        self.assertEqual(self.copies.count('id-A'), 1)
        self.command('verify', expected=0)
        self.copies.clear()
        _, report = self.command('run', expected=0)
        self.assertEqual(report['plan']['modified'], [])
        self.assertEqual(self.copies, [])
        receipt = next(r for k, r in self.state()['receipts'].items() if self.state()['name_map']['records'][k]['source_id'] == 'id-A')
        self.assertEqual(receipt['size'], len('first document\n'))
        (self.destination / 'current/Report__gdrive_id-A.docx').write_text('altered')
        self.command('verify', expected=bg.VERIFY)

    def test_staging_corruption_or_source_change_preserves_current_and_baseline(self):
        self.initialize()
        old_baseline = (bg.state_root() / 'test/baseline.json').read_bytes()
        self.paths['id-A'].write_text('changed file\n')
        self.after_copy = lambda path: Path(path).write_text('corrupt stage')
        self.command('run', expected=bg.VERIFY)
        self.assertEqual((self.destination / 'current/Report__gdrive_id-A.txt').read_text(), 'first document\n')
        self.assertEqual((bg.state_root() / 'test/baseline.json').read_bytes(), old_baseline)
        self.after_copy = lambda _: self.paths['id-B'].write_text('source changed during staging')
        self.command('run', expected=bg.VERIFY)
        self.assertEqual((self.destination / 'current/Report__gdrive_id-A.txt').read_text(), 'first document\n')

    def test_failed_attempt_keeps_name_reservations_across_restart(self):
        self.initialize()
        self.add_file('new-object', 'Unique.txt', 'new content')
        self.after_copy = lambda path: Path(path).write_text('corrupt staging')
        self.command('run', expected=bg.VERIFY)
        journal = bg.read_json(bg.state_root() / 'test/drive-name-reservations.json')
        failed_id = bg.read_json(bg.state_root() / 'test/last_report.json')['run_id']
        failed_stage = self.destination / '.backup-cloud/staging' / failed_id
        self.assertTrue(failed_stage.exists())
        self.assertTrue(any(r['source_id'] == 'new-object' for r in journal['name_map']['records'].values()))
        self.after_copy = None
        self.objects.pop('new-object')
        self.add_file('replacement', 'Unique.txt', 'replacement content')
        _, completed = self.command('run', expected=0)
        self.assertFalse((self.destination / 'current/Unique.txt').exists())
        self.assertEqual((self.destination / 'current/Unique__gdrive_replacement.txt').read_text(), 'replacement content')
        self.assertFalse(failed_stage.exists())
        self.assertIn(failed_id, {item['run_id'] for item in completed['staging_cleanup']['deleted']})

    def test_cleanup_failure_is_distinct_from_valid_data_and_can_be_recovered(self):
        self.initialize()
        original_cleanup = bg.Job.cleanup_staging
        def failing_cleanup(job, preview=False, exclude_run_id=None):
            if preview:
                return original_cleanup(job, preview=True, exclude_run_id=exclude_run_id)
            raise bg.BackupError('pulizia fallita', bg.STAGING)
        with patch.object(bg.Job, 'cleanup_staging', failing_cleanup):
            self.command('run', expected=bg.STAGING)
        status = bg.read_json(bg.state_root() / 'test/status.json')
        self.assertTrue(status['data_valid'])
        self.assertEqual(status['status'], 'staging_cleanup_failed')
        self.command('staging-clean', expected=0)
        self.assertEqual(bg.read_json(bg.state_root() / 'test/status.json')['status'], 'verified')

    def test_partial_commit_preserves_identity_of_unbaselined_files(self):
        self.initialize()
        baseline = (bg.state_root() / 'test/baseline.json').read_bytes()
        self.add_file('unbaselined', 'Unique.txt', 'partial attempt content')
        self.fail_commit = True
        self.command('run', expected=bg.TRANSFER)
        self.assertEqual((bg.state_root() / 'test/baseline.json').read_bytes(), baseline)
        self.assertEqual((self.destination / 'current/Unique.txt').read_text(), 'partial attempt content')
        self.objects.pop('unbaselined')
        self.add_file('replacement', 'Unique.txt', 'new object')
        _, report = self.command('run', expected=0)
        self.assertEqual((self.destination / 'current/Unique__gdrive_replacement.txt').read_text(), 'new object')
        self.assertEqual((self.destination / 'history' / report['run_id'] / 'Unique.txt').read_text(), 'partial attempt content')
        manifest = bg.read_json(bg.state_root() / 'test/archives' / (report['run_id'] + '.json'))
        previous = manifest['previous_name_reservations']['name_map']['records'].values()
        self.assertTrue(any(r['source_id'] == 'unbaselined' and r['backup_name'] == 'Unique.txt' for r in previous))

    def test_missing_persistent_mapping_is_not_silently_reconstructed(self):
        self.initialize()
        (bg.state_root() / 'test/drive-state.json').unlink()
        self.command('run', expected=bg.CONFIG)

    def test_duplicate_folders_transfer_the_correct_children_by_id(self):
        self.objects['id-A']['path'] = 'Folder/file.txt'
        self.objects['id-B']['path'] = 'Folder/file.txt'
        self.directories = [row('Folder', 'dir-A', True), row('Folder', 'dir-B', True), row('empty', 'dir-empty', True)]
        def children(ident):
            return [{**r, 'Path': 'file.txt'} for r in self.source_rows() if r['ID'] == ident]
        self.folder_rows = {'dir-A': lambda: children('id-A'), 'dir-B': lambda: children('id-B')}
        self.initialize()
        self.assertEqual((self.destination / 'current/Folder__gdrive_dir-A/file.txt').read_text(), 'first document\n')
        self.assertEqual((self.destination / 'current/Folder__gdrive_dir-B/file.txt').read_text(), 'second document\n')
        self.assertTrue((self.destination / 'current/empty').is_dir())

    def test_provider_id_starting_with_dash_is_a_positional_argument(self):
        self.add_file('-provider-id', 'other.txt', 'safe positional ID')
        self.initialize()
        self.assertIn('-provider-id', self.copies)
        self.assertEqual((self.destination / 'current/other.txt').read_text(), 'safe positional ID')

    def test_mapped_retention_and_file_directory_type_changes(self):
        self.initialize()
        self.objects.pop('id-A')
        self.objects['id-B']['path'] = 'directory/file.txt'
        self.directories = [row('directory', 'new-dir', True)]
        _, report = self.command('run', expected=0)
        archive = self.destination / 'history' / report['run_id']
        self.assertEqual((archive / 'Report__gdrive_id-A.txt').read_text(), 'first document\n')
        self.assertEqual((self.destination / 'current/directory/file.txt').read_text(), 'second document\n')
        job = bg.Job(self.cfg())
        manifest = bg.read_json(job.file('archives/' + report['run_id'] + '.json'))
        manifest['archived_at'] = '2000-01-01T00:00:00+00:00'
        bg.atomic_json(job.file('archives/' + report['run_id'] + '.json'), manifest)
        self.command('run', expected=0)
        self.assertFalse(archive.exists())

    def test_raw_replica_blocks_an_altered_export_even_when_source_size_was_unknown(self):
        self.objects['id-A']['unknown'] = True
        self.initialize()
        primary = self.destination
        (primary / 'current/Report__gdrive_id-A.txt').write_text('corrupted native export')
        self.config = {'schema_version': 1, 'job_id': 'raw', 'mode': 'raw', 'source': str(primary),
                       'source_job_id': 'test', 'destination': str(self.base / 'external'),
                       'destination_mount': '/', 'destination_policy': 'mirror', 'min_free_bytes': 0}
        self.destination = self.base / 'external'
        self.command('run', expected=bg.SOURCE)
        self.assertFalse(self.destination.exists())

    def test_dry_run_preserves_peers_and_approval_binds_names(self):
        _, pending = self.command('dry-run', expected=bg.BLOCK)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.copies, [])
        self.command('approve', pending['run_id'], expected=0)
        self.add_file('id-C', 'Report.txt', 'another document')
        self.command('run', '--approved', pending['run_id'], expected=bg.BLOCK)
        self.assertFalse(self.destination.exists())

    def test_raw_replica_copies_maps_and_captured_versions_as_is(self):
        self.initialize()
        primary = self.destination
        self.config = {'schema_version': 1, 'job_id': 'raw', 'mode': 'raw', 'source': str(primary),
                       'source_job_id': 'test', 'destination': str(self.base / 'external'),
                       'destination_mount': '/', 'destination_policy': 'mirror', 'min_free_bytes': 0}
        self.destination = self.base / 'external'
        self.initialize()
        self.assertEqual((self.destination / '.backup-cloud/name-map.json').read_bytes(), (primary / '.backup-cloud/name-map.json').read_bytes())
        self.assertEqual((self.destination / 'current/Report__gdrive_id-A.txt').read_text(), 'first document\n')
