import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

import backup_guard as bg


def item(size=10, mtime="2026-01-01T00:00:00Z", ident=None, content_hash="aa", directory=False):
    return {"dir": directory, "size": None if directory else size, "mtime": None if directory else mtime,
            "id": ident, "hashes": {} if content_hash is None else {"md5": content_hash}, "mime": None, "export": None}


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="backup-cloud-test-")
        self.base = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.base / "state"), "RCLONE_CONFIG": "/dev/null"})
        self.env.start()
        self.source = self.base / "source"
        self.source.mkdir()
        (self.source / "file.txt").write_text("first version\n")
        self.destination = self.base / "backup"
        self.config_path = self.base / "job.json"
        self.config = {"schema_version": 1, "job_id": "test", "mode": "versioned", "source": str(self.source),
                       "destination": str(self.destination), "min_free_bytes": 0}
        self.write_config()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config))

    def cfg(self):
        self.write_config()
        return bg.load_config(self.config_path)

    def command(self, *args, expected=None):
        self.write_config()
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = bg.main(["--config", str(self.config_path), *args])
        if expected is not None:
            self.assertEqual(code, expected, errors.getvalue() + output.getvalue())
        text = output.getvalue()
        return code, json.loads(text) if text else errors.getvalue()

    def initialize(self):
        _, report = self.command("run", expected=bg.BLOCK)
        self.assertFalse(self.destination.exists())
        self.command("approve", report["run_id"], expected=0)
        _, completed = self.command("run", "--approved", report["run_id"], expected=0)
        return completed


class ConfigTests(Sandbox):
    def test_drive_id_exclusions_validate_scope_ids_and_reason(self):
        self.config['source'] = 'Drive:'
        for value in ('id-A', [None], ['../unsafe'], ['id-A', 'id-A'], ['id-A\n']):
            with self.subTest(value=value), self.assertRaises(bg.BackupError):
                self.config['exclude_drive_ids'] = value
                self.cfg()
        self.config['exclude_drive_ids'] = ['id-A']
        for reason in (None, '', '   ', True):
            self.config['exclusion_reason'] = reason
            with self.subTest(reason=reason), self.assertRaises(bg.BackupError):
                self.cfg()
        self.config['exclusion_reason'] = 'Verified inaccessible'
        self.assertEqual(self.cfg()['exclude_drive_ids'], [{'id': 'id-A', 'reason': 'Verified inaccessible'}])
        self.config['drive_name_policy'] = 'block'
        with self.assertRaises(bg.BackupError):
            self.cfg()
        self.config.pop('drive_name_policy')
        self.config['source'] = str(self.source)
        with self.assertRaises(bg.BackupError):
            self.cfg()

    def test_individual_drive_exclusion_reasons_are_required_and_validated(self):
        self.config['source'] = 'Drive:'
        # A shared legacy reason must not hide a missing per-file reason.
        self.config['exclusion_reason'] = 'Legacy reason'
        invalid = [
            [{}], [{'id': 'id-A'}], [{'id': 'id-A', 'reason': ''}],
            [{'id': 'id-A', 'reason': '  '}], [{'id': 'id-A', 'reason': True}],
            [{'id': None, 'reason': 'Test'}], [{'id': '../bad', 'reason': 'Test'}],
            [{'id': 'id-A', 'reason': 'Test', 'typo': 1}],
            [{'id': 'id-A', 'reason': 'One'}, {'id': 'id-A', 'reason': 'Two'}],
            ['id-A', {'id': 'id-A', 'reason': 'Duplicate legacy ID'}],
        ]
        for exclusions in invalid:
            with self.subTest(exclusions=exclusions), self.assertRaises(bg.BackupError):
                self.config['exclude_drive_ids'] = exclusions
                self.cfg()
        self.config.pop('exclusion_reason')
        exclusions = [{'id': 'id-A', 'reason': 'Not accessible'},
                      {'id': 'id-B', 'reason': 'Temporary document'}]
        self.config['exclude_drive_ids'] = exclusions
        self.assertEqual(self.cfg()['exclude_drive_ids'], exclusions)

    def test_remote_names_follow_rclone_spaces_dots_and_punctuation(self):
        for name in ('GDrive bzimage.it', 'account+backup@example.org', '_archive', 'caffè 2'):
            with self.subTest(name=name):
                self.config['source'] = name + ':'
                self.assertEqual(self.cfg()['source'], name + ':')
                self.assertTrue(bg.remote(name + ':folder/file.txt'))
                self.assertEqual(bg.join(name + ':', 'folder'), name + ':folder')
        for name in ('-bad', ' bad', 'bad ', 'bad,name', 'bad/name'):
            with self.subTest(name=name), self.assertRaises(bg.BackupError):
                bg.peer(name + ':')

    def test_invalid_unknown_and_duplicate_keys(self):
        self.config["typo"] = True
        with self.assertRaises(bg.BackupError):
            self.cfg()
        self.config_path.write_text('{"job_id":"a","job_id":"b"}')
        with self.assertRaises(bg.BackupError):
            bg.load_config(self.config_path)

    def test_raw_requires_explicit_mirror_and_mount(self):
        self.config["mode"] = "raw"
        with self.assertRaises(bg.BackupError):
            self.cfg()
        self.config.update(destination_policy="mirror", destination_mount="/")
        self.assertEqual(self.cfg()["mode"], "raw")
        self.config["retention_days"] = 90
        with self.assertRaises(bg.BackupError):
            self.cfg()

    def test_overlap_and_relative_and_symlink(self):
        self.config["destination"] = str(self.source / "nested")
        with self.assertRaises(bg.BackupError):
            self.cfg()
        self.config["destination"] = "relative/path"
        with self.assertRaises(bg.BackupError):
            self.cfg()
        alias = self.base / "alias"
        alias.symlink_to(self.source)
        self.config["destination"] = str(alias)
        with self.assertRaises(bg.BackupError):
            self.cfg()

    def test_reject_nonfinite_invalid_notifications_and_thresholds(self):
        for change in ({"thresholds": {"deleted_files_pct_block": float("nan")}},
                       {"notifications": {"webhook": {"enabled": "yes"}}},
                       {"exclude": ["**"]}, {"verify": {"mode": "size"}},
                       {"thresholds": {"deleted_files_pct_block": 101}}):
            with self.subTest(change=change):
                saved = self.config.copy()
                self.config.update(change)
                with self.assertRaises(bg.BackupError):
                    self.cfg()
                self.config = saved


