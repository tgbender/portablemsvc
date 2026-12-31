"""Select, validate, stage and publish toolchain directories."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock

from ._json import _atomic_write_json
from .config import CACHE_DIR, CONFIG_DIR, DATA_DIR, TEMP_DIR
from .install_status import (
    INSTALL_MARKER,
    destination_lock,
    get_installed_versions,
    installation_key,
    local_install_id,
)
from .lockfile import READABLE_VERSIONS, Lockfile

logger = logging.getLogger(__name__)


def write_install_metadata(
    root: Path, install_id: str, lockfile: Lockfile, files: dict[str, Path]
) -> None:
    """Bind local ownership and the actual cache locations to this kit only."""
    _atomic_write_json(
        root / INSTALL_MARKER,
        {
            "install_id": install_id,
            "installation_key": installation_key(lockfile.to_dict()),
            "downloaded_paths": {name: str(path) for name, path in files.items()},
        },
    )


def refresh_reused_lock(
    root: Path, lock: Lockfile, *, source: Path | None = None, export: Path | None = None
) -> None:
    """Update only an owned kit's legacy copy. Never rewrite a replay input."""
    pin = root / "portablemsvc.lock"
    legacy_id = lock.data.get("install_id")
    if (
        legacy_id
        and (source is None or source.resolve() != pin.resolve())
        and _looks_like_portablemsvc_output(root)
    ):
        # Write the receipt first. It also matches the old pin if the second write fails.
        write_install_metadata(root, legacy_id, lock, lock.downloaded_paths)
        lock.write(pin)
    if export is not None and export.resolve() != pin.resolve():
        lock.write(export)


def _looks_like_portablemsvc_output(path: Path) -> bool:
    """A version-controlled toolchain pin alone never establishes local ownership."""
    if (path / ".git").exists():
        return False
    try:
        data = json.loads((path / "portablemsvc.lock").read_bytes())
        if not isinstance(data, dict) or data.get("lockfile_version") not in READABLE_VERSIONS:
            return False
        install_id = local_install_id(path, data)
        if not install_id:
            return False
        if (path / INSTALL_MARKER).is_file():
            return True
        # Legacy kits predate the marker. Require both the registered location
        # and local metadata, even when the pin contains an ID.
        if not (path / "env.json").is_file() or not (path / "activate.cmd").is_file():
            return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    record = get_installed_versions().get(install_id)
    return bool(record and record.get("path") and Path(record["path"]).resolve() == path.resolve())


def validate_replaceable_output_dir(output_dir: Path) -> None:
    resolved = output_dir.resolve()

    if resolved == Path(resolved.anchor):
        raise ValueError(f"Refusing to replace drive root: {output_dir}")

    protected_dirs = {
        Path.cwd().resolve(),
        Path.home().resolve(),
        Path(TEMP_DIR).resolve(),
        Path(CACHE_DIR).resolve(),
        Path(CONFIG_DIR).resolve(),
        Path(DATA_DIR).resolve(),
    }
    if any(resolved == d or resolved in d.parents for d in protected_dirs):
        raise ValueError(f"Refusing to replace protected directory: {output_dir}")

    if not output_dir.exists():
        return
    if not output_dir.is_dir():
        raise ValueError(f"Refusing to replace non-directory output path: {output_dir}")

    if any(output_dir.iterdir()) and not _looks_like_portablemsvc_output(output_dir):
        raise ValueError(
            "Refusing to replace non-empty directory that does not look like a "
            f"PortableMSVC install: {output_dir}"
        )


def _default_output_dir(lockfile: Lockfile, package_version: str, sdk_build: str) -> Path:
    """Preserve legacy names unless another artifact/architecture set owns them."""
    root = Path(DATA_DIR) / f"msvc-{package_version}_sdk-{sdk_build}"
    if not root.exists() or (root.is_dir() and not any(root.iterdir())):
        return root
    data = lockfile.to_dict()
    key = installation_key(data)
    try:
        existing = json.loads((root / "portablemsvc.lock").read_text(encoding="utf-8"))
        if installation_key(existing) == key:
            return root
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return root.with_name(f"{root.name}_{data['host']}_{'-'.join(data['targets'])}_{key[:12]}")


@contextmanager
def installation_output_dir(
    output_dir: Path | None, lockfile: Lockfile
) -> Generator[Path, None, None]:
    """Hold default-name selection until publication makes its owner visible."""
    if output_dir is not None:
        yield output_dir.resolve()
        return
    resolved = lockfile.to_dict()["resolved"]
    package_version = resolved["msvc"]["package_version"]
    sdk_build = resolved["sdk"]["build_number"]
    selection_lock = Path(DATA_DIR) / f".msvc-{package_version}_sdk-{sdk_build}.selection.lock"
    selection_lock.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(selection_lock, timeout=60):
        yield _default_output_dir(lockfile, package_version, sdk_build).resolve()


@contextmanager
def staged_install(output_dir: Path) -> Generator[Path, None, None]:
    """Use one short, same-volume sibling even for long or suffixed kit names."""
    output_dir = output_dir.resolve()
    validate_replaceable_output_dir(output_dir)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with destination_lock(output_dir):
        validate_replaceable_output_dir(output_dir)
        stage = Path(tempfile.mkdtemp(prefix=".", dir=output_dir.parent))
        try:
            yield stage
        finally:
            if stage.exists():
                shutil.rmtree(stage)


@contextmanager
def publish_directory(stage: Path, destination: Path) -> Generator[None, None, None]:
    """Keep the old directory until publication and the caller's DB write succeed."""
    backup = destination.with_name(f".b{uuid.uuid4().hex[:8]}")
    if backup.exists() or backup.is_symlink():
        raise FileExistsError(backup)
    validate_replaceable_output_dir(destination)
    if destination.exists():
        destination.rename(backup)
    published = False
    try:
        stage.rename(destination)
        published = True
        yield
    except BaseException:
        try:
            if published:
                destination.rename(stage)
            if backup.exists():
                backup.rename(destination)
        except OSError as exc:
            raise RuntimeError(
                f"Could not restore installation; backup retained at {backup}"
            ) from exc
        raise
    else:
        if backup.exists():
            try:
                shutil.rmtree(backup)
            except OSError:
                logger.warning("Installation complete; old backup retained at %s", backup)


@contextmanager
def preserve_external_lockfile(
    path: Path | None, output_dir: Path
) -> Generator[Path | None, None, None]:
    """Roll back exported metadata with the installation, preserving exact bytes."""
    if path is not None:
        # Collapse dot segments without following a symlink at the export path.
        path = Path(os.path.abspath(path))
    if path is None or path.is_relative_to(output_dir):
        # Files inside the installation are covered by directory rollback.
        yield path
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=60):
        backup = path.with_name(f".backup-{uuid.uuid4().hex[:12]}")
        if backup.exists() or backup.is_symlink():
            raise FileExistsError(backup)
        if path.exists() or path.is_symlink():
            shutil.copy2(path, backup, follow_symlinks=False)
        try:
            yield path
        except BaseException:
            try:
                if backup.exists() or backup.is_symlink():
                    backup.replace(path)
                else:
                    path.unlink(missing_ok=True)
            except OSError as error:
                raise RuntimeError(
                    f"External lockfile rollback failed for {path}; backup path: {backup}"
                ) from error
            raise
        else:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                logger.warning("Installation complete; old lockfile backup retained at %s", backup)
