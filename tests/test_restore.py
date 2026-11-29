import importlib.util
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tomos_sipserver import restore


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self._real_geteuid = os.geteuid
        restore.os.geteuid = lambda: 0

    def tearDown(self):
        restore.os.geteuid = self._real_geteuid

    def _backup(self, directory: Path) -> Path:
        import hashlib, io, json, tarfile
        db = directory / "extensions.db"
        connection = sqlite3.connect(db)
        connection.execute("CREATE TABLE extensions (extension TEXT)")
        connection.execute("INSERT INTO extensions VALUES ('100')")
        connection.commit()
        connection.close()
        payload = db.read_bytes()
        manifest = {"format": 1, "created_at": "test", "files": [
            {"name": "extensions.db", "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}
        ]}
        archive = directory / "backup.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            raw = json.dumps(manifest).encode()
            info = tarfile.TarInfo("manifest.json"); info.size = len(raw)
            bundle.addfile(info, io.BytesIO(raw))
            info = tarfile.TarInfo("payload"); info.type = tarfile.DIRTYPE
            bundle.addfile(info)
            info = tarfile.TarInfo("payload/extensions.db"); info.size = len(payload)
            bundle.addfile(info, io.BytesIO(payload))
        return archive

    def test_restore_stages_verified_database_and_restarts_only_active_services(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"; root.mkdir()
            archive = self._backup(Path(temp))
            events = []
            def control(action, service):
                events.append((action, service))
                return action == "is-active" and service == "asterisk.service"
            result = restore.restore_archive(archive, root=root, service_control=control,
                                             validator=lambda _root: None)
            self.assertEqual(result["restored"], ["extensions.db"])
            db = sqlite3.connect(root / "var/lib/tomos-sipserver/extensions.db")
            self.assertEqual(db.execute("SELECT extension FROM extensions").fetchone()[0], "100")
            self.assertIn(("stop", "asterisk.service"), events)
            self.assertIn(("start", "asterisk.service"), events)
            self.assertNotIn(("start", "tomos-sipserver-api.service"), events)

    def test_failed_validation_rolls_back_existing_file_and_restarts_service(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"; root.mkdir()
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original bytes")
            archive = self._backup(Path(temp))
            events = []
            def control(action, service):
                events.append((action, service))
                return action == "is-active" and service == "asterisk.service"
            def fail(_root):
                raise RuntimeError("validation failed")
            with self.assertRaisesRegex(RuntimeError, "validation failed"):
                restore.restore_archive(archive, root=root, service_control=control, validator=fail)
            self.assertEqual(target.read_bytes(), b"original bytes")
            self.assertIn(("start", "asterisk.service"), events)

    def test_restore_rejects_symlink_target_before_stopping_services(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"; root.mkdir()
            archive = self._backup(Path(temp))
            outside = Path(temp) / "outside.db"
            outside.write_bytes(b"must not be touched")
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.symlink_to(outside)
            events = []
            def control(action, service):
                events.append((action, service))
                return action == "is-active"
            with self.assertRaisesRegex(ValueError, "regular file"):
                restore.restore_archive(archive, root=root, service_control=control,
                                        validator=lambda _root: None)
            self.assertEqual(outside.read_bytes(), b"must not be touched")
            self.assertFalse(any(action in {"stop", "start"} for action, _ in events))

    def test_restore_rejects_symlinked_parent_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"; root.mkdir()
            archive = self._backup(Path(temp))
            outside = Path(temp) / "outside"; outside.mkdir()
            (root / "var").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "path contains a symlink"):
                restore.restore_archive(archive, root=root, service_control=lambda *_: True,
                                        validator=lambda _root: None)

    def test_restore_requires_root(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = self._backup(Path(temp))
            original = os.geteuid
            try:
                os.geteuid = lambda: 1000
                with self.assertRaises(PermissionError):
                    restore.restore_archive(archive)
            finally:
                os.geteuid = original



    def test_service_start_failure_stops_started_services_before_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"; root.mkdir()
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original bytes")
            archive = self._backup(Path(temp))
            events = []
            failed_once = {"value": False}

            def control(action, service):
                events.append((action, service))
                if action == "is-active":
                    return True
                if action == "start" and service == "tomos-sipserver.service" and not failed_once["value"]:
                    failed_once["value"] = True
                    raise RuntimeError("simulated service start failure")
                return True

            with self.assertRaisesRegex(RuntimeError, "simulated service start failure"):
                restore.restore_archive(archive, root=root, service_control=control,
                                        validator=lambda _root: None)

            self.assertEqual(target.read_bytes(), b"original bytes")
            # Asterisk was started with the candidate restore, so it must be
            # stopped before the old files are put back and then restarted.
            asterisk_start = events.index(("start", "asterisk.service"))
            rollback_stop = events.index(("stop", "asterisk.service"), asterisk_start + 1)
            rollback_restart = events.index(("start", "asterisk.service"), rollback_stop + 1)
            self.assertLess(asterisk_start, rollback_stop)
            self.assertLess(rollback_stop, rollback_restart)

    def test_service_stop_failure_aborts_before_any_file_is_modified(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"; root.mkdir()
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original bytes")
            archive = self._backup(Path(temp))
            events = []

            def control(action, service):
                events.append((action, service))
                if action == "is-active":
                    return service == "asterisk.service"
                if action == "stop" and service == "asterisk.service":
                    raise RuntimeError("simulated stop failure")
                return True

            with self.assertRaisesRegex(RuntimeError, "simulated stop failure"):
                restore.restore_archive(archive, root=root, service_control=control,
                                        validator=lambda _root: None)

            self.assertEqual(target.read_bytes(), b"original bytes")
            self.assertNotIn(("start", "asterisk.service"), events)

    def test_failed_rollback_stop_does_not_overwrite_files_under_running_service(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"; root.mkdir()
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original bytes")
            archive = self._backup(Path(temp))
            events = []

            def control(action, service):
                events.append((action, service))
                if action == "is-active":
                    return True
                if action == "start" and service == "tomos-sipserver.service":
                    raise RuntimeError("simulated later start failure")
                if action == "stop" and service == "asterisk.service" and (
                    ("start", "asterisk.service") in events
                ):
                    raise RuntimeError("simulated rollback stop failure")
                return True

            with self.assertRaisesRegex(RuntimeError, "rollback actions also failed"):
                restore.restore_archive(archive, root=root, service_control=control,
                                        validator=lambda _root: None)

            # The candidate database remains in place rather than being
            # replaced while Asterisk may still be using the restored config.
            self.assertNotEqual(target.read_bytes(), b"original bytes")
            # API was started earlier in the restore sequence; after the
            # failed rollback stop, no previously stopped service is restarted.
            rollback_stop = events.index(("stop", "asterisk.service"), events.index(("start", "asterisk.service")) + 1)
            self.assertFalse(any(action == "start" for action, _ in events[rollback_stop + 1:]))
            self.assertIn(("stop", "tomos-sipserver-api.service"), events)


    def test_restore_preserves_inactive_services_without_live_asterisk_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            archive = self._backup(Path(temp))
            events = []

            def control(action, service):
                events.append((action, service))
                return False if action == "is-active" else True

            def should_not_validate(_root):
                raise AssertionError("live validation must not run when Asterisk was inactive")

            result = restore.restore_archive(
                archive, root=root, service_control=control, validator=should_not_validate
            )

            self.assertEqual(result["restored"], ["extensions.db"])
            self.assertFalse(any(action in {"stop", "start"} for action, _ in events))
            self.assertTrue(all(action == "is-active" for action, _ in events))


    def test_restore_stages_payload_without_reading_entire_files_into_memory(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            archive = self._backup(Path(temp))
            events = []

            def control(action, service):
                events.append((action, service))
                return False if action == "is-active" else True

            # The restore path must use bounded streaming, not Path.read_bytes().
            with patch.object(Path, "read_bytes", side_effect=AssertionError(
                    "restore must not load whole files into memory")):
                result = restore.restore_archive(
                    archive, root=root, service_control=control,
                    validator=lambda _root: None
                )
            self.assertEqual(result["restored"], ["extensions.db"])
            self.assertTrue((root / "var/lib/tomos-sipserver/extensions.db").is_file())


    def test_descriptor_relative_restore_rejects_symlinked_parent(self):
        import shutil
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            outside = Path(temp) / "outside"
            outside.mkdir()
            (root / "var").symlink_to(outside, target_is_directory=True)
            source = Path(temp) / "candidate"
            source.write_bytes(b"candidate")
            with self.assertRaises(OSError):
                restore._safe_atomic_copy(
                    root, Path("var/lib/tomos-sipserver/extensions.db"),
                    source, None, None, 0o600
                )
            self.assertEqual(list(outside.iterdir()), [])

    def test_descriptor_relative_restore_rejects_symlink_leaf(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            outside = Path(temp) / "outside"
            outside.write_bytes(b"must remain unchanged")
            target_parent = root / "var/lib/tomos-sipserver"
            target_parent.mkdir(parents=True)
            (target_parent / "extensions.db").symlink_to(outside)
            source = Path(temp) / "candidate"
            source.write_bytes(b"candidate")
            with self.assertRaisesRegex(ValueError, "regular file"):
                restore._safe_atomic_copy(
                    root, Path("var/lib/tomos-sipserver/extensions.db"),
                    source, None, None, 0o600
                )
            self.assertEqual(outside.read_bytes(), b"must remain unchanged")

    def test_rollback_restores_file_after_atomic_install_failure(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original bytes")
            archive = self._backup(Path(temp))
            control = lambda action, _service: action == "is-active"
            real_copy = restore._safe_atomic_copy
            calls = {"count": 0}

            def fail_second_install(root_arg, relative, source, owner, group, mode):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise OSError("simulated install failure")
                return real_copy(root_arg, relative, source, owner, group, mode)

            with patch.object(restore, "_safe_atomic_copy", side_effect=fail_second_install):
                with self.assertRaisesRegex(OSError, "simulated install failure"):
                    restore.restore_archive(
                        archive, root=root, service_control=control,
                        validator=lambda _root: None
                    )
            self.assertEqual(target.read_bytes(), b"original bytes")


    def test_staging_disk_full_aborts_before_services_or_live_files_change(self):
        import errno
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original bytes")
            archive = self._backup(Path(temp))
            events = []
            def control(action, service):
                events.append((action, service))
                return action == "is-active"
            real_open = Path.open
            def fail_staged_write(path, mode="r", *args, **kwargs):
                if path.parent.name == "staged" and mode == "xb":
                    raise OSError(errno.ENOSPC, "simulated disk full")
                return real_open(path, mode, *args, **kwargs)
            with patch.object(Path, "open", fail_staged_write):
                with self.assertRaises(OSError):
                    restore.restore_archive(archive, root=root, service_control=control,
                                            validator=lambda _root: None)
            self.assertEqual(target.read_bytes(), b"original bytes")
            self.assertFalse(any(action in {"stop", "start"} for action, _ in events))

    def test_rollback_snapshot_disk_full_aborts_before_services_stop(self):
        import errno
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            target = root / "var/lib/tomos-sipserver/extensions.db"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original bytes")
            archive = self._backup(Path(temp))
            events = []
            def control(action, service):
                events.append((action, service))
                return action == "is-active"
            with patch.object(restore, "_safe_snapshot",
                              side_effect=OSError(errno.ENOSPC, "simulated snapshot disk full")):
                with self.assertRaises(OSError):
                    restore.restore_archive(archive, root=root, service_control=control,
                                            validator=lambda _root: None)
            self.assertEqual(target.read_bytes(), b"original bytes")
            self.assertFalse(any(action in {"stop", "start"} for action, _ in events))

    def test_atomic_install_write_failure_keeps_old_target_and_cleans_temp_file(self):
        import errno
        from unittest.mock import patch
        import shutil
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            parent = root / "var/lib/tomos-sipserver"
            parent.mkdir(parents=True)
            target = parent / "extensions.db"
            target.write_bytes(b"original bytes")
            source = Path(temp) / "candidate"
            source.write_bytes(b"candidate bytes")
            def partial_then_full(source_stream, destination_stream, length=0):
                destination_stream.write(b"partial")
                raise OSError(errno.ENOSPC, "simulated disk full during install")
            with patch.object(shutil, "copyfileobj", side_effect=partial_then_full):
                with self.assertRaises(OSError):
                    restore._safe_atomic_copy(
                        root, Path("var/lib/tomos-sipserver/extensions.db"),
                        source, None, None, 0o600
                    )
            self.assertEqual(target.read_bytes(), b"original bytes")
            self.assertEqual(list(parent.iterdir()), [target])


    def test_restore_temporary_workdir_is_cleaned_after_staging_failure(self):
        from unittest.mock import patch
        real_temporary_directory = tempfile.TemporaryDirectory
        workdirs = []
        class TrackingTemporaryDirectory:
            def __init__(self, *args, **kwargs):
                self._inner = real_temporary_directory(*args, **kwargs)
                self.name = self._inner.name
                workdirs.append(Path(self.name))
            def __enter__(self):
                return self._inner.__enter__()
            def __exit__(self, *args):
                return self._inner.__exit__(*args)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            archive = self._backup(Path(temp))
            with patch.object(restore.tempfile, "TemporaryDirectory",
                              TrackingTemporaryDirectory):
                with patch.object(restore, "_safe_snapshot",
                                  side_effect=OSError("simulated snapshot failure")):
                    with self.assertRaisesRegex(OSError, "simulated snapshot failure"):
                        restore.restore_archive(
                            archive, root=root,
                            service_control=lambda action, _service: action == "is-active",
                            validator=lambda _root: None
                        )
            self.assertEqual(len(workdirs), 1)
            self.assertFalse(workdirs[0].exists())


    def test_real_backup_archive_round_trips_through_restore(self):
        import importlib.machinery
        import importlib.util
        from unittest.mock import patch
        script = Path(__file__).resolve().parents[1] / "scripts" / "tomos-sipserver-backup"
        loader = importlib.machinery.SourceFileLoader("test_tomos_backup_roundtrip", str(script))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        backup = importlib.util.module_from_spec(spec)
        loader.exec_module(backup)

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source_db = base / "source.db"
            connection = sqlite3.connect(source_db)
            connection.execute("CREATE TABLE extensions (extension TEXT)")
            connection.execute("INSERT INTO extensions VALUES ('120')")
            connection.commit()
            connection.close()
            source_config = base / "pjsip.conf"
            source_config.write_text("[transport-udp]\\ntype=transport\\nbind=0.0.0.0:5060\\n")
            archive_dir = base / "backups"
            archive_dir.mkdir()
            backup_files = {
                "extensions.db": source_db,
                "pjsip.conf": source_config,
            }
            with patch.object(backup, "FILES", backup_files), patch.object(
                backup, "CDR_DB", base / "missing-cdr.db"
            ):
                archive = backup.build_archive(archive_dir)
                manifest = backup.verify_archive(archive)
            self.assertEqual({item["name"] for item in manifest["files"]},
                             {"extensions.db", "pjsip.conf"})

            restore_root = base / "restore-root"
            restore_root.mkdir()
            result = restore.restore_archive(
                archive,
                root=restore_root,
                service_control=lambda action, _service: action == "is-active",
                validator=lambda _root: None,
            )
            self.assertEqual(result["restored"], ["extensions.db", "pjsip.conf"])
            restored_db = sqlite3.connect(restore_root / "var/lib/tomos-sipserver/extensions.db")
            try:
                self.assertEqual(
                    restored_db.execute("SELECT extension FROM extensions").fetchone()[0],
                    "120",
                )
                self.assertEqual(restored_db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            finally:
                restored_db.close()
            self.assertEqual(
                (restore_root / "etc/asterisk/pjsip.conf").read_text(),
                source_config.read_text(),
            )


if __name__ == "__main__":
    unittest.main()
