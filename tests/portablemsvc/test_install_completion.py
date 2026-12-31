import copy
import hashlib
import json
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import pytest
from filelock import FileLock
from typer.testing import CliRunner

from portablemsvc import cli, controller, install_output, install_status
from portablemsvc.install_status import InstallationDatabaseError, find_matching_install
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
    monkeypatch.setattr(install_output, "TEMP_DIR", temp)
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


@pytest.mark.parametrize("failure", ["activation", "lockfile"])
def test_metadata_failure_does_not_record_installation(installation, monkeypatch, failure):
    source, output, db = installation

    def fail(*args, **kwargs):
        raise OSError("simulated metadata failure")

    if failure == "activation":
        monkeypatch.setattr(controller, "_write_activation_scripts", fail)
    else:
        monkeypatch.setattr(Lockfile, "write", fail)
    with pytest.raises(OSError, match="simulated metadata failure"):
        controller.install_from_lockfile(
            lockfile_path=source, output_dir=output, accept_license=True
        )
    assert not db.exists()
    assert not output.exists()


def test_database_is_written_once_after_activation_and_lockfile(installation, monkeypatch):
    source, output, db = installation
    writes = []
    write = install_status._atomic_write_json

    def observe(path, data):
        assert (output / "activate.cmd").is_file()
        assert (output / "portablemsvc.lock").is_file()
        writes.append(path)
        write(path, data)

    monkeypatch.setattr(install_status, "_atomic_write_json", observe)
    result = controller.install_from_lockfile(
        lockfile_path=source, output_dir=output, accept_license=True
    )
    assert writes == [db]
    record = json.loads(db.read_text())[result["install_id"]]
    assert record["path"] == str(output.resolve())
    assert (output / "activate.cmd").exists()
    assert (
        json.loads((output / "portablemsvc.lock").read_text())["install_id"] == result["install_id"]
    )
    assert not next(output.rglob("cl.exe")).with_name("vctip.exe").exists()
    assert json.loads((output / "env.json").read_text())["CC"] == str(next(output.rglob("cl.exe")))


@pytest.mark.parametrize("failure", ["activation", "lockfile", "publication", "database"])
def test_replacement_failure_preserves_old_directory_and_database(
    installation, monkeypatch, failure
):
    source, output, db = installation
    output.mkdir()
    (output / "portablemsvc.lock").write_text('{"lockfile_version":"1.0","install_id":"old"}')
    (output / ".portablemsvc-install").write_text("old")
    (output / "old-compiler").write_bytes(b"previous installation")
    db.parent.mkdir()
    old_db = {"old": {"path": str(output), "host": "x64", "targets": ["x64"]}}
    db.write_text(json.dumps(old_db))

    def fail(*args, **kwargs):
        raise OSError("simulated failure")

    if failure == "activation":
        monkeypatch.setattr(controller, "_write_activation_scripts", fail)
    elif failure == "lockfile":
        monkeypatch.setattr(Lockfile, "write", fail)
    elif failure == "database":
        monkeypatch.setattr("portablemsvc.install_status._atomic_write_json", fail)
    else:
        rename = Path.rename

        def failing_publish(self, target):
            if target == output and not (self / "old-compiler").exists():
                fail()
            return rename(self, target)

        monkeypatch.setattr(Path, "rename", failing_publish)
    with pytest.raises(OSError, match="simulated failure"):
        controller.install_from_lockfile(
            lockfile_path=source, output_dir=output, accept_license=True
        )
    assert (output / "old-compiler").read_bytes() == b"previous installation"
    assert json.loads(db.read_text()) == old_db


def test_missing_target_libraries_cannot_be_published(installation):
    source, output, db = installation
    data = json.loads(source.read_text())
    data["targets"] = ["x64", "x86"]
    source.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Incomplete compiler/SDK layout"):
        controller.install_from_lockfile(
            lockfile_path=source, output_dir=output, accept_license=True
        )
    assert not output.exists()
    assert not db.exists()


