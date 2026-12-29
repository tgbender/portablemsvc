import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from portablemsvc import cli, controller
from portablemsvc.install_status import InstallationDatabaseError
from portablemsvc.lockfile import Lockfile


@pytest.fixture
def installation(tmp_path, monkeypatch):
    archive = tmp_path / "fixture.vsix"
    with zipfile.ZipFile(archive, "w") as z:
        for path in [
            "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/cl.exe",
            "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/link.exe",
            "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/lib.exe",
            "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/vctip.exe",
            "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/Microsoft.VisualStudio.Telemetry.dll",
            "VC/Tools/MSVC/14.44.35207/include/vcruntime.h",
            "VC/Tools/MSVC/14.44.35207/lib/x64/libcmt.lib",
            "Windows Kits/10/Include/10.0.26100.0/ucrt/stdio.h",
            "Windows Kits/10/Include/10.0.26100.0/um/windows.h",
            "Windows Kits/10/Lib/10.0.26100.0/ucrt/x64/libucrt.lib",
            "Windows Kits/10/Lib/10.0.26100.0/um/x64/kernel32.lib",
        ]:
            z.writestr("Contents/" + path, "fixture")
    lock = Lockfile(channel="release", host="x64", targets=["x64"])
    lock.set_resolved_versions(
        msvc_toolset_version="14.44",
        msvc_package_version="14.44.17.14",
        msvc_package_id="compiler",
        sdk_build_number="26100",
        sdk_version="10.0.26100.0",
        sdk_package_id="sdk",
    )
    lock.add_file(
        file_id="compiler",
        filename=archive.name,
        url="https://example.test/toolchain",
        sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        file_type="vsix",
        package_ref="compiler",
    )
    source = tmp_path / "input.lock"
    lock.write(source)
    config = tmp_path / "config"
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr("portablemsvc.install_status.CONFIG_DIR", config)
    monkeypatch.setattr("portablemsvc.extract.TEMP_DIR", temp)
    monkeypatch.setattr(controller, "download_files", lambda *a, **kw: {archive.name: archive})
    monkeypatch.setattr("portablemsvc.install._collect_tool_versions", lambda *a: {})
    return source, tmp_path / "output", config / "installed.json"


@pytest.mark.parametrize("problem", ["schema", "version", "path", "hash", "collision"])
def test_invalid_lockfile_fails_before_download_or_output_creation(
    installation, monkeypatch, problem
):
    source, output, db = installation
    data = json.loads(source.read_text())
    if problem == "schema":
        data["lockfile_version"] = "2.0"
    elif problem == "version":
        data["resolved"]["msvc"]["package_version"] = "../outside"
    elif problem == "path":
        data["files"][0]["filename"] = "..\\outside.vsix"
    elif problem == "hash":
        data["files"][0]["sha256"] = "incorrect"
    else:
        data["files"].append({**data["files"][0], "filename": "FIXTURE.VSIX", "sha256": "d" * 64})
    source.write_text(json.dumps(data))

    def unexpected_download(*args, **kwargs):
        pytest.fail("Invalid lockfile reached download")

    monkeypatch.setattr(controller, "download_files", unexpected_download)
    with pytest.raises(ValueError):
        controller.install_from_lockfile(
            lockfile_path=source, output_dir=output, accept_license=True
        )
    assert not db.exists()
    assert not output.exists()


@pytest.mark.parametrize("entry_point", ["lockfile", "catalog-force"])
def test_corrupt_database_fails_before_any_download(installation, monkeypatch, entry_point):
    source, output, db = installation
    db.parent.mkdir()
    db.write_text("interrupted or corrupted index")

    def network_must_not_start(*args, **kwargs):
        raise AssertionError("network work started despite an unusable database")

    monkeypatch.setattr(controller, "download_files", network_must_not_start)
    monkeypatch.setattr(controller, "get_vs_manifest", network_must_not_start)
    with pytest.raises(InstallationDatabaseError, match="installed.json"):
        if entry_point == "lockfile":
            controller.install_from_lockfile(
                lockfile_path=source, output_dir=output, accept_license=True
            )
        else:
            controller.install_msvc(output_dir=output, accept_license=True, force=True)
    assert db.read_text() == "interrupted or corrupted index"
    assert not output.exists()


@pytest.mark.parametrize("first", ["x64", "x86"])
def test_order_selects_the_requested_primary_compiler(installation, first):
    source, output, _ = installation
    archive = source.parent / "fixture.vsix"
    with zipfile.ZipFile(archive, "a") as payload:
        for name in payload.namelist():
            if "/x64/" in name:
                payload.writestr(name.replace("/x64/", "/x86/"), payload.read(name))
    pin = Lockfile.load(source)
    pin.data["files"][0]["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    pin.data["targets"] = [first, "x86" if first == "x64" else "x64"]
    pin.write(source)
    controller.install_from_lockfile(lockfile_path=source, output_dir=output, accept_license=True)
    pin.data["targets"].reverse()
    reversed_pin = source.parent / "x86-first.lock"
    pin.write(reversed_pin)
    second = source.parent / "x86-first"
    controller.install_from_lockfile(
        lockfile_path=reversed_pin, output_dir=second, accept_license=True
    )
    result = controller.install_from_lockfile(lockfile_path=reversed_pin, accept_license=True)
    assert result["already_installed"] and result["path"] == str(second)
    result = CliRunner().invoke(cli.app, ["get-path", "--lockfile", str(reversed_pin)])
    assert result.exit_code == 0, result.output
    spec = json.loads((Path(result.output.strip()) / "env.json").read_bytes())
    assert Path(spec["CC"]).parent.name == pin.data["targets"][0]
    activation = CliRunner().invoke(cli.app, ["get-activate", "--lockfile", str(reversed_pin)])
    assert activation.exit_code == 0 and str(second) in activation.output


@pytest.mark.parametrize("missing", ["kernel32.lib", "link.exe", "windows.h", "activate.ps1"])
def test_replay_repairs_incomplete_kit(installation, missing):
    source, output, _ = installation

    def replay():
        return controller.install_from_lockfile(
            lockfile_path=source, output_dir=output, accept_license=True
        )

    first = replay()
    required = next(output.rglob(missing))
    assert replay()["already_installed"]
    required.unlink()
    replacement = replay()
    assert not replacement["already_installed"]
    assert replacement["install_id"] == first["install_id"]
    assert required.is_file()
