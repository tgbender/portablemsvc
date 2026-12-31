import logging
from typing import Any

from .config import (
    MSVC_HOST_TARGET_SUFFIX,
    MSVC_PACKAGE_PREFIX,
    WIN10_SDK_PREFIX,
    WIN11_SDK_PREFIX,
)
from .config import (
    first as _first,
)
from .manifest_2026 import PackageLookup, detect_vs_generation, resolve_msvc_2026
from .manifest_items import get_msvc_packages, get_sdk_packages, resolve_redist_packages

logger = logging.getLogger(__name__)

__all__ = ["parse_vs_manifest", "available_versions"]


def _build_package_lookup(vs_manifest):
    """Build a normalized package lookup dictionary."""
    packages = {}
    try:
        for p in vs_manifest["packages"]:
            packages.setdefault(p["id"].lower(), []).append(p)
        return packages
    except KeyError as e:
        raise ValueError("Invalid manifest structure: missing 'packages' key") from e


def _find_msvc_versions(packages):
    """Find all MSVC versions in the package dictionary."""
    msvc_versions = {}
    for pid in packages:
        if pid.startswith(MSVC_PACKAGE_PREFIX.lower()) and pid.endswith(
            MSVC_HOST_TARGET_SUFFIX.lower()
        ):
            try:
                pver = ".".join(pid.split(".")[2:4])
                if pver[0].isnumeric():
                    msvc_versions[pver] = pid
            except (IndexError, AttributeError):
                logger.warning(f"Skipping malformed MSVC package ID: {pid}")
                continue

    if not msvc_versions:
        raise ValueError("No MSVC versions found in manifest")
    return msvc_versions


def _find_sdk_versions(packages):
    """Find all SDK versions in the package dictionary."""
    sdk_versions = {}
    for pid in packages:
        if pid.startswith(WIN10_SDK_PREFIX.lower()) or pid.startswith(WIN11_SDK_PREFIX.lower()):
            try:
                pver = pid.split(".")[-1]
                if pver.isnumeric():
                    sdk_versions[pver] = pid
            except (IndexError, AttributeError):
                logger.warning(f"Skipping malformed SDK package ID: {pid}")
                continue

    if not sdk_versions:
        raise ValueError("No SDK versions found in manifest")
    return sdk_versions


def _select_msvc_version(msvc_versions, requested_version):
    """Select the MSVC version to use."""
    # Allow specifying a full 4-part build and map back to its major.minor bucket.
    if requested_version and requested_version.count(".") == 3:
        for bucket, pid in msvc_versions.items():
            full = ".".join(pid.split(".")[2:6])
            if full == requested_version:
                requested_version = bucket
                break
        else:
            raise ValueError(
                f"Specified full MSVC version {requested_version} not found. "
                f"Available: {', '.join(sorted(msvc_versions.keys()))}"
            )
    if requested_version:
        if requested_version in msvc_versions:
            selected_ver = requested_version
            selected_pid = msvc_versions[requested_version]
        else:
            raise ValueError(
                f"Specified MSVC version {requested_version} not found. "
                f"Available versions: {', '.join(sorted(msvc_versions.keys()))}"
            )
    else:
        selected_ver = max(sorted(msvc_versions.keys()))
        selected_pid = msvc_versions[selected_ver]

    # Get full MSVC version (includes build number)
    selected_full_ver = ".".join(selected_pid.split(".")[2:6])

    return {
        "toolset_version": selected_ver,
        "package_version": selected_full_ver,
        "package_id": selected_pid,
    }


def _select_sdk_version(sdk_versions, requested_version):
    """Select the SDK version to use."""
    if requested_version:
        if requested_version in sdk_versions:
            selected_ver = requested_version
            selected_pid = sdk_versions[requested_version]
        else:
            raise ValueError(
                f"Specified SDK version {requested_version} not found. "
                f"Available versions: {', '.join(sorted(sdk_versions.keys()))}"
            )
    else:
        selected_ver = max(sorted(sdk_versions.keys()))
        selected_pid = sdk_versions[selected_ver]

    return {
        "build_number": selected_ver,
        "version": f"10.0.{selected_ver}.0",
        "package_id": selected_pid,
    }


def _get_sdk_package_info(packages, sdk_pid):
    """Get SDK package information."""
    try:
        sdk_pkg = packages[sdk_pid.lower()][0]
        if "dependencies" in sdk_pkg and sdk_pkg["dependencies"]:
            dep_id = _first(sdk_pkg["dependencies"])
            if dep_id:
                dep_id_lower = dep_id.lower()
                if dep_id_lower in packages:
                    return packages[dep_id_lower][0]
                return packages[dep_id][0]
        return None
    except (KeyError, IndexError) as e:
        logger.debug("SDK package lookup failed: %s", e)
        raise ValueError(f"Failed to get SDK package information: {e}") from e


