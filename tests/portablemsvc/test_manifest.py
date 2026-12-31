import pytest

from portablemsvc.manifest import _parse_channel_manifest, get_vs_manifest


@pytest.mark.parametrize(
    ("channel", "entry_id"),
    [
        ("release", "Microsoft.VisualStudio.Manifests.VisualStudio"),
        ("preview", "Microsoft.VisualStudio.Manifests.VisualStudioPreview"),
    ],
)
def test_channel_selects_its_catalog_entry(channel, entry_id):
    manifest = {
        "channelItems": [
            {
                "id": entry_id,
                "payloads": [{"url": "https://example.test/catalog", "sha256": "abc"}],
            },
            {"id": "unrelated", "payloads": [{"url": "wrong"}]},
        ]
    }
    assert _parse_channel_manifest(manifest, channel) == ("https://example.test/catalog", "abc")


def test_catalog_generations_have_separate_channel_caches(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from portablemsvc import manifest_signature
    from portablemsvc.manifest import _download_channel_manifest

    fetched = []

    def get(url, **kwargs):
        fetched.append(url)
        name = "vs2026-release" if "/stable/" in url else "vs2022-release"
        body = (
            Path(__file__).parents[1] / "fixtures" / "signatures" / (name + ".chman")
        ).read_bytes()
        return SimpleNamespace(content=body, raise_for_status=lambda: None)

    monkeypatch.setattr("portablemsvc.manifest.requests.get", get)
    monkeypatch.setattr(manifest_signature, "_windows_chain", lambda *args: [])
    modern, _, _ = _download_channel_manifest(cache_dir=tmp_path)
    legacy, _, _ = _download_channel_manifest(cache_dir=tmp_path, vs_version=2022)
    cached, _, _ = _download_channel_manifest(cache_dir=tmp_path)
    assert modern == cached
    assert legacy != modern
    assert fetched == ["https://aka.ms/vs/stable/channel", "https://aka.ms/vs/17/release/channel"]


def test_get_vs_manifest_basic(tmp_path):
    """Test that get_vs_manifest runs to completion with default arguments."""
    try:
        manifest, source_info = get_vs_manifest(cache_dir=tmp_path)
        assert manifest["info"]["productLine"] == "Dev18"
        assert manifest is not None
        assert isinstance(manifest, dict)
        assert source_info is not None
        assert isinstance(source_info, dict)
        assert "channel_manifest_url" in source_info
        assert "vs_manifest_url" in source_info
        assert "vs_manifest_downloaded_hash" in source_info
        assert "vs_manifest_declared_hash" in source_info

        content_cache = tmp_path / f"vs_manifest_{source_info['vs_manifest_downloaded_hash']}.json"
        assert content_cache.exists()
    except Exception as e:
        pytest.fail(f"get_vs_manifest raised an exception: {e}")


def test_get_vs_manifest_reuses_content_addressed_cache(tmp_path):
    manifest, source_info = get_vs_manifest(cache_dir=tmp_path)
    manifest_again, source_info_again = get_vs_manifest(cache_dir=tmp_path)

    assert manifest_again == manifest
    assert (
        source_info_again["vs_manifest_downloaded_hash"]
        == source_info["vs_manifest_downloaded_hash"]
    )