class InventoryTests(unittest.TestCase):
    def test_collision_diagnostics_distinguish_duplicates_case_and_unicode(self):
        for rows, kind, paths in (
            ([{"Path": "folder/file.txt", "IsDir": False, "ID": "first"},
              {"Path": "folder/file.txt", "IsDir": False, "ID": "second"}],
             "path duplicato", ("folder/file.txt", "first", "second")),
            ([{"Path": "Folder", "IsDir": True}, {"Path": "folder", "IsDir": True}],
             "maiuscole/minuscole", ("Folder", "folder")),
            ([{"Path": "café.txt", "IsDir": False}, {"Path": "cafe\u0301.txt", "IsDir": False}],
             "normalizzazione Unicode", ("café.txt", "cafe\u0301.txt")),
        ):
            with self.subTest(kind=kind), self.assertRaises(bg.BackupError) as failure:
                bg.normalize_inventory(rows)
            self.assertEqual(failure.exception.code, bg.SOURCE)
            self.assertIn(kind, str(failure.exception))
            for path in paths:
                self.assertIn(path, str(failure.exception))

    def test_collision_diagnostics_are_bounded_and_escape_control_characters(self):
        rows = [{"Path": "file\nname", "IsDir": False}] * 25
        with self.assertRaises(bg.BackupError) as failure:
            bg.normalize_inventory(rows)
        message = str(failure.exception)
        self.assertIn("prime 20 di 24", message)
        self.assertIn("file\\nname", message)
        self.assertNotIn("'file\nname'", message)

    def test_absent_metadata_google_docs_unicode(self):
        result = bg.normalize_inventory([{"Path": "caffè/report.docx", "IsDir": False, "Size": -1,
                                          "MimeType": "application/vnd.google-apps.document"}])
        self.assertIsNone(result["caffè/report.docx"]["size"])
        self.assertIsNone(result["caffè/report.docx"]["mtime"])
        self.assertEqual(result["caffè/report.docx"]["export"], "docx")

    def test_malformed_traversal_duplicate_case_collision(self):
        for rows in ({}, [{"Path": "../bad", "IsDir": False}],
                     [{"Path": "x", "IsDir": "false"}],
                     [{"Path": "x", "IsDir": False, "ModTime": "not-a-time"}],
                     [{"Path": "A", "IsDir": False}, {"Path": "a", "IsDir": False}],
                     [{"Path": "x", "IsDir": False}, {"Path": "x/y", "IsDir": False}]):
            with self.subTest(rows=rows), self.assertRaises(bg.BackupError):
                bg.normalize_inventory(rows)

    def test_missing_sizes_do_not_inflate_byte_reduction(self):
        a = {"known": item(100), "doc": item(None)}
        b = {"known": item(100)}
        self.assertEqual(bg.compare(a, b)["bytes_reduction_pct"], 0)
        self.assertEqual(bg.compare({}, b)["removed_pct"], 0)

    def test_rename_by_stable_id(self):
        delta = bg.compare({"old.txt": item(ident="id")}, {"new.txt": item(ident="id")})
        self.assertEqual(delta["renamed"], [["old.txt", "new.txt"]])


