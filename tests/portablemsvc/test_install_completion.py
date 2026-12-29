import hashlib
import json
import zipfile

import pytest

from portablemsvc import controller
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
