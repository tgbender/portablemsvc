import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from portablemsvc import manifest, manifest_signature

FIXTURES = Path(__file__).parents[1] / "fixtures" / "signatures"


@pytest.fixture
def signed_bytes(monkeypatch):
    # Real RSA/CMS fixtures; isolate OS trust/revocation from offline cache tests.
    monkeypatch.setattr(manifest_signature, "_windows_chain", lambda *args: [])
    return (FIXTURES / "vs2022-release.chman").read_bytes()


@pytest.fixture
def fixture_identity(monkeypatch):
    # Only substitute the identity check for the small signed channel fixture.
    # Downloads and cache reads still perform full envelope verification.
    monkeypatch.setattr(manifest._CatalogIdentity, "check", lambda self, data: None)
    return manifest._CatalogIdentity(2022, "VisualStudio", "17.14.37710.0")


@pytest.fixture(params=["channel", "catalog"])
def acquire(request, tmp_path, fixture_identity):
    if request.param == "channel":
        return lambda **kwargs: manifest._download_channel_manifest(
            cache_dir=tmp_path, vs_version=2022, **kwargs
        )
    return lambda **kwargs: manifest._download_vs_manifest(
        "https://example.test/catalog",
        identity=fixture_identity,
        expected_hash="f" * 64,
        cache_dir=tmp_path,
        **kwargs,
    )


def response(data):
    return SimpleNamespace(content=data, raise_for_status=lambda: None)


def offline(*args, **kwargs):
    raise requests.ConnectionError("offline test")


def metadata_path(tmp_path):
    return next(tmp_path.glob("*_meta.json"))


def body_path(tmp_path, metadata):
    if "content_cache" in metadata:
        return tmp_path / metadata["content_cache"]
    return tmp_path / "release_channel_manifest.json"


def test_download_preserves_raw_bytes_and_reauthenticates_cache(
    acquire, signed_bytes, tmp_path, monkeypatch
):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    first = acquire()
    metadata = json.loads(metadata_path(tmp_path).read_bytes())
    assert body_path(tmp_path, metadata).read_bytes() == signed_bytes
    assert first[2] == hashlib.sha256(signed_bytes).hexdigest()
    monkeypatch.setattr(manifest.requests, "get", offline)
    assert acquire() == first

    # A cached verification marker is insufficient: trust is checked again.
    def reject(*args):
        raise manifest_signature.ManifestVerificationError("trust changed")

    monkeypatch.setattr(manifest_signature, "_windows_chain", reject)
    with pytest.raises(OSError):
        acquire()


def test_expired_cache_fallback_requires_authentication(
    acquire, signed_bytes, tmp_path, monkeypatch
):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    first = acquire()
    path = metadata_path(tmp_path)
    metadata = json.loads(path.read_bytes())
    metadata["timestamp"] = 0
    path.write_text(json.dumps(metadata))
    monkeypatch.setattr(manifest.requests, "get", offline)
    assert acquire() == first
    with pytest.raises(OSError):
        acquire(cache=False)


def test_tampered_cache_is_rejected_even_with_recomputed_metadata_hash(
    acquire, signed_bytes, tmp_path, monkeypatch
):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    acquire()
    path = metadata_path(tmp_path)
    metadata = json.loads(path.read_bytes())
    changed = signed_bytes.replace(b"17.14.41", b"17.14.42", 1)
    assert changed != signed_bytes
    digest = hashlib.sha256(changed).hexdigest()
    target = body_path(tmp_path, metadata)
    if "content_cache" in metadata:
        target = tmp_path / f"vs_manifest_{digest}.json"
        metadata["content_cache"] = target.name
    target.write_bytes(changed)
    metadata["hash"] = digest
    path.write_text(json.dumps(metadata))
    monkeypatch.setattr(manifest.requests, "get", offline)
    with pytest.raises(OSError):
        acquire()
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    assert acquire()[2] == hashlib.sha256(signed_bytes).hexdigest()


def test_bad_network_signature_does_not_fall_back_to_valid_cache(
    acquire, signed_bytes, tmp_path, monkeypatch
):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    acquire()
    path = metadata_path(tmp_path)
    metadata = json.loads(path.read_bytes())
    metadata["timestamp"] = 0
    path.write_text(json.dumps(metadata))
    changed = signed_bytes.replace(b"17.14.41", b"17.14.42", 1)
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(changed))
    with pytest.raises(manifest_signature.ManifestVerificationError):
        acquire()


def test_unsigned_download_is_never_cached(acquire, signed_bytes, tmp_path, monkeypatch):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(b'{"packages":[]}'))
    with pytest.raises(manifest_signature.ManifestVerificationError):
        acquire()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("metadata", ["{bad", "[]", '{"timestamp":{}}', '{"hash":[]}'])
