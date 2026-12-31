import copy

import pytest
from test_catalog_fixtures import catalog

from portablemsvc.manifest_2026 import detect_vs_generation, resolve_msvc_2026
from portablemsvc.parse_manifest import _build_package_lookup, available_versions, parse_vs_manifest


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


def test_legacy_compiler_uses_released_runtime_only_when_its_own_is_absent():
    manifest = catalog("vs2026")
    direct = "microsoft.vc.14.44.17.14.crt.redist.x64.base"
    shared = "Microsoft.VC.14.51.CRT.Redist.X64.base"
    dependencies = {
        shared: "14.51.36247",
        "Microsoft.VisualCpp.CRT.Redist.Resources": "14.51.36247",
    }
    manifest["packages"].append(
        {
            "id": "Microsoft.VisualCpp.CRT.Redist.X64",
            "version": "14.51.36247",
            "dependencies": dependencies,
        }
    )
    assert direct in parse_vs_manifest(manifest, msvc_version="14.44")["msvc_packages"]

    # Model the 14.43 layout using the legacy compiler in the trimmed fixture.
    manifest["packages"] = [p for p in manifest["packages"] if p["id"].lower() != direct]
    assert "14.44" in available_versions(manifest)["msvc"]
    parsed = parse_vs_manifest(manifest, msvc_version="14.44.17.14")
    assert parsed["selected_msvc"]["toolset_version"] == "14.44"
    assert shared.lower() in parsed["msvc_packages"]
    assert parsed["msvc_payloads"][shared + ".vsix"]["package"] == shared.lower()

    dependencies[shared] = "99.0"
    with pytest.raises(ValueError, match="Required compiler package not found"):
        parse_vs_manifest(manifest, msvc_version="14.44")


def test_vs2026_payloads_match_frozen_package_records():
    from pathlib import PureWindowsPath

    manifest = catalog("vs2026")
    lookup = _build_package_lookup(manifest)
    parsed = parse_vs_manifest(manifest)
    expected_compiler = {}
    # The established x64 component set, with the modern ID stem substituted.
    old = catalog("vs2022-expected")
    for payload in old["msvc_payloads"].values():
        pid = payload["package"].replace("14.44.17.14", "14.51")
        record = next(p for p in lookup[pid] if p.get("language") in (None, "en-US"))
        for item in record["payloads"]:
            expected_compiler[item["fileName"]] = {
                "url": item["url"],
                "sha256": item["sha256"],
                "package": pid,
            }
    assert parsed["msvc_payloads"] == expected_compiler
    expected_sdk = {}
    for payload in lookup["win11sdk_10.0.28000"][0]["payloads"]:
        name = PureWindowsPath(payload["fileName"]).name
        if name in old["sdk_payloads"]:
            expected_sdk[name] = {
                "url": payload["url"],
                "sha256": payload["sha256"],
                "package": "sdk",
            }
    assert parsed["sdk_payloads"] == expected_sdk
    assert len(expected_sdk) == 12
    assert parsed["selected_sdk"]["manifest_version"] == "10.0.28000.4"


def test_legacy_sdk_skips_onecore_headers_but_requires_desktop_files():
    manifest = catalog("vs2026")
    # The trimmed fixture retains the 22621 component but omits its MSI list.
    sdk = next(p for p in manifest["packages"] if p["id"] == "Win11SDK_10.0.26100")
    sdk = {**sdk, "id": "Win11SDK_10.0.22621", "version": "10.0.22621.7"}
    sdk["payloads"] = [p for p in sdk["payloads"] if "OnecoreUap" not in p["fileName"]]
    manifest["packages"].append(sdk)

    assert available_versions(manifest)["sdk"] == ["22621", "26100", "28000"]
    parsed = parse_vs_manifest(manifest, sdk_version="22621")
    assert parsed["selected_sdk"]["build_number"] == "22621"
    assert not any("OnecoreUap" in name for name in parsed["sdk_payloads"])
    assert "Windows SDK Desktop Headers x64-x86_en-us.msi" in parsed["sdk_payloads"]
    assert "Windows SDK Desktop Libs x64-x86_en-us.msi" in parsed["sdk_payloads"]

    sdk["payloads"] = [p for p in sdk["payloads"] if "Desktop Headers x64" not in p["fileName"]]
    with pytest.raises(ValueError, match="Required SDK payload not found: .*Desktop Headers x64"):
        parse_vs_manifest(manifest, sdk_version="22621")


def test_required_sdk_msi_is_not_silently_skipped():
    manifest = catalog("vs2026")
    sdk = next(p for p in manifest["packages"] if p["id"] == "Win11SDK_10.0.28000")
    sdk["payloads"] = [p for p in sdk["payloads"] if "Desktop Libs x64" not in p["fileName"]]
    with pytest.raises(ValueError, match="Required SDK payload not found"):
        parse_vs_manifest(manifest)


def test_preview_selection_and_unsupported_arm32_are_explicit():
    assert (
        parse_vs_manifest(catalog("vs2026"), preview_tools=True)["selected_msvc"]["toolset_version"]
        == "14.52"
    )
    with pytest.raises(ValueError, match="Required compiler package not found"):
        parse_vs_manifest(catalog("vs2026"), targets=["arm"])
    with pytest.raises(ValueError, match="requires --vs-version 2026"):
        parse_vs_manifest(catalog("vs2022"), preview_tools=True)


@pytest.mark.parametrize("full", [False, True])
def test_search_choices_round_trip_through_install_resolution(full):
    data = catalog("vs2026")
    choices = available_versions(data, full=full)
    assert choices["msvc"] == (
        ["14.44.17.14", "14.51.36260", "14.52.36725"] if full else ["14.44", "14.51", "14.52"]
    )
    assert choices["sdk"] == ["26100", "28000"]
    for version in choices["msvc"]:
        parsed = parse_vs_manifest(data, msvc_version=version)
        field = "package_version" if full else "toolset_version"
        assert parsed["selected_msvc"][field] == version
    for build in choices["sdk"]:
        assert parse_vs_manifest(data, sdk_version=build)["selected_sdk"]["build_number"] == build


def test_search_omits_unavailable_redist_and_required_sdk_header():
    data = catalog("vs2026")
    data["packages"] = [
        p
        for p in data["packages"]
        if p["id"].lower() != "microsoft.vc.14.44.17.14.crt.redist.x64.base"
    ]
    sdk = next(p for p in data["packages"] if p["id"] == "Win11SDK_10.0.26100")
    sdk["payloads"] = [p for p in sdk["payloads"] if "OnecoreUap Headers x64" not in p["fileName"]]
    assert available_versions(data) == {"msvc": ["14.51", "14.52"], "sdk": ["28000"]}
