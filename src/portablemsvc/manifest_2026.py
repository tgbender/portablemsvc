"""VS 2026 catalog identity and compiler resolution; no extraction behavior."""

import re
from typing import Any, TypeAlias, TypedDict

from .manifest_items import get_msvc_packages

PackageRecord: TypeAlias = dict[str, Any]
PackageLookup: TypeAlias = dict[str, list[PackageRecord]]


class SelectedMsvc(TypedDict):
    toolset_version: str
    package_version: str
    manifest_version: str
    package_id: str


class MsvcResolution(TypedDict):
    msvc_versions: dict[str, str]
    selected_msvc: SelectedMsvc
    msvc_packages: list[str]
    packages: PackageLookup


def detect_vs_generation(manifest: dict[str, Any]) -> int:
    info = manifest.get("info", {})
    major = str(info.get("buildVersion", "")).split(".", 1)[0]
    generation = {("17", "Dev17"): 2022, ("18", "Dev18"): 2026}.get(
        (major, info.get("productLine"))
    )
    if generation is None:
        raise ValueError(f"Unsupported or conflicting Visual Studio catalog identity: {info}")
    return generation


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _component_pattern(component: str) -> re.Pattern[str]:
    return re.compile(r"microsoft\.vc\.(\d+(?:\.\d+)+)\." + re.escape(component) + r"\.base")


def _compiler_stem(pid: str, pattern: re.Pattern[str]) -> str:
    match = pattern.fullmatch(pid)
    if match is None:
        raise ValueError(f"Unsupported compiler package identity: {pid}")
    return match[1]


def _package(
    packages: PackageLookup, pid: str, version: str | dict[str, Any] | None = None
) -> PackageRecord:
    candidates = [p for p in packages.get(pid.lower(), []) if p.get("language") in (None, "en-US")]
    constraint = version.get("version") if isinstance(version, dict) else version
    if constraint:
        if not re.fullmatch(r"\d+(?:\.\d+)+", constraint):
            raise ValueError(f"Unsupported dependency constraint for {pid}: {constraint}")
        candidates = [p for p in candidates if p["version"] == constraint]
    if not candidates:
        raise ValueError(
            f"Required compiler package not found: {pid} ({constraint or 'any version'})"
        )
    return max(candidates, key=lambda p: _version_key(p["version"]))


def _alias_package(packages: PackageLookup, alias: str, pattern: re.Pattern[str]) -> PackageRecord:
    dependencies = _package(packages, alias).get("dependencies", {})
    choices = [pid for pid in dependencies if pattern.fullmatch(pid.lower())]
    if len(choices) != 1:
        raise ValueError(f"Ambiguous or missing dependency for {alias}")
    return _package(packages, choices[0], dependencies[choices[0]])


def resolve_msvc_2026(
    packages: PackageLookup,
    host: str,
    targets: list[str],
    requested_version: str | None = None,
    *,
    preview_tools: bool = False,
) -> MsvcResolution:
    """Follow released/preview aliases, preserving each concrete package revision."""
    pattern = _component_pattern("tools.hostx64.targetx64")
    versions = {}
    for pid in packages:
        match = pattern.fullmatch(pid)
        if match:
            versions[".".join(match[1].split(".")[:2])] = pid
    if requested_version is None:
        alias = (
            "Microsoft.VC.Preview.Tools.HostX64.TargetX64"
            if preview_tools
            else "Microsoft.VisualCpp.Tools.HostX64.TargetX64"
        )
        selected = _alias_package(packages, alias, pattern)
        pid = selected["id"].lower()
    else:
        choices = [
            pid
            for bucket, pid in versions.items()
            if requested_version in (bucket, _compiler_stem(pid, pattern))
            or any(p["version"] == requested_version for p in packages[pid])
        ]
        if len(choices) != 1:
            raise ValueError(f"MSVC version not found or ambiguous: {requested_version}")
        pid = choices[0]
        selected = _package(
            packages, pid, requested_version if requested_version.count(".") == 2 else None
        )
    stem = _compiler_stem(pid, pattern)
    legacy = stem.count(".") == 3
    concrete = {}
    # Keep the established portable component list. Catalog dependencies also
    # describe MSBuild/IDE integration and other host tools; installing that whole
    # graph would change the portable layout and pull unrelated architectures.
    for name in get_msvc_packages(stem, host, targets):
        key = name.lower()
        if key == pid:
            record = selected
        elif legacy and key not in packages and ".crt.redist." in key:
            # Some older toolsets share the released runtime for this target.
            component = key.removeprefix(f"microsoft.vc.{stem}.").removesuffix(".base")
            record = _alias_package(
                packages, f"microsoft.visualcpp.{component}", _component_pattern(component)
            )
        else:
            record = _package(packages, key)
        concrete[record["id"].lower()] = record
        if not record.get("payloads"):
            raise ValueError(f"Required compiler package has no payloads: {name}")
    resolved_lookup = {**packages, **{key: [record] for key, record in concrete.items()}}
    return {
        "msvc_versions": versions,
        "selected_msvc": {
            "toolset_version": ".".join(stem.split(".")[:2]),
            # Old ID suffix semantics remain unchanged for legacy packages.
            "package_version": stem if legacy else selected["version"],
            "manifest_version": selected["version"],
            "package_id": pid,
        },
        "msvc_packages": sorted(concrete),
        "packages": resolved_lookup,
    }