class ProgressTests(unittest.TestCase):
    def test_heartbeat_is_live_on_stderr_and_stops_when_operation_finishes(self):
        seen = threading.Event()

        class Recording(io.StringIO):
            def write(self, value):
                result = super().write(value)
                if "ancora in corso" in value:
                    seen.set()
                return result

        output, errors = io.StringIO(), Recording()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            progress = bg.Progress(interval=0.01)
            with progress.waiting("Scansione di prova"):
                self.assertTrue(seen.wait(2), "Heartbeat non emesso durante l'operazione")
            finished = errors.getvalue()
            progress.emit("Fine")
        self.assertEqual(output.getvalue(), "")
        self.assertIn("Scansione di prova…", finished)
        self.assertIn("ancora in corso", finished)
        self.assertTrue(errors.getvalue().endswith("Fine\n"))

    def test_quiet_suppresses_progress(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            progress = bg.Progress(quiet=True)
            progress.emit("Messaggio")
            with progress.waiting("Operazione"):
                pass
        self.assertEqual(errors.getvalue(), "")


class RuleTests(Sandbox):
    def test_percentage_boundary_and_absolute_or(self):
        cfg = self.cfg()
        before = {str(i): item() for i in range(100)}
        after = {str(i): item() for i in range(5, 100)}
        _, _, rules = bg.evaluate(before, after, before, cfg, [])
        self.assertNotIn("source_deletions", [r["code"] for r in rules])
        after.pop("5")
        _, _, rules = bg.evaluate(before, after, before, cfg, [])
        self.assertIn("source_deletions", [r["code"] for r in rules])
        cfg["thresholds"]["deleted_files_absolute_block"] = 1
        _, _, rules = bg.evaluate(before, {str(i): item() for i in range(2, 100)}, before, cfg, [])
        self.assertIn("source_deletions", [r["code"] for r in rules])

    def test_protected_empty_small_extensions_and_mad_zero(self):
        cfg = self.cfg()
        cfg["thresholds"]["protected_directories"] = ["important"]
        before = {"important/a.txt": item(9000, ident="id")}
        after = {"changed.lock": item(0, ident="id")}
        _, _, rules = bg.evaluate(before, after, before, cfg, [{"change_volume": 0}] * 7)
        codes = {r["code"] for r in rules}
        self.assertIn("protected_directory:important", codes)
        self.assertIn("extensions", codes)
        _, _, rules = bg.evaluate(before, {}, before, cfg, [])
        self.assertTrue(any(r["code"] == "empty_source" and not r["bypassable"] for r in rules))
        cfg["thresholds"]["history_mad_multiplier"] = 1
        _, _, rules = bg.evaluate(before, after, before, cfg, [{"change_volume": 0}] * 7)
        self.assertIn("historical_outlier", {r["code"] for r in rules})


@unittest.skipUnless(shutil.which("rclone"), "rclone non disponibile")
class IntegrationTests(Sandbox):
    def test_cli_progress_keeps_stdout_json_and_quiet_keeps_errors(self):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = bg.main(["--config", str(self.config_path), "dry-run"])
        self.assertEqual(code, bg.BLOCK)
        self.assertEqual(json.loads(output.getvalue())["status"], "preview")
        self.assertIn("Avvio dry-run", errors.getvalue())
        self.assertIn("Inventario completato", errors.getvalue())
        self.assertIn("Piano:", errors.getvalue())
        self.assertIn("Simulazione trasferimento", errors.getvalue())
        self.assertTrue(errors.getvalue().rstrip().endswith("RUN_ID: " + json.loads(output.getvalue())["run_id"]))
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = bg.main(["--config", str(self.config_path), "--quiet", "dry-run"])
        self.assertEqual(code, bg.BLOCK)
        self.assertEqual(json.loads(output.getvalue())["status"], "preview")
        self.assertEqual(errors.getvalue(), "")
        (self.source / "file.txt").unlink()
        (self.source / "link").symlink_to(self.base / "missing")
        with contextlib.redirect_stderr(errors):
            code = bg.main(["--config", str(self.config_path), "--quiet", "run"])
        self.assertEqual(code, bg.SOURCE)
        self.assertIn("Symlink", errors.getvalue())
        self.assertNotIn("Avvio", errors.getvalue())

    def test_bootstrap_incremental_versions_and_restore(self):
        self.initialize()
        self.command("run", expected=0)
        (self.source / "file.txt").write_text("second version\n")
        _, report = self.command("run", expected=bg.WARNING)
        archive = self.destination / "history" / report["run_id"] / "file.txt"
        self.assertEqual(archive.read_text(), "first version\n")
        self.assertEqual((self.destination / "current/file.txt").read_text(), "second version\n")
        restored = self.base / "restored"
        shutil.copytree(archive.parent, restored)
        self.assertEqual((restored / "file.txt").read_text(), "first version\n")
        self.command("verify", expected=0)

    def test_dry_run_writes_no_peer_data(self):
        _, report = self.command("dry-run", expected=bg.BLOCK)
        self.assertFalse(self.destination.exists())
        self.command("approve", report["run_id"], expected=0)
        self.command("run", "--approved", report["run_id"], expected=0)

    def test_approval_changed_source_destination_config_expired_reused_rejected(self):
        _, pending = self.command("run", expected=bg.BLOCK)
        self.command("approve", pending["run_id"], expected=0)
        (self.source / "extra").write_text("new")
        self.command("run", "--approved", pending["run_id"], expected=bg.BLOCK)
        self.assertFalse(self.destination.exists())
        self.initialize()
        self.command("run", "--approved", pending["run_id"], expected=bg.BLOCK)
        (self.source / "extra").unlink()
        _, pending = self.command("run", expected=bg.BLOCK)
        self.command("reject", pending["run_id"], expected=0)
        self.command("approve", pending["run_id"], expected=bg.BLOCK)

    def test_empty_source_unbypassable_and_preserves_baseline(self):
        self.initialize()
        baseline = (bg.state_root() / "test/baseline.json").read_bytes()
        (self.source / "file.txt").unlink()
        _, pending = self.command("run", expected=bg.BLOCK)
        self.command("approve", pending["run_id"], expected=bg.BLOCK)
        self.assertEqual((bg.state_root() / "test/baseline.json").read_bytes(), baseline)
        self.assertTrue((self.destination / "current/file.txt").exists())

    def test_partial_sync_never_promotes_or_retains(self):
        self.initialize()
        before = (bg.state_root() / "test/baseline.json").read_bytes()
        def partial(*args, **kwargs):
            (self.destination / "current/file.txt").write_text("partial")
            raise bg.BackupError("sync simulato interrotto", bg.TRANSFER)
        with patch.object(bg.Rclone, "sync", side_effect=partial), patch.object(bg.Job, "retention") as retention:
            self.command("run", expected=bg.TRANSFER)
            retention.assert_not_called()
        self.assertEqual((bg.state_root() / "test/baseline.json").read_bytes(), before)
        _, status = self.command("status", expected=0)
        self.assertFalse(status["data"]["data_valid"])

    def test_source_changes_during_sync_fail_verification(self):
        self.initialize()
        original = bg.Rclone.sync
        source = self.source
        def changed(instance, *args, **kwargs):
            original(instance, *args, **kwargs)
            (source / "late").write_text("changed")
        with patch.object(bg.Rclone, "sync", changed):
            self.command("run", expected=bg.VERIFY)
        self.assertFalse(bg.read_json(bg.state_root() / "test/status.json")["data_valid"])

    def test_symlinks_and_missing_mount_fail_without_sync(self):
        (self.source / "bad-link").symlink_to(self.base / "absent")
        self.command("run", expected=bg.SOURCE)
        (self.source / "bad-link").unlink()
        self.config["destination_mount"] = str(self.base)
        self.command("run", expected=bg.UNAVAILABLE)
        self.assertFalse(self.destination.exists())

    def test_exclusive_lock(self):
        cfg = self.cfg()
        job = bg.Job(cfg)
        with bg.locked(job.root / "operation.lock"):
            self.command("run", expected=bg.LOCKED)
            self.command("status", expected=0)
        self.assertFalse(self.destination.exists())

    def test_same_size_same_mtime_content_change_is_transferred(self):
        self.initialize()
        previous = (self.source / "file.txt").stat()
        (self.source / "file.txt").write_text("other version\n")
        os.utime(self.source / "file.txt", ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.command("run", expected=bg.WARNING)
        self.assertEqual((self.destination / "current/file.txt").read_text(), "other version\n")

    def test_pending_approval_destination_change_config_change_and_expiry(self):
        for change in ("destination", "config", "expiry"):
            with self.subTest(change=change):
                _, pending = self.command("run", expected=bg.BLOCK)
                self.command("approve", pending["run_id"], expected=0)
                if change == "destination":
                    (self.destination / "current").mkdir(parents=True)
                    (self.destination / "current/foreign").write_text("foreign data")
                elif change == "config":
                    self.config["thresholds"] = {"deleted_files_absolute_block": 99}
                else:
                    path = bg.state_root() / "test/runs" / (pending["run_id"] + ".json")
                    record = bg.read_json(path)
                    record["approval"]["expires_at"] = "2000-01-01T00:00:00+00:00"
                    bg.atomic_json(path, record)
                self.command("run", "--approved", pending["run_id"], expected=bg.BLOCK)
                self.assertFalse((self.destination / "current/file.txt").exists())

    def test_remote_destination_via_isolated_rclone_alias(self):
        config = self.base / "rclone.conf"
        cloud = self.base / "remote-storage"
        cloud.mkdir()
        config.write_text(f"[Cloud backup.example]\ntype = alias\nremote = {cloud}\n")
        self.config["destination"] = "Cloud backup.example:backups/gdrive"
        with patch.dict(os.environ, {"RCLONE_CONFIG": str(config)}):
            _, report = self.command("run", expected=bg.BLOCK)
            self.command("approve", report["run_id"], expected=0)
            self.command("run", "--approved", report["run_id"], expected=0)
            self.assertEqual((cloud / "backups/gdrive/current/file.txt").read_text(), "first version\n")

    def test_missing_remote_lists_available_names_without_provider_access(self):
        config = self.base / 'rclone.conf'
        config.write_text(f'[GDrive bzimage.it]\ntype = alias\nremote = {self.source}\n')
        self.config['source'] = 'gdrive:'
        with patch.dict(os.environ, {'RCLONE_CONFIG': str(config)}):
            _, error = self.command('dry-run', expected=bg.CONFIG)
        self.assertIn("'gdrive:' non configurato", error)
        self.assertIn('GDrive bzimage.it:', error)
        self.assertFalse(self.destination.exists())

    def test_known_provider_errors_are_explained_without_leaking_details(self):
        import subprocess
        instance = bg.Rclone(self.cfg())
        for diagnostic, expected in (
            (b'invalid_grant SECRET https://private/token', 'autenticazione'),
            (b'unknown flag: --option SECRET', 'non supportato'),
            (b'lookup private: no such host SECRET', 'DNS'),
            (b'permission denied SECRET', 'permessi'),
            (b"didn't find section in config file SECRET", 'remote non configurato'),
        ):
            with self.subTest(diagnostic=diagnostic), patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, b'', diagnostic)):
                with self.assertRaises(bg.BackupError) as failure:
                    instance.call(['backend', 'features', str(self.source)])
                self.assertIn(expected, str(failure.exception))
                self.assertNotIn('SECRET', str(failure.exception))
                self.assertNotIn('https://private', str(failure.exception))

    def test_missing_common_hash_uses_download_verification(self):
        self.initialize()
        job = bg.Job(self.cfg())
        sf, df = job.preflight()
        original_inventory = job.rclone.inventory
        def without_hashes(*args, **kwargs):
            inventory = original_inventory(*args, **kwargs)
            for entry in inventory.values():
                entry["hashes"] = {}
            return inventory
        with patch.object(job.rclone, "inventory", side_effect=without_hashes):
            source = job.rclone.inventory(self.source.as_posix())
            verification = job.rclone.verify(self.source.as_posix(), job.target(), source, sf, df)
        self.assertEqual(verification["download_checked"], 1)
        self.assertEqual(verification["size_only"], 0)

    def test_backend_without_empty_directory_support_blocks_before_sync(self):
        (self.source / "empty").mkdir()
        original = bg.Rclone.features
        def no_empty(instance, path):
            result = original(instance, path)
            result["Features"]["CanHaveEmptyDirectories"] = False
            return result
        with patch.object(bg.Rclone, "features", no_empty), patch.object(bg.Rclone, "sync") as sync:
            _, pending = self.command("run", expected=bg.BLOCK)
            self.command("approve", pending["run_id"], expected=bg.BLOCK)
            sync.assert_not_called()

    def test_unattended_bootstrap_cannot_adopt_existing_destination(self):
        self.config["bootstrap_requires_approval"] = False
        (self.destination / "current").mkdir(parents=True)
        (self.destination / "current/foreign").write_text("foreign")
        self.command("run", expected=bg.BLOCK)
        self.assertEqual((self.destination / "current/foreign").read_text(), "foreign")

    def test_remote_scan_failure_and_transfer_failure_codes(self):
        cfg = self.cfg()
        instance = bg.Rclone(cfg)
        import subprocess
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"[]", b"SECRET")):
            with self.assertRaises(bg.BackupError) as failure:
                instance.inventory(str(self.source))
            self.assertEqual(failure.exception.code, bg.SOURCE)
            self.assertNotIn("SECRET", str(failure.exception))
            with self.assertRaises(bg.BackupError) as failure:
                instance.sync(str(self.source), str(self.destination), None, 0)
            self.assertEqual(failure.exception.code, bg.TRANSFER)

    def test_rclone_environment_does_not_inject_filters_or_delete_options(self):
        import subprocess
        instance = bg.Rclone(self.cfg())
        with patch.dict(os.environ, {"RCLONE_EXCLUDE": "**", "RCLONE_DELETE_EXCLUDED": "true", "RCLONE_CONFIG_CLOUD_TOKEN": "secret"}), patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"[]", b"")) as run:
            instance.call(["lsjson", str(self.source)])
            environment = run.call_args.kwargs["env"]
            self.assertNotIn("RCLONE_EXCLUDE", environment)
            self.assertNotIn("RCLONE_DELETE_EXCLUDED", environment)
            self.assertEqual(environment["RCLONE_CONFIG_CLOUD_TOKEN"], "secret")

    def test_local_alias_cannot_hide_overlap_or_symlinks(self):
        config = self.base / "rclone.conf"
        config.write_text(f"[cloud]\ntype = alias\nremote = {self.source}\n")
        self.config["destination"] = "cloud:nested"
        with patch.dict(os.environ, {"RCLONE_CONFIG": str(config)}):
            self.command("run", expected=bg.CONFIG)
        self.assertFalse((self.source / "nested").exists())

    def test_scan_failure_does_not_modify_data_or_baseline(self):
        self.initialize()
        previous = (bg.state_root() / "test/baseline.json").read_bytes()
        with patch.object(bg.Rclone, "inventory", side_effect=bg.BackupError("scansione incompleta", bg.SOURCE)), patch.object(bg.Rclone, "sync") as sync:
            self.command("run", expected=bg.SOURCE)
            sync.assert_not_called()
        self.assertEqual((bg.state_root() / "test/baseline.json").read_bytes(), previous)

    def test_directory_spaces_unicode_and_extra_empty_directory(self):
        (self.source / "directory vuota").mkdir()
        (self.source / "caffè").mkdir()
        (self.source / "caffè/lettera uno.txt").write_text("unicode")
        self.initialize()
        (self.destination / "current/extra-empty").mkdir()
        self.command("run", expected=0)
        self.assertFalse((self.destination / "current/extra-empty").exists())

    def test_raw_mirrors_entire_tree_without_retention_and_producer_dirty_blocks(self):
        self.initialize()
        producer_cfg = self.config.copy()
        primary = self.destination
        self.config = {"schema_version": 1, "job_id": "replica", "mode": "raw", "source": str(primary),
                       "destination": str(self.base / "external"), "destination_policy": "mirror", "destination_mount": "/",
                       "source_job_id": "test", "min_free_bytes": 0}
        self.destination = self.base / "external"
        self.initialize()
        (self.destination / "extra.txt").write_text("obsolete")
        _, pending = self.command("run", expected=bg.BLOCK)
        self.command("approve", pending["run_id"], expected=0)
        with patch.object(bg.Job, "retention", side_effect=AssertionError("raw retention")):
            self.command("run", "--approved", pending["run_id"], expected=0)
        self.assertFalse((self.destination / "extra.txt").exists())
        self.assertFalse((self.destination / "current/current").exists())
        status = bg.read_json(bg.state_root() / "test/status.json")
        status["data_valid"] = False
        bg.atomic_json(bg.state_root() / "test/status.json", status)
        self.command("run", expected=bg.SOURCE)
        self.assertEqual(producer_cfg["job_id"], "test")

    def test_retention_uses_archive_time_and_rejects_tampering(self):
        self.initialize()
        (self.source / "file.txt").write_text("new contents, longer than the original")
        _, report = self.command("run", expected=bg.WARNING)
        job = bg.Job(self.cfg())
        self.assertEqual(job.retention(preview=True), [])
        manifest_path = job.file("archives/" + report["run_id"] + ".json")
        manifest = bg.read_json(manifest_path)
        manifest["archived_at"] = "2000-01-01T00:00:00+00:00"
        bg.atomic_json(manifest_path, manifest)
        self.assertEqual(len(job.retention(preview=True)), 1)
        archive = self.destination / "history" / report["run_id"]
        (archive / "file.txt").write_text("tampered")
        with self.assertRaises(bg.BackupError):
            job.retention()
        self.assertTrue(archive.exists())

    def test_retention_deletes_only_recognized_archive_after_success(self):
        self.initialize()
        (self.source / "file.txt").write_text("updated contents, longer than the original")
        _, report = self.command("run", expected=bg.WARNING)
        job = bg.Job(self.cfg())
        manifest_path = job.file("archives/" + report["run_id"] + ".json")
        manifest = bg.read_json(manifest_path)
        manifest["archived_at"] = "2000-01-01T00:00:00+00:00"
        bg.atomic_json(manifest_path, manifest)
        unknown = self.destination / "history/unrecognized"
        unknown.mkdir()
        (unknown / "keep").write_text("keep")
        self.command("run", expected=0)
        self.assertFalse((self.destination / "history" / report["run_id"]).exists())
        self.assertTrue((unknown / "keep").exists())


class NotificationTests(Sandbox):
    def test_webhook_failure_records_no_secrets(self):
        self.config["notifications"] = {"success": True, "webhook": {"enabled": True, "url_env": "TEST_HOOK"}}
        job = bg.Job(self.cfg())
        with patch.dict(os.environ, {"TEST_HOOK": "https://example.invalid/SECRET"}), patch("urllib.request.OpenerDirector.open", side_effect=OSError("SECRET")):
            self.assertEqual(job.notify("completed", 0), bg.NOTIFY)
            self.assertEqual(job.notify("failed", bg.SOURCE), bg.SOURCE)
        self.assertNotIn("SECRET", job.file("logs/events.jsonl").read_text())

    def test_smtp_failure_is_distinct_and_no_password_logging(self):
        self.config["notifications"] = {"success": True, "email": {"enabled": True, "host": "localhost", "from": "a@example.test", "to": "b@example.test"}}
        job = bg.Job(self.cfg())
        with patch("smtplib.SMTP", side_effect=OSError("SECRET")):
            self.assertEqual(job.notify("completed", 0), bg.NOTIFY)
        self.assertNotIn("SECRET", job.file("logs/events.jsonl").read_text())


if __name__ == "__main__":
    unittest.main()