def _validate_manifest_ver(msvc_versions, msvc_ver):
    # First count # of . in msvc_ver
    if msvc_ver is None:
        return None
    num_periods = msvc_ver.count(".")
    if num_periods == 0:
        raise ValueError(f"{msvc_ver} is not a valid MSVC version")
    elif num_periods == 1:
        try:
            full_ver = msvc_versions[msvc_ver]
            package_ver = ".".join(full_ver.split(".")[2:6])
            return package_ver
        except KeyError as exc:
            logger.error(f"MSVC toolset version {msvc_ver} not found in manifest")
            raise ValueError(f"MSVC toolset version {msvc_ver} not found in manifest") from exc
    elif num_periods == 3:
        for value in msvc_versions.values():
            test_value = ".".join(value.split(".")[2:6])
            if msvc_ver == test_value:
                return msvc_ver
        raise ValueError(f"MSVC package version {msvc_ver} not found in manifest")
    else:
        raise ValueError(f"MSVC version {msvc_ver} not found in manifest")


def _require_target_support(
    packages: dict[str, Any],
    msvc: str,
    selected_sdk: dict[str, Any],
    host: str,
    targets: list[str],
) -> None:
    """Fail before downloads when a target lacks what the install layout check requires.

    Other listed packages stay optional: SDKs 19041 and 22621, for example, ship
    no OnecoreUap headers, and installs from them work without those headers.
    """
    sdk_payloads = {
        p["fileName"].replace("\\", "/") for p in selected_sdk["package_info"].get("payloads", [])
    }
    for target in targets:
        missing = [
            pid
            for pid in (
                f"microsoft.vc.{msvc}.tools.host{host}.target{target}.base",
                f"microsoft.vc.{msvc}.crt.{target}.desktop.base",
            )
            if pid not in packages
        ]
        libs = f"Windows SDK Desktop Libs {target}-x86_en-us.msi"
        if f"Installers/{libs}" not in sdk_payloads:
            missing.append(libs)
        if missing:
            raise ValueError(
                f"Target {target} is not available with MSVC {msvc} and Windows SDK "
                f"{selected_sdk['version']}; missing: {', '.join(missing)}"
            )


def parse_vs_manifest(
    vs_manifest: dict[str, Any],
    *,
    host: str = "x64",
    targets: list[str] | None = None,
    msvc_version: str | None = None,
    sdk_version: str | None = None,
    preview_tools: bool = False,
) -> dict[str, Any]:
    """
    Parse the Visual Studio manifest to determine what packages need to be downloaded.

    Args:
        vs_manifest: The Visual Studio manifest dictionary
        host: Host architecture (e.g., "x64")
        targets: List of target architectures (e.g., ["x64", "x86"])
        msvc_version: Specific MSVC version to use, or None for latest
        sdk_version: Specific SDK version to use, or None for latest

    Returns:
        Dictionary containing:
        - msvc_versions: All available MSVC versions
        - sdk_versions: All available SDK versions
        - selected_msvc: Selected MSVC version and info
        - selected_sdk: Selected SDK version and info
        - msvc_packages: List of MSVC packages to download
        - sdk_packages: List of SDK packages to download

    Raises:
        ValueError: If specified versions are not found or manifest is invalid
        KeyError: If required keys are missing from the manifest
    """
    generation = detect_vs_generation(vs_manifest) if vs_manifest.get("info") else 2022
    return _resolve_packages(
        _build_package_lookup(vs_manifest),
        generation,
        host=host,
        targets=targets or ["x64"],
        msvc_version=msvc_version,
        sdk_version=sdk_version,
        preview_tools=preview_tools,
    )


def available_versions(vs_manifest: dict[str, Any], *, full: bool = False) -> dict[str, list[str]]:
    """Report versions selectable for x64 with the other component at its default."""
    packages = _build_package_lookup(vs_manifest)
    generation = detect_vs_generation(vs_manifest) if vs_manifest.get("info") else 2022
    default = _resolve_packages(packages, generation)
    compilers = []
    sdks = []
    for version in default["msvc_versions"]:
        try:
            selected = _resolve_packages(packages, generation, msvc_version=version)
        except ValueError as error:
            logger.debug("Skipping MSVC %s: %s", version, error)
            continue
        compilers.append(selected["selected_msvc"]["package_version"] if full else version)
    for build in default["sdk_versions"]:
        try:
            _resolve_packages(packages, generation, sdk_version=build)
        except ValueError as error:
            logger.debug("Skipping SDK %s: %s", build, error)
            continue
        sdks.append(build)
    return {"msvc": sorted(compilers), "sdk": sorted(sdks)}


