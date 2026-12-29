"""VS 2022 targets the selected MSVC/SDK cannot build for fail before any download."""

import copy
import json
from pathlib import Path

import pytest

from portablemsvc.parse_manifest import parse_vs_manifest

CATALOG = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "vs2022.json").read_text(encoding="utf-8")
)
SDK_ID = "Win11SDK_10.0.26100"
CRT_X64 = "microsoft.vc.14.44.17.14.crt.x64.desktop.base"


def without(*, package: str | None = None, sdk_payload: str | None = None) -> dict:
    catalog = copy.deepcopy(CATALOG)
    if package:
        catalog["packages"] = [p for p in catalog["packages"] if p["id"].lower() != package]
    if sdk_payload:
        sdk = next(p for p in catalog["packages"] if p["id"] == SDK_ID)
        sdk["payloads"] = [p for p in sdk["payloads"] if p["fileName"] != sdk_payload]
    return catalog


def test_arm32_is_rejected_when_the_compiler_and_sdk_lack_it():
    # The frozen catalog pairs MSVC 14.44 with SDK 26100, which ships no ARM32 libraries.
    with pytest.raises(ValueError, match="Target arm is not available") as error:
        parse_vs_manifest(CATALOG, host="x64", targets=["x64", "arm"])
    assert "Windows SDK Desktop Libs arm-x86_en-us.msi" in str(error.value)
    assert "microsoft.vc.14.44.17.14.tools.hostx64.targetarm.base" in str(error.value)


def test_missing_sdk_libraries_reject_the_target():
    catalog = without(sdk_payload="Installers\\Windows SDK Desktop Libs x64-x86_en-us.msi")
    with pytest.raises(ValueError, match="Target x64 .*Desktop Libs x64"):
        parse_vs_manifest(catalog, host="x64", targets=["x64"])


def test_missing_desktop_crt_rejects_the_target():
    with pytest.raises(ValueError, match=f"Target x64 .*{CRT_X64}"):
        parse_vs_manifest(without(package=CRT_X64), host="x64", targets=["x64"])


def test_optional_sdk_headers_stay_optional():
    # SDKs 19041 and 22621 ship no OnecoreUap headers; installs from them still work.
    catalog = without(sdk_payload="Installers\\Windows SDK OnecoreUap Headers x64-x86_en-us.msi")
    parsed = parse_vs_manifest(catalog, host="x64", targets=["x64"])
    assert "Windows SDK Desktop Libs x64-x86_en-us.msi" in parsed["sdk_payloads"]


def test_supported_target_still_parses():
    # The frozen catalog is trimmed to x64 compiler packages.
    parsed = parse_vs_manifest(CATALOG, host="x64", targets=["x64"])
    assert CRT_X64 in parsed["msvc_packages"]