@pytest.mark.parametrize("previous_lockfile", [False, True])
@pytest.mark.parametrize("failure", ["database", "external-lockfile"])
@pytest.mark.parametrize("location", ["external", "inside-output", "external-dotdot"])
def test_replacement_failure_restores_external_lockfile(
    installation, monkeypatch, previous_lockfile, failure, location
):
    source, output, db = installation
    output.mkdir()
    (output / "portablemsvc.lock").write_text('{"lockfile_version":"1.0","install_id":"old"}')
    (output / ".portablemsvc-install").write_text("old")
    (output / "old-compiler").write_bytes(b"previous installation")
    db.parent.mkdir()
    old_db = {"old": {"path": str(output), "host": "x64", "targets": ["x64"]}}
    db.write_text(json.dumps(old_db))
    external = (source.parent if location == "external" else output) / "exported.lock"
    if location == "external-dotdot":
        external = output / ".." / "exported.lock"
    old_bytes = source.read_bytes() + b"\r\n  "
    if previous_lockfile:
        external.write_bytes(old_bytes)

    if failure == "database":

        def fail_database(*args, **kwargs):
            raise OSError("simulated database failure")

        monkeypatch.setattr(controller, "_record_completed_install", fail_database)
    else:
        write = Lockfile.write

        def fail_external_write(self, path):
            write(self, path)
            if path.resolve() == external.resolve():
                raise OSError("simulated external-lockfile failure")

        monkeypatch.setattr(Lockfile, "write", fail_external_write)

    lock = Lockfile.load(source)
    filename = lock.data["files"][0]["filename"]
    with pytest.raises(OSError, match="simulated .* failure"):
        controller._complete_install(
            {filename: source.parent / filename},
            output,
            "x64",
            ["x64"],
            lock,
            lockfile_path=external,
        )
    assert (output / "old-compiler").read_bytes() == b"previous installation"
    assert json.loads(db.read_text()) == old_db
    if previous_lockfile:
        assert external.read_bytes() == old_bytes
    else:
        assert not external.exists()
    assert not list(external.parent.glob(".backup-*"))


@pytest.mark.parametrize("location", ["external", "inside-output"])
def test_successful_install_exports_the_completed_lockfile(installation, location):
    source, output, db = installation
    external = (source.parent if location == "external" else output) / "locks" / "exported.lock"
    lock = Lockfile.load(source)
    filename = lock.data["files"][0]["filename"]
    result = controller._complete_install(
        {filename: source.parent / filename},
        output,
        "x64",
        ["x64"],
        lock,
        lockfile_path=external,
    )
    assert external.read_bytes() == (output / "portablemsvc.lock").read_bytes()
    assert json.loads(external.read_bytes())["install_id"] == result["install_id"]
    assert result["install_id"] in json.loads(db.read_bytes())


@pytest.mark.parametrize("length", [239, 244, 249])
@pytest.mark.parametrize("long_parent", [False, True])
def test_single_short_stage_preserves_supported_paths(
    installation, monkeypatch, length, long_parent
):
    from portablemsvc import extract

    source, _, _ = installation
    member = "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/Microsoft.VisualStudio.Telemetry.dll"
    extra = length - len(str(source.parent / member)) - 1
    if extra < 4:
        pytest.skip("test root already exceeds requested length")
    path = source.parent / ("d" * extra)
    if long_parent:
        path = source.parent / ("p" * (extra - 2)) / "k"
    assert len(str(path / member)) == length
    seen = []
    extract_zip = extract._extract_zip_file

    def observe(archive, stage):
        seen.append(stage)
        return extract_zip(archive, stage)

    monkeypatch.setattr(extract, "_extract_zip_file", observe)
    controller.install_from_lockfile(lockfile_path=source, output_dir=path, accept_license=True)
    assert len(seen) == 1
    assert seen[0].parent == path.parent
    assert len(str(seen[0] / member)) <= length + 9  # legacy extractor overhead
    assert not seen[0].exists()
    assert (path / "activate.cmd").is_file()
    assert Path(json.loads((path / "env.json").read_bytes())["CC"]).is_relative_to(path)


