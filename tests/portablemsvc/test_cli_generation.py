import json

from test_catalog_fixtures import catalog
from typer.testing import CliRunner

from portablemsvc import cli


def test_full_search_defaults_to_stable_and_can_select_2022(monkeypatch):
    def load_catalog(*, vs_version, channel, **kwargs):
        assert channel == "release"
        return catalog(f"vs{vs_version}"), {}

    monkeypatch.setattr(cli, "get_vs_manifest", load_catalog)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["search", "--full", "--json"])
    assert result.exit_code == 0, result.output
    versions = json.loads(result.output)["msvc"]
    assert "14.51.36260" in versions
    assert "14.52.36725" in versions
    assert all("tools" not in v.lower() for v in versions)

    legacy = runner.invoke(cli.app, ["search", "--vs-version", "2022", "--full", "--json"])
    assert legacy.exit_code == 0, legacy.output
    assert json.loads(legacy.output)["msvc"] == ["14.44.17.14"]


def test_install_defaults_to_stable_and_respects_explicit_options(monkeypatch):
    requests = []
    monkeypatch.setattr(cli, "get_license_url", lambda **kw: "https://example.test/license")
    monkeypatch.setattr(cli, "install_msvc", lambda **kw: requests.append(kw))
    runner = CliRunner()
    assert runner.invoke(cli.app, ["install", "--accept-license"]).exit_code == 0
    assert requests[-1]["vs_version"] == 2026
    assert requests[-1]["channel"] == "release"
    assert requests[-1]["preview_tools"] is False
    result = runner.invoke(cli.app, ["install", "--accept-license", "--preview-tools"])
    assert result.exit_code == 0, result.output
    assert requests[-1]["vs_version"] == 2026
    assert requests[-1]["preview_tools"] is True

    legacy = runner.invoke(cli.app, ["install", "--accept-license", "--vs-version", "2022"])
    assert legacy.exit_code == 0, legacy.output
    assert requests[-1]["vs_version"] == 2022
    assert requests[-1]["preview_tools"] is False


def test_unsupported_vs_version_is_a_usage_error_not_a_traceback(monkeypatch):
    def network_must_not_start(**kwargs):
        raise AssertionError("catalog download started for an unsupported version")

    monkeypatch.setattr(cli, "get_vs_manifest", network_must_not_start)
    monkeypatch.setattr(cli, "get_license_url", network_must_not_start)
    runner = CliRunner()
    for command in (["search"], ["install", "--accept-license"]):
        result = runner.invoke(cli.app, [*command, "--vs-version", "2019"])
        assert result.exit_code == 2, result.output
        assert "2022 or 2026" in result.output
        assert "Traceback" not in result.output
