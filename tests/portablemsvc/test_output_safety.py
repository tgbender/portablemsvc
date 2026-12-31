import json
from pathlib import Path

import pytest

from portablemsvc import controller
from portablemsvc.install_output import validate_replaceable_output_dir


def local_kit(root, monkeypatch):
    root.mkdir()
    (root / "portablemsvc.lock").write_text(
        json.dumps({"lockfile_version": "1.0", "install_id": "old"})
    )
    (root / "env.json").write_text("{}")
    (root / "activate.cmd").touch()
    db = root.parent / "config"
    db.mkdir()
    monkeypatch.setattr("portablemsvc.install_status.CONFIG_DIR", db)
    (db / "installed.json").write_text(
        json.dumps({"old": {"path": str(root), "host": "x64", "targets": ["x64"]}})
    )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("entry", ["replay", "catalog"])
def test_project_lock_cannot_authorize_directory_replacement(
    tmp_path, monkeypatch, entry, existing
):
    kit = tmp_path / "real"
    local_kit(kit, monkeypatch)
    if not existing:
        (tmp_path / "config" / "installed.json").unlink()
    project = tmp_path / "project"
    project.mkdir()
    keep = project / "README.md"
    keep.write_text("keep me")
    pin = project / "portablemsvc.lock"
    pin.write_bytes((kit / pin.name).read_bytes())

    def unexpected(*args, **kwargs):
        pytest.fail("reached download with a project as output")

    monkeypatch.setattr(controller, "download_files", unexpected)
    monkeypatch.setattr(controller, "get_vs_manifest", unexpected)
    with pytest.raises(ValueError, match="Refusing to replace"):
        if entry == "replay":
            controller.install_from_lockfile(
                lockfile_path=pin, output_dir=project, accept_license=True
            )
        else:
            controller.install_msvc(output_dir=project, accept_license=True)
    assert keep.read_text() == "keep me"


def test_legacy_kit_requires_matching_local_record(tmp_path: Path, monkeypatch):
    root = tmp_path / "kit"
    local_kit(root, monkeypatch)
    validate_replaceable_output_dir(root)
    (tmp_path / "config" / "installed.json").unlink()
    with pytest.raises(ValueError, match="Refusing to replace"):
        validate_replaceable_output_dir(root)
