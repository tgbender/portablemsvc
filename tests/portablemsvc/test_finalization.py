import json

import pytest

from portablemsvc.install import install_msvc_components


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    bin_dir = tmp_path / "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64"
    bin_dir.mkdir(parents=True)
    for name in ("cl.exe", "vctip.exe", "Microsoft.VisualStudio.Telemetry.dll", "vctip.exe.config"):
        (bin_dir / name).write_bytes(b"fixture")
    (tmp_path / "VC/Tools/MSVC/14.44.35207/include").mkdir()
    monkeypatch.setattr("portablemsvc.install.validate_install_layout", lambda *a: None)
    monkeypatch.setattr("portablemsvc.install._setup_debug_crt", lambda *a: None)
    monkeypatch.setattr("portablemsvc.install._setup_msdia140", lambda *a: None)
    monkeypatch.setattr("portablemsvc.install._collect_tool_versions", lambda *a: {})
    return tmp_path, bin_dir


def finalize(root):
    return install_msvc_components(
        root, "x64", ["x64"], "14.44", "14.44.17.14", "26100", "10.0.26100.0"
    )


def test_finalization_leaves_existing_record_untouched(candidate, monkeypatch):
    root, bin_dir = candidate
    config = root / "config"
    config.mkdir()
    monkeypatch.setattr("portablemsvc.install_status.CONFIG_DIR", config)
    db = config / "installed.json"
    previous = json.dumps({"existing": {"path": str(root), "host": "x64", "targets": ["x64"]}})
    db.write_text(previous)
    result = finalize(root)
    assert db.read_text() == previous
    assert result["msvc_vctools_version"] == "14.44.35207"
    assert (bin_dir / "cl.exe").exists()
    assert not (bin_dir / "vctip.exe").exists()
    assert not (bin_dir / "Microsoft.VisualStudio.Telemetry.dll").exists()
    # Preserve the v1 cleanup output, including the harmless companion config.
    assert (bin_dir / "vctip.exe.config").exists()


def test_failed_telemetry_cleanup_stops_finalization(candidate, monkeypatch):
    root, _ = candidate
    monkeypatch.setattr("portablemsvc.install._cleanup_unnecessary_files", lambda *a: None)
    with pytest.raises(RuntimeError, match="Telemetry artifact remains"):
        finalize(root)
