"""Frozen real catalogs protect package selection from upstream changes."""

import json
from pathlib import Path

import pytest

from portablemsvc.parse_manifest import parse_vs_manifest

FIXTURES = Path(__file__).parents[1] / "fixtures"


def catalog(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def test_vs2022_exact_resolution_baseline():
    parsed = parse_vs_manifest(catalog("vs2022"))
    expected = catalog("vs2022-expected")
    for key, value in expected.items():
        actual = parsed[key]
        if key == "selected_sdk":
            actual = {k: v for k, v in actual.items() if k != "package_info"}
        assert actual == value, key


def test_vs2026_fixture_preserves_mixed_package_names():
    packages = {p["id"] for p in catalog("vs2026")["packages"]}
    assert "Microsoft.VC.14.44.17.14.Tools.HostX64.TargetX64.base" in packages
    assert "Microsoft.VC.14.51.Tools.HostX64.TargetX64.base" in packages
    assert "Microsoft.VC.14.52.Tools.HostX64.TargetX64.base" in packages


@pytest.mark.parametrize("separator", ["/", "\\"])
def test_sdk_path_separators_preserve_exact_payloads(separator):
    manifest = catalog("vs2022")
    for package in manifest["packages"]:
        for payload in package.get("payloads", []):
            payload["fileName"] = payload["fileName"].replace("\\", separator)
    assert parse_vs_manifest(manifest)["sdk_payloads"] == catalog("vs2022-expected")["sdk_payloads"]
