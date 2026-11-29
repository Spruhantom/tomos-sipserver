"""Verified, staged and rollback-capable TomOS SIP Server restore engine."""
from __future__ import annotations
import hashlib
import importlib.machinery
import importlib.util
import os
import pwd
import grp
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path

TARGETS = {
    "extensions.db": ("/var/lib/tomos-sipserver/extensions.db", "tomos", "tomos", 0o600, "sqlite"),
    "api.env": ("/etc/tomos-sipserver/api.env", "root", "tomos", 0o640, "file"),
    "trunk.json": ("/etc/tomos-sipserver/trunk.json", "root", "root", 0o600, "json"),
    "pjsip.conf": ("/etc/asterisk/pjsip.conf", "root", "asterisk", 0o640, "file"),
    "extensions.conf": ("/etc/asterisk/extensions.conf", "root", "asterisk", 0o640, "file"),
    "http.conf": ("/etc/asterisk/http.conf", "root", "asterisk", 0o640, "file"),
    "rtp.conf": ("/etc/asterisk/rtp.conf", "root", "asterisk", 0o640, "file"),
    "sccp.conf": ("/etc/asterisk/sccp.conf", "root", "asterisk", 0o640, "file"),
    "tomos-sccp-devices.conf": ("/etc/asterisk/tomos-sccp-devices.conf", "root", "asterisk", 0o640, "file"),
    "cdr.db": ("/var/lib/tomos-sipserver/cdr/cdr.db", "root", "tomos-cdr", 0o660, "sqlite"),
}
SERVICES = ("tomos-sipserver-api.service", "asterisk.service", "tomos-sipserver.service")


def _verify_archive(archive: Path) -> dict:
    script = Path(__file__).resolve().parents[1] / "scripts" / "tomos-sipserver-backup"
    loader = importlib.machinery.SourceFileLoader("tomos_backup_verify", str(script))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = module
    loader.exec_module(module)
    return module.verify_archive(archive)



def _assert_safe_target(path: Path, root: Path) -> None:
    """Reject symlink traversal and non-regular restore targets."""
    root = Path(os.path.abspath(root))
    if root.is_symlink():
        raise ValueError("Restore root must not be a symlink")
    try:
        root_mode = root.lstat().st_mode
    except FileNotFoundError:
        raise ValueError("Restore root does not exist") from None
    import stat
    if not stat.S_ISDIR(root_mode):
        raise ValueError("Restore root must be a directory")
    relative = path.relative_to(root)
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise ValueError("Restore target path contains a symlink")
        if not stat.S_ISDIR(mode):
            raise ValueError("Restore target parent is not a directory")
    try:
        target_mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(target_mode) or not stat.S_ISREG(target_mode):
        raise ValueError("Restore target must be a regular file, not a symlink or special file")


def _sqlite_ok(path: Path) -> None:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = db.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise ValueError("SQLite integrity check failed")
    finally:
        db.close()


