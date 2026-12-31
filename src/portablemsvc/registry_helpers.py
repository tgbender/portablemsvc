import datetime
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock
from winregenv import (
    REG_EXPAND_SZ,
    REG_SZ,
    RegistryError,
    RegistryKeyNotFoundError,
    RegistryRoot,
    RegistryValueNotFoundError,
    broadcast_setting_change,
    expand_environment_strings,
)

from ._json import _atomic_write_json
from .config import CONFIG_DIR

logger = logging.getLogger(__name__)

# Initialize the registry root for HKEY_CURRENT_USER
hkcu = RegistryRoot("HKCU")


def _backup_path(var_name: str = "Path") -> None:
    """
    Read HKCU\\Environment\\<var_name> and dump it to ~/path_backup/
    as <var_name>_YYYYMMDD_HHMMSS.txt so you can restore if needed.
    """
    try:
        raw = hkcu.get_registry_value("Environment", var_name).data or ""
    except RegistryValueNotFoundError:
        raw = ""
    backup_dir = Path.home() / "path_backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = backup_dir / f"{var_name}_{ts}.txt"
    out_file.write_text(raw, encoding="utf-8")
    logger.info(f"Backed up {var_name} to {out_file}")


def _backup_all_env_vars(install_id: str, previous: dict[str, str | None]) -> None:
    """Keep a human-readable backup of the values from before registration."""
    backup_dir = Path.home() / "path_backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_data = {"install_id": install_id, "timestamp": ts, "vars": previous}
    out_file = backup_dir / f"portablemsvc_backup_{install_id}_{ts}.json"
    out_file.write_text(json.dumps(backup_data, indent=2), encoding="utf-8")
    logger.info(f"Backed up environment variables to {out_file}")


def get_env_var(name: str) -> str | None:
    """Get an environment variable's value."""
    try:
        return hkcu.get_registry_value("Environment", name).data
    except RegistryValueNotFoundError:
        return None


def set_env_var(name: str, value: str) -> None:
    """Set an environment variable."""
    try:
        hkcu.put_registry_value("Environment", name, value, value_type=REG_SZ)
    except RegistryError as e:
        raise RuntimeError(f"Failed to set registry value: {e}") from e


def get_path(var_name: str = "Path") -> str:
    """Get the current PATH value."""
    try:
        val = hkcu.get_registry_value("Environment", var_name)
        return val.data or ""
    except RegistryValueNotFoundError:
        return ""


def set_path(new_path: str, var_name: str = "Path") -> None:
    """Set a new PATH value."""
    try:
        hkcu.put_registry_value("Environment", var_name, new_path, value_type=REG_SZ)
    except RegistryError as e:
        raise RuntimeError(f"Failed to set registry value: {e}") from e


def append_to_path(value: str, var_name: str = "Path") -> None:
    """Append a new directory to PATH."""
    current_path = get_path(var_name)
    if not current_path:
        new_path = value
    else:
        if value not in current_path.split(";"):
            new_path = f"{current_path};{value}"
        else:
            new_path = current_path
    set_path(new_path, var_name)


def replace_in_path(find: str, replace: str) -> bool:
    """Replace text in PATH."""
    current_path = get_path()
    if find not in current_path:
        return False
    new_path = current_path.replace(find, replace)
    set_path(new_path)
    return True


def get_all_env_vars() -> dict[str, str]:
    """Get all environment variables from HKCU."""
    try:
        values = hkcu.list_registry_values("Environment")
        return {v.name: v.data for v in values}
    except RegistryKeyNotFoundError:
        return {}


def upsert_path_entry(new_dir: str, marker: str) -> None:
    """
    Insert or update a directory in the user's PATH.
    If an existing entry contains marker_exe, replace that entry; otherwise append.
    """
    raw = get_path()
    entries = raw.split(";") if raw else []
    # Expand each entry to resolve any environment variables
    expanded = [expand_environment_strings(e) for e in entries]
    # Find index where marker exists
    idx = next(
        (i for i, e in enumerate(expanded) if (Path(e) / marker).exists()),
        None,
    )
    if idx is not None:
        entries[idx] = new_dir
    else:
        entries.append(new_dir)
    # Write the updated PATH back to the registry
    set_path(";".join(entries))


# ----------------------------------------------------------------------
# JSON-backed registration state (so we know exactly what to remove later)
# ----------------------------------------------------------------------
_STATE_FILE = Path(CONFIG_DIR) / "registry_state.json"
_LOCK_FILE = _STATE_FILE.with_suffix(".lock")
_LOCK_TIMEOUT = 60  # seconds
_METADATA_VARS = {"TOOL_VERSIONS"}  # Not environment variables, just debug info.


@dataclass
class _RegistryUpdate:
    value: str | None
    value_type: int | None


def _split_path_value(value: str) -> list[str]:
    return [p for p in value.split(";") if p]


def _env_vars_for_spec(spec: dict[str, Any]) -> dict[str, Any]:
    return {var: entries for var, entries in spec.items() if var not in _METADATA_VARS}


def _capture_previous_env(
    spec: dict[str, Any],
) -> tuple[dict[str, str | None], dict[str, int]]:
    previous: dict[str, str | None] = {}
    types: dict[str, int] = {}
    for var in spec:
        try:
            value = hkcu.get_registry_value("Environment", var)
        except RegistryValueNotFoundError:
            previous[var] = None
        else:
            previous[var] = value.data
            types[var] = value.type
    return previous, types


