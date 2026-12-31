"""Lockfile generation and management for reproducible MSVC installs."""

from __future__ import annotations

import json
import re
from pathlib import Path, PureWindowsPath
from typing import Any

from ._json import _atomic_write_json
from .config import ALL_HOSTS, ALL_TARGETS


def _fields(record: dict[str, Any] | None, *names: str) -> dict[str, Any]:
    """Copy known fields in schema order. Never pass through diagnostic extensions."""
    if not isinstance(record, dict):
        return {}
    result = {}
    for name in names:
        if name not in record:
            continue
        value = record[name]
        if name != "targets" and not isinstance(value, (str, int, type(None))):
            continue
        if isinstance(value, str) and PureWindowsPath(value).anchor:
            continue
        result[name] = value
    return result


class Lockfile:
    """Build or load a v1 kit. Only to_dict() and write() define portable output."""

    def __init__(
        self,
        *,
        channel: str,
        host: str,
        targets: list[str],
        msvc_version: str | None = None,
        sdk_version: str | None = None,
    ):
        self.data: dict[str, Any] = {
            "lockfile_version": "1.0",
            "channel": channel,
            "host": host,
            "targets": targets,
            "requested": {
                "msvc_version": msvc_version,
                "sdk_version": sdk_version,
            },
            "resolved": {
                "msvc": None,
                "sdk": None,
            },
            "sources": {
                "channel_manifest": None,
                "vs_manifest": None,
            },
            "files": [],
            "extraction_sequence": [],
            "removed_files": [],
        }
        self.downloaded_paths: dict[str, Path] = {}
        self._extraction_order = 0

    def set_source_manifests(
        self,
        *,
        channel_manifest_url: str,
        channel_manifest_hash: str,
        vs_manifest_url: str,
        vs_manifest_hash: str,
        vs_manifest_declared_hash: str | None = None,
        vs_manifest_downloaded_hash: str | None = None,
    ) -> None:
        """Record the source manifest URLs and hashes."""
        self.data["sources"]["channel_manifest"] = {
            "url": channel_manifest_url,
            "sha256": channel_manifest_hash,
        }
        self.data["sources"]["vs_manifest"] = {
            "url": vs_manifest_url,
            "sha256": vs_manifest_hash,
        }
        if vs_manifest_declared_hash:
            self.data["sources"]["vs_manifest"]["channel_declared_sha256"] = (
                vs_manifest_declared_hash
            )
        if vs_manifest_downloaded_hash:
            self.data["sources"]["vs_manifest"]["downloaded_sha256"] = vs_manifest_downloaded_hash

    def set_resolved_versions(
        self,
        *,
        msvc_toolset_version: str,
        msvc_package_version: str,
        msvc_package_id: str,
        sdk_build_number: str,
        sdk_version: str,
        sdk_package_id: str,
    ) -> None:
        """Record the resolved MSVC and SDK versions."""
        self.data["resolved"]["msvc"] = {
            "toolset_version": msvc_toolset_version,
            "package_version": msvc_package_version,
            "vctools_version": None,  # populated after extraction
            "package_id": msvc_package_id,
        }
        self.data["resolved"]["sdk"] = {
            "build_number": sdk_build_number,
            "version": sdk_version,
            "package_id": sdk_package_id,
        }

    def add_file(
        self,
        *,
        file_id: str,
        filename: str,
        url: str,
        sha256: str,
        file_type: str,  # "zip", "msi", "cab", "vsix"
        package_ref: str,
        parent: str | None = None,  # For CABs, the parent MSI filename
    ) -> dict[str, Any]:
        """Add a file entry and return the entry dict for later updates."""
        entry: dict[str, Any] = {
            "id": file_id,
            "filename": filename,
            "url": url,
            "sha256": sha256,
            "type": file_type,
            "package_ref": package_ref,
            "parent": parent,
        }
        self.data["files"].append(entry)
        return entry

    def get_file_entry(self, filename: str) -> dict[str, Any] | None:
        """Find a file entry by filename."""
        for f in self.data["files"]:
            if f["filename"] == filename:
                return f
        return None

    def set_file_downloaded(self, filename: str, cache_path: Path) -> None:
        """Keep download locations separate from portable package records."""
        self.downloaded_paths[filename] = cache_path

    def add_file_extraction(self, filename: str, extracted_path: Path) -> None:
        """Record that a file extracted to specific paths with order."""
        entry = self.get_file_entry(filename)
        if entry:
            entry.setdefault("extracted_paths", []).append(str(extracted_path))
            # Track extraction sequence if not already recorded for this file
            if filename not in [s["filename"] for s in self.data["extraction_sequence"]]:
                self._extraction_order += 1
                self.data["extraction_sequence"].append(
                    {
                        "order": self._extraction_order,
                        "filename": filename,
                        "file_id": entry.get("id", filename),
                    }
                )

    def add_removed_file(self, path: Path) -> None:
        """Record a file or directory that was removed during cleanup."""
        self.data["removed_files"].append(str(path))

    def set_tool_versions(self, tool_versions: dict[str, str]) -> None:
        """Record the versions of installed tools (cl.exe, lib.exe, etc.)."""
        self.data["tool_versions"] = tool_versions

    def set_msvc_vctools_version(self, vctools_version: str) -> None:
        """Record the detected on-disk VCToolsVersion (detected after extraction)."""
        self.data["resolved"]["msvc"]["vctools_version"] = vctools_version

    def to_dict(self) -> dict[str, Any]:
        """Project both new and legacy v1 data onto the portable replay fields."""
        data = self.data
        pin = _fields(
            data, "lockfile_version", "channel", "host", "targets", "vs_version", "preview_tools"
        )
        if "requested" in data:
            pin["requested"] = _fields(data["requested"], "msvc_version", "sdk_version")
        resolved = data["resolved"]
        pin["resolved"] = {
            "msvc": _fields(
                resolved["msvc"],
                "toolset_version",
                "package_version",
                "vctools_version",
                "package_id",
                "manifest_version",
            ),
            "sdk": _fields(
                resolved["sdk"], "build_number", "version", "package_id", "manifest_version"
            ),
        }
        if isinstance(data.get("sources"), dict):
            pin["sources"] = {
                key: _fields(
                    source, "url", "sha256", "channel_declared_sha256", "downloaded_sha256"
                )
                for key in ("channel_manifest", "vs_manifest")
                if (source := data["sources"].get(key)) is not None
            }
        if "tool_versions" in data:
            pin["tool_versions"] = _fields(
                data["tool_versions"], "cl.exe", "lib.exe", "link.exe", "nmake.exe"
            )
        pin["files"] = [
            _fields(f, "id", "filename", "url", "sha256", "type", "package_ref", "parent")
            for f in data["files"]
        ]
        # The v1.0 client appends cleanup diagnostics to this list during replay.
        pin["removed_files"] = []
        return pin

    def write(self, path: Path) -> None:
        """Write only portable data, even when replaying a machine-specific v1 lock."""
        _atomic_write_json(path, self.to_dict())

    @classmethod
    def load(cls, path: Path) -> Lockfile:
        """Load a lockfile from disk."""
        instance = cls.__new__(cls)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("lockfile_version") != "1.0":
            raise ValueError("Unsupported or missing lockfile_version; expected 1.0")
        if data.get("host") not in ALL_HOSTS or not isinstance(data.get("targets"), list):
            raise ValueError("Invalid lockfile host/targets")
        if not data["targets"] or any(t not in ALL_TARGETS for t in data["targets"]):
            raise ValueError("Invalid lockfile targets")
        data["targets"] = list(dict.fromkeys(data["targets"]))
        resolved = data.get("resolved", {})
        for component, fields in {
            "msvc": ("toolset_version", "package_version"),
            "sdk": ("build_number", "version"),
        }.items():
            record = resolved.get(component, {}) if isinstance(resolved, dict) else {}
            if not isinstance(record, dict) or any(
                not isinstance(record.get(field), str)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", record[field])
                for field in fields
            ):
                raise ValueError(f"Invalid resolved lockfile {component} version")
        if not isinstance(data.get("files"), list) or not data["files"]:
            raise ValueError("Lockfile has no artifact files")
        seen: dict[str, str] = {}
        for entry in data["files"]:
            if not isinstance(entry, dict):
                raise ValueError("Invalid lockfile artifact")
            name, sha, url = (entry.get(k) for k in ("filename", "sha256", "url"))
            if (
                not isinstance(name, str)
                or not name
                or PureWindowsPath(name).name != name
                or ":" in name
                or name in (".", "..")
            ):
                raise ValueError(f"Unsafe lockfile artifact filename: {name!r}")
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
                raise ValueError(f"Invalid artifact SHA256: {name}")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise ValueError(f"Invalid artifact URL: {name}")
            if name.lower() in seen and seen[name.lower()] != sha.lower():
                raise ValueError(f"Conflicting lockfile artifact filename: {name}")
            seen[name.lower()] = sha.lower()
        if not isinstance(data.setdefault("removed_files", []), list):
            raise ValueError("Invalid removed_files list")
        sequence = data.setdefault("extraction_sequence", [])
        if not isinstance(sequence, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("order"), int)
            for item in sequence
        ):
            raise ValueError("Invalid extraction_sequence list")
        instance.downloaded_paths = {}
        for entry in data["files"]:
            cached = entry.pop("downloaded_path", None)
            if isinstance(cached, str) and cached:
                instance.set_file_downloaded(entry["filename"], Path(cached))
        instance.data = data
        instance._extraction_order = max((item["order"] for item in sequence), default=0)
        return instance