def _open_parent_fd(root: Path, relative: Path, create: bool = False) -> tuple[int, str]:
    """Open a target parent using dirfds and O_NOFOLLOW for every component."""
    import stat
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    current_fd = root_fd
    try:
        for part in relative.parts[:-1]:
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                  dir_fd=current_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o755, dir_fd=current_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                  dir_fd=current_fd)
            if current_fd == root_fd:
                os.close(root_fd)
                root_fd = -1
            else:
                os.close(current_fd)
            current_fd = next_fd
        # Confirm the leaf name is either absent or a regular file, never a link.
        try:
            leaf = os.stat(relative.parts[-1], dir_fd=current_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(leaf.st_mode):
                raise ValueError("Restore target must be a regular file, not a symlink or special file")
        return current_fd, relative.parts[-1]
    except Exception:
        if current_fd != root_fd:
            os.close(current_fd)
        if root_fd >= 0:
            os.close(root_fd)
        raise


def _safe_snapshot(root: Path, relative: Path, destination: Path) -> tuple[bool, int | None]:
    """Copy an existing target through a no-follow descriptor into rollback storage."""
    import shutil
    import stat
    try:
        parent_fd, name = _open_parent_fd(root, relative)
    except FileNotFoundError:
        return False, None
    try:
        try:
            source_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
        except FileNotFoundError:
            return False, None
        try:
            info = os.fstat(source_fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Restore target must be a regular file")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(source_fd, "rb", closefd=False) as source, destination.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            return True, info.st_mode & 0o777
        finally:
            os.close(source_fd)
    finally:
        os.close(parent_fd)


def _safe_atomic_copy(root: Path, relative: Path, source: Path,
                      owner: str | None, group: str | None, mode: int) -> None:
    """Install a staged file relative to pinned directory descriptors."""
    import secrets
    import shutil
    parent_fd, name = _open_parent_fd(root, relative, create=True)
    temp_name = ".tomos-restore-" + secrets.token_hex(12)
    temp_fd = None
    try:
        temp_fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=parent_fd)
        with os.fdopen(temp_fd, "wb") as output, source.open("rb") as input_file:
            temp_fd = None
            shutil.copyfileobj(input_file, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
            if owner is not None and group is not None:
                os.fchown(output.fileno(), pwd.getpwnam(owner).pw_uid,
                          grp.getgrnam(group).gr_gid)
            os.fchmod(output.fileno(), mode)
        os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    except Exception:
        if temp_fd is not None:
            os.close(temp_fd)
        try:
            os.unlink(temp_name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(parent_fd)


def _safe_unlink(root: Path, relative: Path) -> None:
    try:
        parent_fd, name = _open_parent_fd(root, relative)
    except FileNotFoundError:
        return
    try:
        try:
            os.unlink(name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(parent_fd)


def _atomic_write(path: Path, data: bytes, owner: str, group: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".tomos-restore-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temp_name, pwd.getpwnam(owner).pw_uid, grp.getgrnam(group).gr_gid)
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _systemctl(action: str, service: str) -> bool:
    if action == "is-active":
        result = subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", service], check=False)
        return result.returncode == 0
    subprocess.run(["/usr/bin/systemctl", action, service], check=True, timeout=60)
    return True


def _validate_live(root: Path) -> None:
    if root != Path("/"):
        return
    for command in ("core show version", "pjsip reload", "dialplan reload"):
        result = subprocess.run(["/usr/sbin/asterisk", "-rx", command],
                                check=False, capture_output=True, text=True, timeout=20)
        output = (result.stdout + result.stderr).strip()
        if result.returncode or "Unable to connect" in output or "No such command" in output:
            raise RuntimeError("Asterisk restore validation failed")


def restore_archive(archive: Path, root: Path = Path("/"), service_control=None,
                    validator=None) -> dict:
    if os.geteuid() != 0:
        raise PermissionError("Restore must run as root")
    import json
    import shutil

    # Keep both candidate files and rollback snapshots on disk. The archive
    # verifier has already enforced the 1 GiB/member and 2 GiB aggregate caps.
    with tempfile.TemporaryDirectory(prefix="tomos-sip-restore-") as temporary:
        work = Path(temporary)
        staged_dir = work / "staged"
        rollback_dir = work / "rollback"
        staged_dir.mkdir(mode=0o700)
        rollback_dir.mkdir(mode=0o700)
        manifest = _verify_archive(archive)
        staged: dict[str, Path] = {}
        total_staged = 0
        with tarfile.open(archive, "r:gz") as bundle:
            for entry in manifest["files"]:
                name = entry["name"]
                meta = TARGETS.get(name)
                if meta is None:
                    raise ValueError("Backup contains an unsupported restore target")
                expected_size = entry["size"]
                if (not isinstance(expected_size, int) or isinstance(expected_size, bool)
                        or expected_size < 0 or expected_size > 1024 * 1024 * 1024):
                    raise ValueError("Backup payload exceeds the restore size limit")
                total_staged += expected_size
                if total_staged > 2 * 1024 * 1024 * 1024:
                    raise ValueError("Backup payload exceeds the aggregate restore size limit")
                member = bundle.getmember("payload/" + name)
                stream = bundle.extractfile(member)
                if stream is None:
                    raise ValueError("Backup payload could not be read")
                destination = staged_dir / name
                digest = hashlib.sha256()
                actual_size = 0
                with destination.open("xb") as output:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        actual_size += len(chunk)
                        if actual_size > expected_size or actual_size > 1024 * 1024 * 1024:
                            raise ValueError("Backup changed during restore")
                        digest.update(chunk)
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                if actual_size != expected_size or digest.hexdigest() != entry["sha256"]:
                    raise ValueError("Backup changed during restore")
                if meta[4] == "sqlite":
                    _sqlite_ok(destination)
                elif meta[4] == "json":
                    if actual_size > 1024 * 1024:
                        raise ValueError("Trunk configuration exceeds the size limit")
                    parsed = json.loads(destination.read_text(encoding="utf-8"))
                    if not isinstance(parsed, dict) or set(parsed) != {
                        "host", "username", "password", "port", "transport", "enabled", "outbound_caller_id"
                    }:
                        raise ValueError("Trunk configuration is invalid")
                    if parsed.get("enabled") is not False:
                        raise ValueError("Restored trunk must remain disabled")
                staged[name] = destination

        if "extensions.db" not in staged:
            raise ValueError("Backup does not contain the TomOS extension database")
        paths = {name: root / TARGETS[name][0].lstrip("/") for name in staged}
        for path in paths.values():
            _assert_safe_target(path, root)

        # Snapshot old files to disk in bounded chunks before stopping services.
        root_path = Path(os.path.abspath(root))
        previous = {}
        for name, path in paths.items():
            relative = Path(TARGETS[name][0].lstrip("/"))
            snapshot = rollback_dir / name
            exists, old_mode = _safe_snapshot(root_path, relative, snapshot)
            previous[name] = (snapshot if exists else None, old_mode)

        control = service_control or _systemctl
        validate = validator or _validate_live
        pre_restore_backup = None
        if root == Path("/"):
            script = Path(__file__).resolve().parents[1] / "scripts" / "tomos-sipserver-backup"
            loader = importlib.machinery.SourceFileLoader("tomos_backup_snapshot", str(script))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            module = importlib.util.module_from_spec(spec)
            import sys
            sys.modules[spec.name] = module
            loader.exec_module(module)
            pre_restore_backup = str(module.build_archive(Path("/var/backups/tomos-sipserver/pre-restore")))

        was_active = {}
        stopped = []
        started = []
        modified = []
        try:
            for service in SERVICES:
                was_active[service] = bool(control("is-active", service))
            for service in SERVICES:
                if was_active[service]:
                    control("stop", service)
                    stopped.append(service)
            for name, source in staged.items():
                path = paths[name]
                owner, group, mode = TARGETS[name][1:4]
                # Record before writing because a failed write can be partial.
                modified.append(name)
                relative = Path(TARGETS[name][0].lstrip("/"))
                if root == Path("/"):
                    _safe_atomic_copy(root_path, relative, source, owner, group, mode)
                else:
                    _safe_atomic_copy(root_path, relative, source, None, None, mode)

            # Live Asterisk validation is only possible after restarting it.
            if "asterisk.service" in stopped:
                control("start", "asterisk.service")
                started.append("asterisk.service")
                validate(root)
            for service in stopped:
                if service != "asterisk.service":
                    control("start", service)
                    started.append(service)
            return {"restored": sorted(staged), "services_restarted": stopped,
                    "pre_restore_backup": pre_restore_backup}
        except Exception:
            rollback_errors = []
            rollback_blocked = False
            for service in reversed(started):
                try:
                    control("stop", service)
                except Exception as error:
                    rollback_errors.append(type(error).__name__)
                    rollback_blocked = True
            if not rollback_blocked:
                for name in reversed(modified):
                    snapshot, mode = previous[name]
                    path = paths[name]
                    try:
                        relative = Path(TARGETS[name][0].lstrip("/"))
                        if snapshot is None:
                            _safe_unlink(root_path, relative)
                        elif root == Path("/"):
                            owner, group, target_mode = TARGETS[name][1:4]
                            _safe_atomic_copy(root_path, relative, snapshot, owner, group,
                                              mode if mode is not None else target_mode)
                        else:
                            _safe_atomic_copy(root_path, relative, snapshot, None, None,
                                              mode if mode is not None else 0o600)
                    except Exception as error:
                        rollback_errors.append(type(error).__name__)
                for service in stopped:
                    try:
                        control("start", service)
                    except Exception as error:
                        rollback_errors.append(type(error).__name__)
            if rollback_errors:
                raise RuntimeError("Restore failed and one or more rollback actions also failed") from None
            raise


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--yes", action="store_true", help="confirm destructive restore")
    args = parser.parse_args()
    if not args.yes:
        parser.error("restore requires explicit --yes confirmation")
    try:
        result = restore_archive(args.archive)
        print("Restore completed and verified: " + ", ".join(result["restored"]))
    except Exception as error:
        print("TomOS restore failed; rollback attempted: " + str(error), file=__import__("sys").stderr)
        raise SystemExit(1)
