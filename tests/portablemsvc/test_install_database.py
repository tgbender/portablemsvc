"""An unusable installed.json is reported clearly and never overwritten."""

import re

import pytest

from portablemsvc.install_status import (
    InstallationDatabaseError,
    find_matching_install,
    get_installed_versions,
    remove_installation,
    save_installed_version,
)

UNUSABLE = {
    "missing-fields": b'{"abc": {}}',
    "bad-targets": b'{"abc": {"path": "C:/kit", "host": "x64", "targets": "x64"}}',
    "truncated": b'{"abc": {',
    "list": b"[]",
    "non-record": b'{"abc": "not a record"}',
    "invalid-utf8": b'\xff\xfe{"abc": {}}',
}


@pytest.fixture(params=sorted(UNUSABLE))
def unusable_db(request, tmp_path):
    db = tmp_path / "installed.json"
    db.write_bytes(UNUSABLE[request.param])
    return db


@pytest.mark.parametrize("operation", ["read", "match", "save", "remove"])
def test_unusable_database_names_the_file_and_is_left_unchanged(unusable_db, tmp_path, operation):
    before = unusable_db.read_bytes()
    actions = {
        "read": lambda: get_installed_versions(unusable_db),
        "match": lambda: find_matching_install(
            {"a.msi": "0" * 64}, "x64", ["x64"], db_path=unusable_db
        ),
        "save": lambda: save_installed_version(
            output_dir=tmp_path / "toolchain",
            msvc_toolset_version="14.44",
            msvc_package_version="14.44.17.14",
            msvc_vctools_version="14.44.35207",
            sdk_version="10.0.26100.0",
            sdk_build_number="26100",
            host="x64",
            targets=["x64"],
            db_path=unusable_db,
        ),
        "remove": lambda: remove_installation("abc", db_path=unusable_db),
    }
    with pytest.raises(InstallationDatabaseError, match=re.escape(str(unusable_db))):
        actions[operation]()
    assert unusable_db.read_bytes() == before


def test_missing_database_is_empty(tmp_path):
    assert get_installed_versions(tmp_path / "installed.json") == {}
