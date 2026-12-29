import datetime
import json
import logging
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from filelock import FileLock

from .config import ALL_HOSTS, ALL_TARGETS, CONFIG_DIR

logger = logging.getLogger(__name__)

STATUS_DB_FILENAME = "installed.json"
LOCK_TIMEOUT = 60  # seconds
LOCK_TTL = 300  # seconds (5 minutes)


class InstallationDatabaseError(ValueError):
    """The installed-toolchain database exists but cannot be used."""


def _read_database(db_path: Path) -> dict[str, dict[str, Any]]:
    """Return the database, or raise without modifying an unusable file."""
    if not db_path.exists():
        return {}
    try:
        installations = json.loads(db_path.read_text(encoding="utf-8"))
        if not isinstance(installations, dict):
            raise ValueError("expected an object of installation records")
        for iid, record in installations.items():
            if not iid or not isinstance(record, dict):
                raise ValueError(f"invalid installation record {iid!r}")
            path, targets = record.get("path"), record.get("targets")
            if (
                not isinstance(path, str)
                or not Path(path).is_absolute()
                or "\x00" in path
                or record.get("host") not in ALL_HOSTS
                or not isinstance(targets, list)
                or not targets
                or any(t not in ALL_TARGETS for t in targets)
                or not isinstance(record.get("msvc_toolset_version", ""), str)
            ):
                raise ValueError(f"invalid metadata for installation {iid!r}")
    except (OSError, ValueError) as e:
        raise InstallationDatabaseError(
            f"Installation database {db_path} is unreadable or corrupt ({e}). "
            "It was left unchanged; repair it or move it aside to continue."
        ) from e
    return installations


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """
    Atomically write `data` as JSON to `path`:
      1) dump into a temp file alongside `path`
      2) fsync and close it
      3) os.replace() it over the real file
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name, dir=str(path.parent))
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp_path), str(path))
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _cleanup_stale_lock(lock_file: Path) -> None:
    """Clean up stale lock file if it exists and is older than LOCK_TTL."""
    if lock_file.exists():
        try:
            # Check if lock file is stale
            mtime = lock_file.stat().st_mtime
            if (datetime.datetime.now().timestamp() - mtime) > LOCK_TTL:
                logger.warning(f"Removing stale lock file: {lock_file}")
                lock_file.unlink()
        except Exception as e:
            logger.error(f"Error checking lock file {lock_file}: {e}")


def get_installed_versions(db_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """
    Get a dictionary of installed MSVC versions from the database.

    Args:
        db_path: Path to the database file (default: CONFIG_DIR/installed.json)

    Returns:
        Dict with keys as installation IDs and values as installation details

    Raises:
        InstallationDatabaseError: if the database exists but cannot be used.
    """
    if db_path is None:
        db_path = Path(CONFIG_DIR) / STATUS_DB_FILENAME

    if not db_path.exists():
        return {}

    lock_file = Path(str(db_path) + ".lock")
    lock = None

    try:
        _cleanup_stale_lock(lock_file)
        lock = FileLock(lock_file, timeout=LOCK_TIMEOUT)
        lock.acquire()

        return _read_database(db_path)
    finally:
        if lock and lock.is_locked:
            lock.release()


def save_installed_version(
    output_dir: Path,
    msvc_toolset_version: str,
    msvc_package_version: str,
    msvc_vctools_version: str,
    sdk_version: str,
    sdk_build_number: str,
    host: str,
    targets: list[str],
    db_path: Path | None = None,
    install_id: str | None = None,
) -> str:
    """
    Save installation details to the database.

    Args:
        output_dir: Path to the installation directory
        msvc_version: MSVC version
        sdk_version: SDK version
        host: Host architecture
        targets: List of target architectures
        db_path: Path to the database file (default: CONFIG_DIR/installed.json)

    Returns:
        Installation ID
    """
    if db_path is None:
        db_path = Path(CONFIG_DIR) / STATUS_DB_FILENAME

    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = Path(str(db_path) + ".lock")
    lock = None

    try:
        _cleanup_stale_lock(lock_file)
        lock = FileLock(lock_file, timeout=LOCK_TIMEOUT)
        lock.acquire()

        installations = _read_database(db_path)

        if install_id is None:
            install_id = next(
                (
                    iid
                    for iid, rec in installations.items()
                    if Path(rec["path"]).resolve() == output_dir.resolve()
                ),
                str(uuid.uuid4()),
            )

        # Add new installation
        installations[install_id] = {
            "path": str(output_dir.resolve()),
            "msvc_toolset_version": msvc_toolset_version,
            "msvc_package_version": msvc_package_version,
            "msvc_vctools_version": msvc_vctools_version,
            "sdk_version": sdk_version,
            "sdk_build_number": sdk_build_number,
            "host": host,
            "targets": targets,
            "installed_at": datetime.datetime.now().isoformat(),
        }

        # Atomically persist the updated database
        _atomic_write_json(db_path, installations)

        return install_id
    finally:
        if lock and lock.is_locked:
            lock.release()


def is_version_installed(
    msvc_toolset_version: str | None,
    sdk_build_number: str | None,
    host: str,
    targets: list[str],
    db_path: Path | None = None,
) -> str | None:
    """
    Check if a specific version is already installed.

    Args:
        msvc_version: MSVC version (None for any)
        sdk_manifest_version: SDK manifest version (e.g., "26100") (None for any)
        host: Host architecture
        targets: List of target architectures
        db_path: Path to the database file (default: CONFIG_DIR/installed.json)

    Returns:
        Installation ID if installed, None otherwise
    """
    installations = get_installed_versions(db_path)

    for install_id, details in installations.items():
        # Check if path exists
        if not Path(details["path"]).exists():
            continue

        # Check version match
        if (
            msvc_toolset_version is not None
            and details.get("msvc_toolset_version") != msvc_toolset_version
        ):
            continue

        # Check SDK build number match
        if sdk_build_number is not None:
            stored_build = details.get("sdk_build_number")
            if stored_build != sdk_build_number:
                continue

        # Check host match
        if details["host"] != host:
            continue

        # Check targets match (all requested targets must be in installed targets)
        if not set(targets).issubset(set(details["targets"])):
            continue

        # All checks passed
        return install_id

    return None


def remove_installation(
    install_id: str, delete_files: bool = False, db_path: Path | None = None
) -> bool:
    """
    Remove an installation from the database and optionally delete files.

    Args:
        install_id: Installation ID to remove
        delete_files: Whether to delete the installation files
        db_path: Path to the database file (default: CONFIG_DIR/installed.json)

    Returns:
        True if successful, False otherwise
    """
    if db_path is None:
        db_path = Path(CONFIG_DIR) / STATUS_DB_FILENAME

    lock_file = Path(str(db_path) + ".lock")
    lock = None

    try:
        _cleanup_stale_lock(lock_file)
        lock = FileLock(lock_file, timeout=LOCK_TIMEOUT)
        lock.acquire()

        # Get existing installations
        if not db_path.exists():
            return False

        installations = _read_database(db_path)

        # Check if installation exists
        if install_id not in installations:
            logger.warning(f"Installation {install_id} not found in database")
            return False

        # Delete files if requested
        if delete_files:
            path = Path(installations[install_id]["path"])
            if path.exists():
                try:
                    shutil.rmtree(path)
                    logger.info(f"Deleted installation files at {path}")
                except Exception as e:
                    logger.error(f"Failed to delete installation files at {path}: {e}")
                    return False

        # Remove from database
        del installations[install_id]

        # Atomically persist the updated database
        _atomic_write_json(db_path, installations)

        return True
    finally:
        if lock and lock.is_locked:
            lock.release()
