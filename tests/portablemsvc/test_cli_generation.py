import json

from test_catalog_fixtures import catalog
from typer.testing import CliRunner

from portablemsvc import cli


def test_full_search_uses_real_modern_versions(monkeypatch):
    monkeypatch.setattr(cli, "get_vs_manifest", lambda **kw: (catalog("vs2026"), {}))
    result = CliRunner().invoke(cli.app, ["search", "--vs-version", "2026", "--full", "--json"])
    assert result.exit_code == 0, result.output
    versions = json.loads(result.output)["msvc"]
    assert "14.51.36260" in versions
    assert "14.52.36725" in versions
    assert all("tools" not in v.lower() for v in versions)


def test_cli_keeps_legacy_defaults_and_requires_opt_in(monkeypatch):
    requests = []
    monkeypatch.setattr(cli, "get_license_url", lambda **kw: "https://example.test/license")
    monkeypatch.setattr(cli, "install_msvc", lambda **kw: requests.append(kw))
    runner = CliRunner()
    assert runner.invoke(cli.app, ["install", "--accept-license"]).exit_code == 0
    assert requests[-1]["vs_version"] == 2022
    assert requests[-1]["preview_tools"] is False
    result = runner.invoke(
        cli.app, ["install", "--accept-license", "--vs-version", "2026", "--preview-tools"]
    )
    assert result.exit_code == 0, result.output
    assert requests[-1]["vs_version"] == 2026
    assert requests[-1]["preview_tools"] is True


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