def _resolve_packages(
    packages: PackageLookup,
    generation: int,
    *,
    host: str = "x64",
    targets: list[str] | None = None,
    msvc_version: str | None = None,
    sdk_version: str | None = None,
    preview_tools: bool = False,
) -> dict[str, Any]:
    targets = targets or ["x64"]
    sdk_versions = _find_sdk_versions(packages)

    # Validate manifest version
    if generation == 2026:
        modern = resolve_msvc_2026(
            packages, host, targets, msvc_version, preview_tools=preview_tools
        )
        msvc_versions = modern["msvc_versions"]
        selected_msvc = modern["selected_msvc"]
        msvc_packages = modern["msvc_packages"]
        packages = modern["packages"]
    else:
        if preview_tools:
            raise ValueError("--preview-tools requires --vs-version 2026")
        msvc_versions = _find_msvc_versions(packages)
        msvc_version = _validate_manifest_ver(msvc_versions, msvc_version)
        selected_msvc = _select_msvc_version(msvc_versions, msvc_version)
        msvc_packages = get_msvc_packages(selected_msvc["package_version"], host, targets)

    selected_sdk = _select_sdk_version(sdk_versions, sdk_version)

    # Get package lists
    sdk_packages = get_sdk_packages(targets)

    # Get SDK package info
    sdk_pkg_info = _get_sdk_package_info(packages, selected_sdk["package_id"])
    if not sdk_pkg_info:
        raise ValueError("Could not find SDK package information")

    selected_sdk["package_info"] = sdk_pkg_info
    if generation == 2026:
        selected_sdk["manifest_version"] = sdk_pkg_info["version"]
    else:
        _require_target_support(
            packages, selected_msvc["package_version"], selected_sdk, host, targets
        )
        msvc_packages = resolve_redist_packages(
            packages, msvc_packages, selected_msvc["package_version"], targets
        )

    # Extract payload information for MSVC packages
    msvc_payloads: dict[str, dict[str, str]] = {}
    for pkg in sorted(msvc_packages):
        pkg_lower = pkg.lower()
        if pkg_lower not in packages:
            logger.warning(f"{pkg} ... !!! MISSING !!!")
            continue

        p = _first(packages[pkg_lower], lambda p: p.get("language") in (None, "en-US"))
        if p and "payloads" in p:
            for payload in p["payloads"]:
                filename = payload["fileName"]
                url = payload["url"]
                sha256 = payload["sha256"]
                if (
                    generation == 2026
                    and filename in msvc_payloads
                    and (msvc_payloads[filename]["sha256"].lower() != sha256.lower())
                ):
                    raise ValueError(f"Conflicting compiler payload filename: {filename}")
                msvc_payloads[filename] = {
                    "url": url,
                    "sha256": sha256,
                    "package": pkg,
                }

    # Extract SDK package payloads
    sdk_payloads = {}
    sdk_pkg_info = selected_sdk.get("package_info")
    if sdk_pkg_info and "payloads" in sdk_pkg_info:
        for pkg in sorted(sdk_packages):
            expected_filename = f"Installers/{pkg}"
            payload = _first(
                sdk_pkg_info["payloads"],
                lambda p, expected_filename=expected_filename: (
                    p["fileName"].replace("\\", "/") == expected_filename
                ),
            )
            if payload:
                filename = pkg
                url = payload["url"]
                sha256 = payload["sha256"]
                sdk_payloads[filename] = {
                    "url": url,
                    "sha256": sha256,
                    "package": "sdk",
                }
            elif generation == 2026:
                optional_header = any(
                    f"Headers {arch}-" in pkg and arch not in targets
                    for arch in ("x86", "x64", "arm", "arm64")
                )
                if not optional_header:
                    raise ValueError(f"Required SDK payload not found: {pkg}")

    # Return the parsed information including payloads
    return {
        "msvc_versions": msvc_versions,
        "sdk_versions": sdk_versions,
        "selected_msvc": selected_msvc,
        "selected_sdk": selected_sdk,
        "msvc_packages": msvc_packages,
        "sdk_packages": sdk_packages,
        "packages": packages,
        "msvc_payloads": msvc_payloads,
        "sdk_payloads": sdk_payloads,
    }