def test_bad_cache_metadata_refreshes(acquire, signed_bytes, tmp_path, monkeypatch, metadata):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    first = acquire()
    metadata_path(tmp_path).write_text(metadata)
    assert acquire() == first


def test_old_reserialized_channel_cache_refreshes(signed_bytes, tmp_path, monkeypatch):
    # This is the format written by earlier portablemsvc versions.
    (tmp_path / "release_channel_manifest.json").write_text(json.dumps(json.loads(signed_bytes)))
    (tmp_path / "release_channel_manifest_meta.json").write_text(
        json.dumps({"timestamp": 9999999999, "hash": hashlib.sha256(signed_bytes).hexdigest()})
    )
    fetched = []

    def fetch(*args, **kwargs):
        fetched.append(True)
        return response(signed_bytes)

    monkeypatch.setattr(manifest.requests, "get", fetch)
    manifest._download_channel_manifest(cache_dir=tmp_path, vs_version=2022)
    assert fetched == [True]
    assert (tmp_path / "release_channel_manifest.json").read_bytes() == signed_bytes


def test_authenticated_channel_must_match_requested_channel(signed_bytes, tmp_path, monkeypatch):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    with pytest.raises(manifest_signature.ManifestVerificationError, match="requested channel"):
        manifest._download_channel_manifest(channel="preview", cache_dir=tmp_path, vs_version=2022)
    assert not list(tmp_path.iterdir())


def test_raw_hash_disagreement_remains_visible_after_signature_verification(
    signed_bytes, tmp_path, monkeypatch, caplog, fixture_identity
):
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(signed_bytes))
    manifest._download_vs_manifest(
        "https://example.test/catalog",
        identity=fixture_identity,
        expected_hash="f" * 64,
        cache_dir=tmp_path,
    )
    assert "VS manifest hash mismatch" in caplog.text
    assert "Microsoft signature and timestamp verified" in caplog.text


@pytest.mark.parametrize("mismatch", ["buildVersion", "manifestName", "manifestType"])
def test_catalog_identity_must_match_signed_channel(tmp_path, monkeypatch, mismatch):
    channel = json.loads((FIXTURES / "vs2022-release.chman").read_bytes())
    catalog = json.loads((FIXTURES.parent / "vs2022.json").read_bytes())
    catalog["info"]["buildVersion"] = channel["info"]["buildVersion"]
    catalog["info"]["manifestName"] = "VisualStudio"
    catalog["info"]["manifestType"] = "installer"
    catalog["info"][mismatch] = "17.14.1.0" if mismatch == "buildVersion" else "wrong"
    monkeypatch.setattr(
        manifest, "_download_channel_manifest", lambda **kw: (channel, "url", "hash")
    )
    # Isolate identity policy from the envelope and trust tests above.
    monkeypatch.setattr(manifest, "verify_manifest", json.loads)
    bad = json.dumps(catalog).encode()
    catalog["info"].update(
        buildVersion=channel["info"]["buildVersion"],
        manifestName="VisualStudio",
        manifestType="installer",
    )
    good = json.dumps(catalog).encode()
    replies = iter([bad, good])
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(next(replies)))
    with pytest.raises(manifest_signature.ManifestVerificationError):
        manifest.get_vs_manifest(cache_dir=tmp_path, vs_version=2022)
    assert not list(tmp_path.iterdir())
    assert manifest.get_vs_manifest(cache_dir=tmp_path, vs_version=2022)[0] == catalog

    # A previous client may already have indexed the rejected build.
    meta = metadata_path(tmp_path)
    entry = json.loads(meta.read_bytes())
    entry["hash"] = hashlib.sha256(bad).hexdigest()
    (tmp_path / f"vs_manifest_{entry['hash']}.json").write_bytes(bad)
    meta.write_text(json.dumps(entry))
    replies = iter([good])
    assert manifest.get_vs_manifest(cache_dir=tmp_path, vs_version=2022)[0] == catalog


def test_matching_raw_hash_cannot_bypass_missing_signature(tmp_path, monkeypatch):
    unsigned = b'{"packages":[]}'
    monkeypatch.setattr(manifest.requests, "get", lambda *a, **kw: response(unsigned))
    with pytest.raises(manifest_signature.ManifestVerificationError):
        manifest._download_vs_manifest(
            "https://example.test/catalog",
            cache_dir=tmp_path,
            identity=manifest._CatalogIdentity(2022, "VisualStudio", "17.14.0.0"),
            expected_hash=hashlib.sha256(unsigned).hexdigest(),
        )
    assert not list(tmp_path.iterdir())
