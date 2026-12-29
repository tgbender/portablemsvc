import json
import logging
import os
import shutil
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any

from filelock import FileLock

from .config import CACHE_DIR, DATA_DIR, DEFAULT_HOST, DEFAULT_TARGET
from .download import download_files
from .download_manifest import download_manifest_files
from .extract import (
    INSTALL_MARKER,
    MsiExtractor,
    _validate_replaceable_output_dir,
    extract_into_stage,
    publish_directory,
    staged_install,
)
from .install import _generate_env_spec, _write_activation_scripts, install_msvc_components
from .install_status import (
    find_matching_install,
    get_installed_versions,
    installation_key,
    save_installed_version,
)
from .lockfile import Lockfile
from .manifest import get_vs_manifest
from .parse_manifest import available_versions, parse_vs_manifest
from .parse_msi import parse_msi_for_cabs

logger = logging.getLogger(__name__)

__all__ = ["get_available_versions", "install_msvc", "install_from_lockfile"]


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
def _installation_output_dir(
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


def _record_completed_install(root: Path, result: dict[str, Any], host: str, targets: list[str]):
    save_installed_version(
        output_dir=root,
        msvc_toolset_version=result["msvc_toolset_version"],
        msvc_package_version=result["msvc_package_version"],
        msvc_vctools_version=result["msvc_vctools_version"],
        sdk_version=result["sdk_version"],
        sdk_build_number=result["sdk_build_number"],
        host=host,
        targets=targets,
        install_id=result["install_id"],
    )


def _install_id_for_output(root: Path) -> str | None:
    return next(
        (
            iid
            for iid, rec in get_installed_versions().items()
            if Path(rec["path"]).resolve() == root.resolve()
        ),
        None,
    )


@contextmanager
def _preserve_external_lockfile(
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


def get_available_versions(
    *, channel: str = "release", cache: bool = True, vs_version: int = 2022, full: bool = False
) -> dict[str, list[str]]:
    """List selectable compiler and SDK versions for the default host and target."""
    catalog, _ = get_vs_manifest(channel=channel, cache=cache, vs_version=vs_version)
    return available_versions(catalog, full=full)


def install_msvc(
    *,
    host: str = DEFAULT_HOST,
    targets: list[str] | None = None,
    msvc_version: str | None = None,
    sdk_version: str | None = None,
    channel: str = "release",
    cache: bool = True,
    force: bool = False,
    output_dir: Path | None = None,
    lockfile_path: Path | None = None,
    accept_license: bool = False,
    msi_extractor: MsiExtractor | None = None,
    vs_version: int = 2022,
    preview_tools: bool = False,
) -> dict[str, Any]:
    """Resolve exact payloads, then finalize the toolchain before publishing it."""
    targets = list(dict.fromkeys(targets or [DEFAULT_TARGET]))
    # Initialize lockfile
    lockfile = Lockfile(
        channel=channel,
        host=host,
        targets=targets,
        msvc_version=msvc_version,
        sdk_version=sdk_version,
    )

    # 0) license‐check: refuse to continue if no acceptance
    if not accept_license:
        raise RuntimeError("License not accepted; installation aborted.")
    get_installed_versions()  # Reject a corrupt index before downloads.
    if output_dir is not None:
        _validate_replaceable_output_dir(output_dir)

    # 1) fetch & parse manifest so we know the actual full versions
    vs_manifest, source_info = get_vs_manifest(channel=channel, cache=cache, vs_version=vs_version)

    # Record source manifests in lockfile
    lockfile.set_source_manifests(
        channel_manifest_url=source_info["channel_manifest_url"],
        channel_manifest_hash=source_info["channel_manifest_hash"],
        vs_manifest_url=source_info["vs_manifest_url"],
        vs_manifest_hash=source_info["vs_manifest_hash"],
        vs_manifest_declared_hash=source_info.get("vs_manifest_declared_hash"),
        vs_manifest_downloaded_hash=source_info.get("vs_manifest_downloaded_hash"),
    )

    parsed = parse_vs_manifest(
        vs_manifest,
        host=host,
        targets=targets,
        msvc_version=msvc_version,
        sdk_version=sdk_version,
        preview_tools=preview_tools,
    )

    # Record resolved versions in lockfile
    lockfile.set_resolved_versions(
        msvc_toolset_version=parsed["selected_msvc"]["toolset_version"],
        msvc_package_version=parsed["selected_msvc"]["package_version"],
        msvc_package_id=parsed["selected_msvc"]["package_id"],
        sdk_build_number=parsed["selected_sdk"]["build_number"],
        sdk_version=parsed["selected_sdk"]["version"],
        sdk_package_id=parsed["selected_sdk"]["package_id"],
    )

    if vs_version == 2026:
        lockfile.data["vs_version"] = vs_version
        lockfile.data["preview_tools"] = preview_tools
        for component in ("msvc", "sdk"):
            lockfile.data["resolved"][component]["manifest_version"] = parsed[
                f"selected_{component}"
            ]["manifest_version"]

    # 2) skip if that exact full MSVC+SDK is already installed
    if not force:
        requested_files = {
            name: payload["sha256"]
            for key in ("msvc_payloads", "sdk_payloads")
            for name, payload in parsed[key].items()
        }
        cab_hashes = {
            PureWindowsPath(p["fileName"]).name.lower(): p["sha256"]
            for p in parsed["selected_sdk"]["package_info"]["payloads"]
            if p["fileName"].lower().endswith(".cab")
        }
        match = find_matching_install(
            requested_files,
            host,
            targets,
            cab_hashes=cab_hashes,
            output_dir=output_dir,
        )
        if match:
            existing_id, inst = match
            logger.info(f"Already installed: {existing_id} → {inst['path']}")
            return {
                "already_installed": True,
                "install_id": existing_id,
                **inst,
            }

    # 3) download main payloads (ZIPs + MSIs)
    files_map = download_manifest_files(
        parsed,
        cache_dir=Path(CACHE_DIR),
        lockfile=lockfile,
    )

    # 4) scan MSIs for CABS & download those too
    sdk_info = parsed["selected_sdk"]["package_info"]
    cab_payloads = parse_msi_for_cabs(files_map, sdk_info, lockfile=lockfile)
    cab_downloads = download_files(cab_payloads, cache_dir=Path(CACHE_DIR), lockfile=lockfile)

    all_files = {**files_map, **cab_downloads}

    # 5) complete the installation in staging
    return _complete_install(
        all_files,
        output_dir,
        host,
        targets,
        lockfile,
        msi_extractor=msi_extractor,
        lockfile_path=lockfile_path,
        record_extraction=True,
    )


def install_from_lockfile(
    *,
    lockfile_path: Path,
    output_dir: Path | None = None,
    accept_license: bool = False,
    msi_extractor: MsiExtractor | None = None,
) -> dict[str, Any]:
    """
    Install MSVC from an existing lockfile for reproducible builds.
    Uses the exact URLs and hashes recorded in the lockfile.
    """
    if not accept_license:
        raise RuntimeError("License not accepted; installation aborted.")
    get_installed_versions()  # Reject a corrupt index before downloads.
    if output_dir is not None:
        _validate_replaceable_output_dir(output_dir)

    logger.info(f"Loading lockfile from: {lockfile_path}")
    lockfile = Lockfile.load(lockfile_path)
    lock_data = lockfile.to_dict()

    host = lock_data["host"]
    targets = lock_data["targets"]

    # Check if already installed (same as normal flow)
    match = find_matching_install(
        {f["filename"]: f["sha256"] for f in lock_data["files"]},
        host,
        targets,
        output_dir=output_dir,
    )
    if match:
        existing_id, inst = match
        logger.info(f"Already installed: {existing_id} -> {inst['path']}")
        return {
            "already_installed": True,
            "install_id": existing_id,
            **inst,
        }

    # Build download list from lockfile entries
    files_to_download = {}
    for file_entry in lock_data.get("files", []):
        filename = file_entry["filename"]
        files_to_download[filename] = {
            "url": file_entry["url"],
            "hash": file_entry["sha256"],
            "name": filename,
        }

    # Download all files (reuse existing download infrastructure)
    logger.info(f"Downloading {len(files_to_download)} files from lockfile")
    downloaded_files = download_files(files_to_download, cache_dir=Path(CACHE_DIR))

    return _complete_install(
        downloaded_files, output_dir, host, targets, lockfile, msi_extractor=msi_extractor
    )


def _complete_install(
    files_map: dict[str, Path],
    output_dir: Path | None,
    host: str,
    targets: list[str],
    lockfile: Lockfile,
    *,
    msi_extractor: MsiExtractor | None = None,
    lockfile_path: Path | None = None,
    record_extraction: bool = False,
) -> dict[str, Any]:
    resolved = lockfile.to_dict()["resolved"]
    with (
        _installation_output_dir(output_dir, lockfile) as output_dir,
        staged_install(output_dir) as stage,
    ):
        extracted = extract_into_stage(
            files_map,
            stage,
            lockfile=lockfile if record_extraction else None,
            msi_extractor=msi_extractor,
        )
        result = install_msvc_components(
            stage,
            extracted,
            host,
            targets,
            msvc_toolset_version=resolved["msvc"]["toolset_version"],
            msvc_package_version=resolved["msvc"]["package_version"],
            sdk_build_number=resolved["sdk"]["build_number"],
            sdk_version=resolved["sdk"]["version"],
            lockfile=lockfile,
            record_install=False,
            install_id=_install_id_for_output(output_dir),
        )
        spec = _generate_env_spec(
            output_dir,
            host,
            targets,
            result["msvc_toolset_version"],
            result["msvc_package_version"],
            result["msvc_vctools_version"],
            result["sdk_build_number"],
            result["sdk_version"],
            tool_versions=result.get("tool_versions"),
            write_dir=stage,
        )
        _write_activation_scripts(stage, spec)
        lockfile.set_env_spec(spec, output_dir)
        lockfile.set_install_id(result["install_id"])
        lockfile.write(stage / "portablemsvc.lock")
        (stage / INSTALL_MARKER).write_text(result["install_id"], encoding="utf-8")
        with (
            _preserve_external_lockfile(lockfile_path, output_dir) as lockfile_path,
            publish_directory(stage, output_dir),
        ):
            if (
                lockfile_path is not None
                and lockfile_path.resolve() != output_dir / "portablemsvc.lock"
            ):
                lockfile.write(lockfile_path)
            _record_completed_install(output_dir, result, host, targets)
    return {"already_installed": False, "path": str(output_dir), **result}