@pytest.mark.parametrize("difference", ["servicing", "targets"])
def test_overlapping_default_installs_preserve_both_configurations(
    installation, monkeypatch, difference
):
    source, _, db = installation
    monkeypatch.setattr(install_output, "DATA_DIR", source.parent / "data")
    first_lock = Lockfile.load(source)
    second_lock = copy.deepcopy(first_lock)
    filename = first_lock.data["files"][0]["filename"]
    first_archive = source.parent / filename
    second_archive = source.parent / "second.vsix"
    with (
        zipfile.ZipFile(first_archive) as original,
        zipfile.ZipFile(second_archive, "w") as variant,
    ):
        for name in original.namelist():
            content = original.read(name)
            if difference == "servicing" and name.endswith("/cl.exe"):
                content = b"serviced compiler"
            variant.writestr(name, content)
        if difference == "targets":
            second_lock.data["targets"].append("x86")
            for name in original.namelist():
                if "/x64/" in name:
                    variant.writestr(name.replace("/x64/", "/x86/"), original.read(name))
    second_hash = hashlib.sha256(second_archive.read_bytes()).hexdigest()
    second_lock.data["files"][0]["sha256"] = second_hash
    second_source = source.parent / "second.lock"
    second_lock.write(second_source)

    def download(files, **kwargs):
        archive = second_archive if files[filename]["hash"] == second_hash else first_archive
        return {filename: archive}

    monkeypatch.setattr(controller, "download_files", download)
    first_staged = threading.Event()
    second_lock_attempt = threading.Event()
    task = threading.local()
    write_activation = controller._write_activation_scripts
    acquire = FileLock.acquire

    def pause_first_install(*args, **kwargs):
        if not task.second:
            first_staged.set()
            assert second_lock_attempt.wait(10), "Second installation never attempted its lock"
        return write_activation(*args, **kwargs)

    def observe_lock(self, *args, **kwargs):
        if getattr(task, "second", False) and str(self.lock_file).endswith(
            (".selection.lock", ".install.lock")
        ):
            second_lock_attempt.set()
        return acquire(self, *args, **kwargs)

    monkeypatch.setattr(controller, "_write_activation_scripts", pause_first_install)
    monkeypatch.setattr(FileLock, "acquire", observe_lock)

    def install(second):
        task.second = second
        return controller.install_from_lockfile(
            lockfile_path=second_source if second else source, accept_license=True
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(install, False)
        assert first_staged.wait(10), "First installation never reached staging"
        second = executor.submit(install, True)
        first_result = first.result(timeout=20)
        second_result = second.result(timeout=20)

    first_output = Path(first_result["path"])
    second_output = Path(second_result["path"])
    assert first_output != second_output
    assert first_output.name == "msvc-14.44.17.14_sdk-26100"
    assert (first_output / "VC/Tools/MSVC/14.44.35207/bin/Hostx64/x64/cl.exe").read_bytes() == (
        b"fixture"
    )
    assert (
        json.loads((first_output / "portablemsvc.lock").read_bytes())["files"]
        == (first_lock.data["files"])
    )
    assert (
        json.loads((second_output / "portablemsvc.lock").read_bytes())["targets"]
        == (second_lock.data["targets"])
    )
    records = json.loads(db.read_bytes())
    assert {record["path"] for record in records.values()} == {
        str(first_output),
        str(second_output),
    }


@pytest.mark.parametrize("rollback", [True, False])
def test_reader_waits_until_replacement_finishes(installation, monkeypatch, rollback):
    source, output, _ = installation
    controller.install_from_lockfile(lockfile_path=source, output_dir=output, accept_license=True)
    pin = Lockfile.load(source)
    archive = source.parent / "fixture.vsix"
    with zipfile.ZipFile(archive, "a") as payload:
        payload.writestr("Contents/servicing.txt", b"updated")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    pin.data["files"][0]["sha256"] = digest
    pin.write(source)
    published = threading.Event()
    finish = threading.Event()
    reading = threading.Event()
    record = controller._record_completed_install

    def pause(*args):
        published.set()
        assert finish.wait(10)
        if rollback:
            raise OSError("simulated database failure")
        record(*args)

    def lookup():
        reading.set()
        return find_matching_install({archive.name: digest}, "x64", ["x64"], output_dir=output)

    monkeypatch.setattr(controller, "_record_completed_install", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(
            controller.install_from_lockfile,
            lockfile_path=source,
            output_dir=output,
            accept_license=True,
        )
        try:
            assert published.wait(10)
            reader = pool.submit(lookup)
            assert reading.wait(5)
            assert not wait([reader], timeout=0.25).done
        finally:
            finish.set()
        if rollback:
            with pytest.raises(OSError, match="simulated database"):
                writer.result(timeout=10)
            assert reader.result(timeout=10) is None
        else:
            result = writer.result(timeout=10)
            match = reader.result(timeout=10)
            assert match and match[0] == result["install_id"]
