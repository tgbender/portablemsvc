import copy

import pytest
from test_catalog_fixtures import catalog

from portablemsvc.manifest_2026 import detect_vs_generation, resolve_msvc_2026
from portablemsvc.parse_manifest import _build_package_lookup


@pytest.mark.parametrize(("name", "expected"), [("vs2022", 2022), ("vs2026", 2026)])
def test_generation_uses_catalog_identity(name, expected):
    assert detect_vs_generation(catalog(name)) == expected


@pytest.mark.parametrize(
    "info",
    [
        {},
        {"buildVersion": "18.0", "productLine": "Dev17"},
        {"buildVersion": "19.0", "productLine": "Dev19"},
    ],
)
def test_unknown_or_conflicting_generation_is_rejected(info):
    with pytest.raises(ValueError, match="catalog identity"):
        detect_vs_generation({"info": info})


def test_default_released_compiler_is_not_highest_preview():
    packages = _build_package_lookup(catalog("vs2026"))
    result = resolve_msvc_2026(packages, "x64", ["x64"])
    selected = result["selected_msvc"]
    assert selected["toolset_version"] == "14.51"
    assert selected["package_version"] == "14.51.36260"
    assert "14.52" in result["msvc_versions"]
    assert result["packages"]["microsoft.vc.14.51.crt.headers.base"][0]["version"] == "14.51.36244"
    assert (
        result["packages"]["microsoft.vc.14.51.crt.x64.desktop.base"][0]["version"] == "14.51.36254"
    )


def test_preview_and_explicit_version_are_distinct_choices():
    packages = _build_package_lookup(catalog("vs2026"))
    preview = resolve_msvc_2026(packages, "x64", ["x64"], preview_tools=True)
    assert preview["selected_msvc"]["toolset_version"] == "14.52"
    pinned = resolve_msvc_2026(packages, "x64", ["x64"], "14.51.36260")
    assert pinned["selected_msvc"]["package_version"] == "14.51.36260"
    legacy = resolve_msvc_2026(packages, "x64", ["x64"], "14.44")
    assert legacy["selected_msvc"]["package_version"] == "14.44.17.14"


def test_missing_required_package_fails_before_download():
    packages = _build_package_lookup(catalog("vs2026"))
    packages.pop("microsoft.vc.14.51.crt.headers.base")
    with pytest.raises(ValueError, match="Required compiler package not found"):
        resolve_msvc_2026(packages, "x64", ["x64"])


def test_released_alias_must_resolve_to_its_declared_compiler():
    packages = copy.deepcopy(_build_package_lookup(catalog("vs2026")))
    packages["microsoft.visualcpp.tools.hostx64.targetx64"][0]["dependencies"][
        "Microsoft.VC.14.51.Tools.HostX64.TargetX64.base"
    ] = "99.0"
    with pytest.raises(ValueError, match="Required compiler package not found"):
        resolve_msvc_2026(packages, "x64", ["x64"])
