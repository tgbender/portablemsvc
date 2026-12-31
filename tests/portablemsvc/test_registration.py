"""Exercise real registration state transitions with a memory-backed HKCU."""

import json
import shutil

import pytest
from winregenv import (
    REG_EXPAND_SZ,
    REG_SZ,
    RegistryError,
    RegistryValue,
    RegistryValueNotFoundError,
)

from portablemsvc import registry_helpers as registry


class MemoryRegistry:
    def __init__(self):
        self.values = {"CC": ("clang", REG_SZ), "PATH": (r"%USERPROFILE%\bin", REG_EXPAND_SZ)}
        self.fail_delete = False

    def get_registry_value(self, key, name):
        if name not in self.values:
            raise RegistryValueNotFoundError(name)
        return RegistryValue(name, *self.values[name])

    def put_registry_value(self, key, name, value, value_type):
        self.values[name] = (value, value_type)

    def delete_registry_value(self, key, name):
        if self.fail_delete:
            raise RegistryError("denied")
        del self.values[name]


@pytest.fixture
def registration(tmp_path, monkeypatch):
    memory = MemoryRegistry()
    monkeypatch.setattr(registry, "hkcu", memory)
    monkeypatch.setattr(registry, "_STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(registry, "_LOCK_FILE", tmp_path / "state.lock")
    monkeypatch.setattr(registry, "broadcast_setting_change", lambda *_: None)
    monkeypatch.setattr(registry, "_backup_path", lambda *_: None)
    monkeypatch.setattr(registry, "_backup_all_env_vars", lambda *_: None)
    kit = tmp_path / "kit"
    kit.mkdir()
    spec = {"CC": "cl.exe", "PATH": ["tools"], "LIB": ["libs"], "TOOL_VERSIONS": {}}
    (kit / "env.json").write_text(json.dumps(spec))
    return kit, memory


@pytest.mark.parametrize("change", ["repeat", "replace", "delete"])
def test_unregister_restores_original_environment(registration, change):
    kit, memory = registration
    original = memory.values.copy()
    registry.register_toolchain("id", kit)
    assert memory.values["CC"][0] == "cl.exe"
    assert memory.values["PATH"][0].startswith("tools;")
    assert "TOOL_VERSIONS" not in memory.values
    if change == "repeat":
        registry.register_toolchain("id", kit)
    elif change == "replace":
        (kit / "env.json").write_text(json.dumps({"CC": "other.exe", "PATH": ["other"]}))
    else:
        shutil.rmtree(kit)
    registry.unregister_toolchain("id")
    assert memory.values == original
    assert registry._load_state() == {"registered": {}}


def test_repeat_keeps_user_edits_and_unregister_removes_only_added_entries(registration):
    kit, memory = registration
    memory.values["LIB"] = ("sdk;libs", REG_SZ)
    registry.register_toolchain("id", kit)
    memory.values["CC"] = ("custom-cc", REG_SZ)
    memory.values["PATH"] = ("tools;added-by-user", REG_EXPAND_SZ)
    registry.register_toolchain("id", kit)
    assert memory.values["CC"][0] == "custom-cc"
    registry.unregister_toolchain("id")
    assert memory.values == {
        "CC": ("custom-cc", REG_SZ),
        "PATH": ("added-by-user", REG_EXPAND_SZ),
        "LIB": ("sdk;libs", REG_SZ),
    }


def test_cleanup_is_retryable_after_a_registry_error(registration):
    kit, memory = registration
    original = memory.values.copy()
    registry.register_toolchain("id", kit)
    memory.fail_delete = True
    with pytest.raises(RegistryError, match="denied"):
        registry.unregister_toolchain("id")
    assert registry._load_state()["current"] == "id"
    memory.fail_delete = False
    registry.unregister_toolchain("id")
    assert memory.values == original


def test_failed_save_restores_environment(registration, monkeypatch):
    kit, memory = registration
    before = memory.values.copy()

    def fail(state):
        raise OSError("disk full")

    monkeypatch.setattr(registry, "_save_state", fail)
    with pytest.raises(OSError, match="disk full"):
        registry.register_toolchain("id", kit)
    assert memory.values == before


def test_switch_requires_unregistering_current_kit(registration):
    kit, memory = registration
    before = memory.values.copy()
    registry.register_toolchain("first", kit)
    with pytest.raises(RuntimeError, match="unregister"):
        registry.register_toolchain("second", kit)
    assert registry.unregister_toolchain() == "first"
    registry.register_toolchain("second", kit)
    assert registry.unregister_toolchain() == "second"
    assert memory.values == before


def test_legacy_registration_keeps_state_if_kit_is_temporarily_unavailable(registration):
    kit, memory = registration
    before = memory.values.copy()
    registry.register_toolchain("id", kit)
    state = registry._load_state()
    record = state["registered"]["id"]
    state["registered"]["id"] = {"path": str(kit), "previous_env": record["previous_env"]}
    registry._save_state(state)
    offline = kit.rename(kit.with_name("offline"))
    with pytest.raises((OSError, RuntimeError)):
        registry.unregister_toolchain("id")
    assert registry._load_state() == state
    offline.rename(kit)
    registry.unregister_toolchain("id")
    assert memory.values == before


def test_path_only_registration_uses_the_installed_spec(registration):
    kit, memory = registration
    registry.register_toolchain("id", kit)
    registry._save_state({"current": "id", "registered": {"id": str(kit)}})
    assert registry.unregister_toolchain() == "id"
    assert memory.values == {"PATH": (r"%USERPROFILE%\bin", REG_EXPAND_SZ)}