def _registration_update(current: str, entries: Any) -> _RegistryUpdate:
    if isinstance(entries, list):
        parts = [p for p in _split_path_value(current) if p not in entries]
        return _RegistryUpdate(";".join(entries + parts), REG_EXPAND_SZ)
    return _RegistryUpdate(str(entries), REG_SZ)


def _unregistration_update(
    current: str,
    entries: Any,
    previous: str | None = None,
) -> _RegistryUpdate:
    if isinstance(entries, list):
        # Restore the original order if unchanged. Otherwise keep subsequent user edits.
        if current == _registration_update(previous or "", entries).value:
            return _RegistryUpdate(previous, REG_EXPAND_SZ if previous is not None else None)
        inserted = set(entries).difference(_split_path_value(previous or ""))
        parts = [p for p in current.split(";") if p not in inserted]
        if parts:
            return _RegistryUpdate(";".join(parts), REG_EXPAND_SZ)
        return _RegistryUpdate(None, None)

    if current != str(entries):
        return _RegistryUpdate(current, REG_SZ)
    if previous is None:
        return _RegistryUpdate(None, None)
    return _RegistryUpdate(previous, REG_SZ)


def _load_state() -> dict[str, Any]:
    if _STATE_FILE.exists():
        return json.loads(_STATE_FILE.read_text(encoding="utf-8"))
    return {"registered": {}}


def _save_state(state: dict[str, Any]) -> None:
    _atomic_write_json(_STATE_FILE, state)


def _restore_environment(
    spec: dict[str, Any], previous: dict[str, str | None], types: dict[str, int]
) -> None:
    """Remove the changes applied by this registration, preserving later edits."""
    for var, entries in spec.items():
        try:
            current = hkcu.get_registry_value("Environment", var)
        except RegistryValueNotFoundError:
            continue
        original = previous.get(var)
        update = _unregistration_update(current.data, entries, original)
        if update.value is None:
            hkcu.delete_registry_value("Environment", var)
        elif update.value == original:
            value_type = types.get(var, update.value_type)
            if (current.data, current.type) != (original, value_type):
                hkcu.put_registry_value("Environment", var, original, value_type=value_type)
        elif update.value != current.data:
            hkcu.put_registry_value("Environment", var, update.value, value_type=current.type)


def register_toolchain(install_id: str, install_root: Path) -> None:
    """Apply one kit to the user environment and retain the information needed to undo it."""
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    spec = _env_vars_for_spec(json.loads((install_root / "env.json").read_bytes()))
    with FileLock(str(_LOCK_FILE), timeout=_LOCK_TIMEOUT):
        state = _load_state()
        registered = state.setdefault("registered", {})
        existing = registered.get(install_id)
        if isinstance(existing, dict) and existing.get("spec") == spec:
            return
        if state.get("current") or registered:
            raise RuntimeError("Run 'portablemsvc unregister' before registering a different kit.")

        previous, types = _capture_previous_env(spec)
        _backup_path("Path")
        _backup_all_env_vars(install_id, previous)
        registered[install_id] = {
            "path": str(install_root.resolve()),
            "spec": spec,
            "previous_env": previous,
            "previous_types": types,
        }
        state["current"] = install_id
        try:
            for var, entries in spec.items():
                update = _registration_update(previous[var] or "", entries)
                hkcu.put_registry_value(
                    "Environment", var, update.value, value_type=update.value_type
                )
            _save_state(state)
        except (RegistryError, OSError):
            _restore_environment(spec, previous, types)
            raise
        broadcast_setting_change("Environment")


def unregister_toolchain(install_id: str | None = None) -> str:
    """Undo a registration using its snapshot, even if the kit has gone away."""
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(_LOCK_FILE), timeout=_LOCK_TIMEOUT):
        state = _load_state()
        iid = install_id or state.get("current")
        if not iid:
            raise RuntimeError("No current registration found. Specify --id to select one.")
        saved = state["registered"].get(iid)
        if not saved:
            raise RuntimeError(f"Toolchain {iid} is not registered")
        record: dict[str, Any] = {"path": saved} if isinstance(saved, str) else saved
        spec = record.get("spec")
        if spec is None:
            # Older releases stored the path only. Leave the record intact if it is offline.
            env_path = Path(record["path"]) / "env.json"
            spec = _env_vars_for_spec(json.loads(env_path.read_bytes()))

        _restore_environment(spec, record.get("previous_env", {}), record.get("previous_types", {}))
        broadcast_setting_change("Environment")
        del state["registered"][iid]
        if state.get("current") == iid:
            del state["current"]
        _save_state(state)
        return iid


def check_long_paths_enabled() -> bool:
    """Check if Windows long path support is enabled.

    Long paths (>260 chars) require the LongPathsEnabled registry value
    to be set to 1 in HKLM\\SYSTEM\\CurrentControlSet\\Control\\Filesystem.

    This is important for msiexec which can fail silently when paths
    exceed MAX_PATH (260 characters).

    Returns True if enabled or if registry cannot be read (assume modern Windows).
    """
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem"
        ) as key:
            value, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
            return value == 1
    except (OSError, ImportError):
        # Assume enabled on modern Windows if we can't read
        return True


def warn_if_long_paths_disabled():
    """Log a warning if long paths are not enabled."""
    if not check_long_paths_enabled():
        logger.warning(
            "Windows long path support is not enabled. This may cause issues "
            "with MSI extraction if paths exceed 260 characters. "
            "Consider enabling LongPathsEnabled in registry: "
            "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem\\LongPathsEnabled=1"
        )
