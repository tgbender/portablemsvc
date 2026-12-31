import copy
import json

from portablemsvc.install_output import _default_output_dir
from portablemsvc.install_status import find_matching_install
from portablemsvc.lockfile import Lockfile


def recorded_install(tmp_path):
    root = tmp_path / "installed"
    compiler = root / "VC/Tools/MSVC/14.44.35207"
    binary = compiler / "bin/Hostx64/x64/cl.exe"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"compiler")
    for name in ("link.exe", "lib.exe"):
        binary.with_name(name).touch()
    sdk = root / "Windows Kits/10"
    for path in (
        compiler / "include/vcruntime.h",
        compiler / "lib/x64/libcmt.lib",
        sdk / "Include/10.0.26100.0/ucrt/stdio.h",
        sdk / "Include/10.0.26100.0/um/windows.h",
        sdk / "Lib/10.0.26100.0/ucrt/x64/libucrt.lib",
        sdk / "Lib/10.0.26100.0/um/x64/kernel32.lib",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    for script in ("activate.cmd", "activate.ps1", "activate.xsh"):
        (root / script).touch()
    (root / "env.json").write_text(json.dumps({"CC": str(binary)}))
    files = {"compiler.vsix": "a" * 64, "sdk.msi": "b" * 64, "sdk.cab": "c" * 64}
    lock = {
        "lockfile_version": "1.0",
        "host": "x64",
        "targets": ["x64"],
        "resolved": {
            "msvc": {"toolset_version": "14.44", "package_version": "14.44.17.14"},
            "sdk": {"build_number": "26100", "version": "10.0.26100.0"},
        },
        "files": [
            {"filename": n, "sha256": h, "url": "https://example.test/" + n}
            for n, h in files.items()
        ],
    }
    (root / "portablemsvc.lock").write_text(json.dumps(lock))
    db = tmp_path / "installed.json"
    db.write_text(
        json.dumps(
            {
                "existing": {
                    "path": str(root),
                    "host": "x64",
                    "targets": ["x64"],
                    "msvc_vctools_version": "14.44.35207",
                    "sdk_version": "10.0.26100.0",
                }
            }
        )
    )
    return root, db, files


def test_legacy_lock_reuse_requires_exact_payloads(tmp_path):
    _, db, files = recorded_install(tmp_path)
    match = find_matching_install(files, "x64", ["x64"], db_path=db)
    assert match is not None
    assert match[0] == "existing"
    files["sdk.cab"] = "d" * 64
    assert find_matching_install(files, "x64", ["x64"], db_path=db) is None


def test_servicing_cab_change_prevents_normal_reuse(tmp_path):
    _, db, files = recorded_install(tmp_path)
    primary = {n: h for n, h in files.items() if not n.endswith(".cab")}
    match = find_matching_install(
        primary, "x64", ["x64"], cab_hashes={"sdk.cab": "c" * 64}, db_path=db
    )
    assert match is not None
    assert match[0] == "existing"
    assert (
        find_matching_install(primary, "x64", ["x64"], cab_hashes={"sdk.cab": "d" * 64}, db_path=db)
        is None
    )


def test_partial_or_telemetry_containing_install_is_not_reused(tmp_path):
    root, db, files = recorded_install(tmp_path)
    telemetry = root / "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/vctip.exe"
    telemetry.touch()
    assert find_matching_install(files, "x64", ["x64"], db_path=db) is None
    telemetry.unlink()
    (root / "env.json").unlink()
    assert find_matching_install(files, "x64", ["x64"], db_path=db) is None


def test_reuse_respects_explicit_output_and_architecture(tmp_path):
    _, db, files = recorded_install(tmp_path)
    assert find_matching_install(files, "x64", ["x86"], db_path=db) is None
    assert find_matching_install(files, "x86", ["x64"], db_path=db) is None
    assert (
        find_matching_install(files, "x64", ["x64"], output_dir=tmp_path / "other", db_path=db)
        is None
    )


def test_default_destinations_preserve_existing_target_and_servicing_build(tmp_path, monkeypatch):
    monkeypatch.setattr("portablemsvc.install_output.DATA_DIR", tmp_path)
    lock = Lockfile(channel="release", host="x64", targets=["x64"])
    lock.data["files"] = [{"filename": "sdk.msi", "sha256": "a" * 64}]
    original = _default_output_dir(lock, "14.44.17.14", "26100")
    assert original.name == "msvc-14.44.17.14_sdk-26100"
    original.mkdir()
    (original / "portablemsvc.lock").write_text(json.dumps(lock.data))
    assert _default_output_dir(lock, "14.44.17.14", "26100") == original
    more_targets = copy.deepcopy(lock)
    more_targets.data["targets"].append("x86")
    expanded = _default_output_dir(more_targets, "14.44.17.14", "26100")
    assert expanded != original
    assert "x64-x86" in expanded.name
    lock.data["files"][0]["sha256"] = "b" * 64
    serviced = _default_output_dir(lock, "14.44.17.14", "26100")
    assert serviced not in (original, expanded)
    assert (original / "portablemsvc.lock").exists()


def test_cli_lockfile_lookup_rejects_a_different_sdk_servicing_payload(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from portablemsvc.cli import app

    root, db, _ = recorded_install(tmp_path)
    monkeypatch.setattr("portablemsvc.install_status.CONFIG_DIR", db.parent)
    requested = json.loads((root / "portablemsvc.lock").read_text())
    requested["resolved"] = {
        "msvc": {"toolset_version": "14.44", "package_version": "14.44.17.14"},
        "sdk": {"build_number": "26100", "version": "10.0.26100.0"},
    }
    path = tmp_path / "requested.lock"
    path.write_text(json.dumps(requested))
    runner = CliRunner()
    result = runner.invoke(app, ["get-path", "--lockfile", str(path)])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == str(root)
    requested["files"][-1]["sha256"] = "d" * 64
    path.write_text(json.dumps(requested))
    for command in ("get-path", "get-activate"):
        result = runner.invoke(app, [command, "--lockfile", str(path)])
        assert result.exit_code == 1
        assert "No install found for lockfile" in result.output


def test_malformed_local_pin_does_not_hide_valid_candidate(tmp_path, caplog):
    root, db, files = recorded_install(tmp_path)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "portablemsvc.lock").write_text("[]")
    first = {"bad": {"path": str(bad), "host": "x64", "targets": ["x64"]}}
    db.write_text(json.dumps({**first, **json.loads(db.read_text())}))
    match = find_matching_install(files, "x64", ["x64"], db_path=db)
    assert match is not None and match[0] == "existing"
    assert str(bad) in caplog.text


def test_target_order_is_part_of_destination_identity(tmp_path, monkeypatch):
    monkeypatch.setattr("portablemsvc.install_output.DATA_DIR", tmp_path)
    lock = Lockfile(channel="release", host="x64", targets=["x64", "x86"])
    root = _default_output_dir(lock, "14.44.17.14", "26100")
    root.mkdir()
    lock.write(root / "portablemsvc.lock")
    lock.data["targets"].reverse()
    assert _default_output_dir(lock, "14.44.17.14", "26100") != root
