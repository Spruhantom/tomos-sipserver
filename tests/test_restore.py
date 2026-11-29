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


if __name__ == "__main__":
    unittest.main()
