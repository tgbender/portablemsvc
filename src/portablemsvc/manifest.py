# manifest.py setup
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, NamedTuple

import requests

from .config import (
    CACHE_DIR,
    DEFAULT_VS_VERSION,
    MANIFEST_CACHE_TTL,
    MANIFEST_PREVIEW_URL,
    MANIFEST_REQUEST_TIMEOUT,
    MANIFEST_URL,
    PREVIEW_CHANNEL_MANIFEST_NAME,
    RELEASE_CHANNEL_MANIFEST_NAME,
)
from .manifest_2026 import detect_vs_generation
from .manifest_signature import ManifestVerificationError, verify_manifest

logger = logging.getLogger(__name__)

# Make the public interface exportable
__all__ = ["get_vs_manifest"]


def _cache_metadata(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes())
        if not isinstance(value, dict) or not isinstance(value.get("timestamp", 0), (int, float)):
            raise ValueError("Invalid cache metadata")
        for key in ("hash", "channel_sha256", "url"):
            if key in value and not isinstance(value[key], str):
                raise ValueError(f"Invalid cache metadata {key}")
        return value
    except (OSError, ValueError):
        return {}


def _verify_channel(data: bytes, channel: str, vs_version: int) -> dict[str, Any]:
    manifest = verify_manifest(data)
    major = {2022: 17, 2026: 18}[vs_version]
    name = "Preview" if channel == "preview" else "Release"
    info = manifest.get("info", {})
    if (
        detect_vs_generation(manifest) != vs_version
        or info.get("manifestType") != "channel"
        or str(info.get("id", "")).split("/", 1)[0] != f"VisualStudio.{major}.{name}"
    ):
        raise ManifestVerificationError("Signed channel does not match the requested channel")
    return manifest


def _download_channel_manifest(
    *,
    channel: str = "release",
    cache: bool = True,
    cache_dir: Path = CACHE_DIR,
    cache_ttl: int = MANIFEST_CACHE_TTL,
    vs_version: int = DEFAULT_VS_VERSION,
) -> tuple[dict[str, Any], str, str]:
    # Pick the right channel
    if channel == "preview":
        manifest_fetch_url = MANIFEST_PREVIEW_URL
        cache_path = Path(cache_dir) / "preview_channel_manifest.json"
        cache_meta_path = Path(cache_dir) / "preview_channel_manifest_meta.json"
    elif channel == "release":
        manifest_fetch_url = MANIFEST_URL
        cache_path = Path(cache_dir) / "release_channel_manifest.json"
        cache_meta_path = Path(cache_dir) / "release_channel_manifest_meta.json"
    else:
        raise ValueError(f"Unknown channel: {channel}")

    if vs_version == 2026:
        name = "stable" if channel == "release" else "insiders"
        manifest_fetch_url = f"https://aka.ms/vs/{name}/channel"
        cache_path = Path(cache_dir) / f"vs2026_{channel}_channel_manifest.json"
        cache_meta_path = Path(cache_dir) / f"vs2026_{channel}_channel_manifest_meta.json"
    elif vs_version != 2022:
        raise ValueError(f"Unsupported Visual Studio version: {vs_version}")

    # Authenticate cached bytes as well; older reserialized caches refresh once.
    cached = None
    if cache and cache_path.exists():
        try:
            cache_meta = _cache_metadata(cache_meta_path)
            data = cache_path.read_bytes()
            actual_hash = hashlib.sha256(data).hexdigest()
            if cache_meta.get("hash") and cache_meta["hash"] != actual_hash:
                raise ManifestVerificationError("Cached channel bytes do not match their hash")
            manifest = _verify_channel(data, channel, vs_version)
            cached = (manifest, manifest_fetch_url, actual_hash)
            if time.time() - cache_meta.get("timestamp", 0) < cache_ttl:
                return cached
        except (OSError, ValueError, TypeError, KeyError) as e:
            logger.warning(f"Cached channel could not be authenticated; refreshing: {e}")

    # Grabs the manifest data
    try:
        logger.debug(f"Fetching manifest from {manifest_fetch_url}")
        manifest_response = requests.get(manifest_fetch_url, timeout=MANIFEST_REQUEST_TIMEOUT)
        manifest_response.raise_for_status()  # raise an error if the request didn't succeed

        manifest_bytes = manifest_response.content
        manifest_json = _verify_channel(manifest_bytes, channel, vs_version)
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()

        # Write the manifest to cache with metadata
        if cache:
            try:
                cache_path.write_bytes(manifest_bytes)

                with open(cache_meta_path, "w") as f:
                    json.dump(
                        {
                            "timestamp": time.time(),
                            "hash": manifest_hash,
                            "url": manifest_fetch_url,
                        },
                        f,
                    )
                logger.debug("Manifest cached successfully")
            except Exception as e:
                logger.warning(f"Failed to cache manifest: {e}")

        return manifest_json, manifest_fetch_url, manifest_hash

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch manifest from {manifest_fetch_url}: {e}")

        # If we have a cache (even if expired), use it as fallback
        if cached is not None:
            logger.warning("Using authenticated expired channel cache as fallback")
            return cached

        # If all else fails, raise a standard exception
        raise OSError(f"Failed to download manifest: {e}") from e


def _catalog_id(channel: str) -> str:
    if channel == "preview":
        return PREVIEW_CHANNEL_MANIFEST_NAME
    if channel == "release":
        return RELEASE_CHANNEL_MANIFEST_NAME
    raise ValueError(f"Unknown channel: {channel}")


def _parse_channel_manifest(channel_manifest: dict, channel: str = "release") -> tuple[str, str]:
    item_name = _catalog_id(channel)
    try:
        # Find the item with the matching id
        vs = None
        for item in channel_manifest["channelItems"]:
            if item["id"] == item_name:
                vs = item
                break

        if vs is None:
            raise ValueError(f"Could not find item with id '{item_name}' in channel manifest")

        if vs.get("version") != channel_manifest.get("info", {}).get("buildVersion"):
            raise ManifestVerificationError("Channel and catalog item disagree on the build")
        vs_manifest_url = vs["payloads"][0]["url"]
        vs_manifest_hash = vs["payloads"][0].get("sha256", "")
        return vs_manifest_url, vs_manifest_hash

    except (KeyError, IndexError) as e:
        logger.error(f"Failed to parse channel manifest: {e}")
        raise ValueError(f"Invalid channel manifest structure: {e}") from e


class _CatalogIdentity(NamedTuple):
    generation: int
    name: str
    build: str

    def check(self, catalog: dict[str, Any]) -> None:
        info = catalog.get("info", {})
        if info.get("manifestType") != "installer":
            raise ManifestVerificationError("Signed catalog is not an installer manifest")
        if info.get("buildVersion") != self.build:
            raise ManifestVerificationError(
                "Signed catalog build does not match the signed channel"
            )
        if info.get("manifestName") != self.name:
            raise ManifestVerificationError("Signed catalog name does not match the signed channel")
        if detect_vs_generation(catalog) != self.generation:
            raise ManifestVerificationError("Signed catalog generation does not match the channel")


def _download_vs_manifest(
    vs_manifest_url: str,
    *,
    identity: _CatalogIdentity,
    expected_hash: str = "",
    cache: bool = True,
    cache_dir: Path = CACHE_DIR,
    cache_ttl: int = MANIFEST_CACHE_TTL,
) -> tuple[dict[str, Any], str, str]:
    """
    Download the Visual Studio manifest from the provided URL.

    Args:
        vs_manifest_url: URL to download the VS manifest from
        identity: required identity from the authenticated channel
        cache: Whether to use/update the cache
        cache_dir: Directory to store cached manifests
        cache_ttl: Time-to-live for cached manifests in seconds

    Returns:
        The VS manifest as a dictionary
    """
    # Generate cache metadata paths based on URL, and store manifest bodies by
    # content hash so older versions can coexist for audit/debug purposes.
    url_hash = hashlib.sha256(vs_manifest_url.encode()).hexdigest()[:16]
    cache_meta_path = Path(cache_dir) / f"vs_manifest_{url_hash}_meta.json"
    legacy_cache_path = Path(cache_dir) / f"vs_manifest_{url_hash}.json"

    def verified_catalog(data: bytes) -> dict[str, Any]:
        catalog = verify_manifest(data)
        identity.check(catalog)
        return catalog

    def content_cache_path(manifest_hash: str) -> Path:
        if not isinstance(manifest_hash, str) or not re.fullmatch(
            r"[a-fA-F0-9]{64}", manifest_hash
        ):
            raise ValueError("Invalid cached manifest SHA-256")
        return Path(cache_dir) / f"vs_manifest_{manifest_hash}.json"

    def read_cached_manifest(cache_meta: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
        manifest_hash = cache_meta.get("hash", "")
        candidates = []
        if manifest_hash:
            candidates.append(content_cache_path(manifest_hash))
        candidates.append(legacy_cache_path)

        for candidate in candidates:
            if not candidate.exists():
                continue
            data = candidate.read_bytes()
            actual_hash = hashlib.sha256(data).hexdigest()
            if manifest_hash and actual_hash != manifest_hash:
                logger.warning(f"Cached VS manifest hash mismatch: {candidate}")
                continue
            try:
                return verified_catalog(data), actual_hash
            except ValueError as e:
                logger.warning(f"Cached VS manifest could not be authenticated: {e}")
        return None

    if expected_hash and not re.fullmatch(r"[a-fA-F0-9]{64}", expected_hash):
        raise ValueError("Invalid channel-declared manifest SHA-256")

    # Check if the cached manifest file exists and isn't older than the TTL
    if cache and cache_meta_path.exists():
        cache_meta = _cache_metadata(cache_meta_path)

        cached_channel_hash = cache_meta.get("channel_sha256", "").lower()
        expected = expected_hash.lower()
        if expected and cached_channel_hash and cached_channel_hash != expected:
            logger.warning("Cached VS manifest belongs to a different channel hash")
        elif time.time() - cache_meta.get("timestamp", 0) < cache_ttl:
            try:
                manifest = read_cached_manifest(cache_meta)
            except (OSError, ValueError, TypeError):
                manifest = None
            if manifest is not None:
                logger.debug(f"Using cached VS manifest for {vs_manifest_url}")
                return manifest[0], vs_manifest_url, manifest[1]

    # Download the VS manifest
    try:
        logger.debug(f"Fetching VS manifest from {vs_manifest_url}")
        manifest_response = requests.get(vs_manifest_url, timeout=MANIFEST_REQUEST_TIMEOUT)
        manifest_response.raise_for_status()  # raise an error if the request didn't succeed

        manifest_bytes = manifest_response.content
        vs_manifest_json = verified_catalog(manifest_bytes)
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        if expected_hash and manifest_hash.lower() != expected_hash.lower():
            logger.warning(
                "VS manifest hash mismatch. "
                f"Expected {expected_hash.lower()}, got {manifest_hash.lower()}. "
                "Microsoft signature and timestamp verified."
            )

        # Write the manifest to cache with metadata
        if cache:
            try:
                body_cache_path = content_cache_path(manifest_hash)
                if (
                    not body_cache_path.exists()
                    or hashlib.sha256(body_cache_path.read_bytes()).hexdigest() != manifest_hash
                ):
                    body_cache_path.write_bytes(manifest_bytes)

                with open(cache_meta_path, "w") as f:
                    json.dump(
                        {
                            "timestamp": time.time(),
                            "hash": manifest_hash,
                            "channel_sha256": expected_hash,
                            "content_cache": body_cache_path.name,
                            "url": vs_manifest_url,
                        },
                        f,
                    )
                logger.debug("VS manifest cached successfully")
            except Exception as e:
                logger.warning(f"Failed to cache VS manifest: {e}")

        return vs_manifest_json, vs_manifest_url, manifest_hash

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch VS manifest from {vs_manifest_url}: {e}")

        # If we have a cache (even if expired), use it as fallback
        if cache:
            # Try to get cached metadata
            cache_meta = _cache_metadata(cache_meta_path)
            cached_channel_hash = cache_meta.get("channel_sha256", "").lower()
            if (
                expected_hash
                and cached_channel_hash
                and cached_channel_hash != expected_hash.lower()
            ):
                raise OSError("Cached VS manifest belongs to a different channel hash") from e
            try:
                manifest = read_cached_manifest(cache_meta)
            except (OSError, ValueError, TypeError):
                manifest = None
            if manifest is not None:
                logger.warning("Using authenticated expired VS manifest cache as fallback")
                return manifest[0], vs_manifest_url, manifest[1]

        # If all else fails, raise a standard exception
        raise OSError(f"Failed to download VS manifest: {e}") from e


def get_vs_manifest(
    *,
    channel: str = "release",
    cache: bool = True,
    cache_dir: Path = CACHE_DIR,
    cache_ttl: int = MANIFEST_CACHE_TTL,
    vs_version: int = DEFAULT_VS_VERSION,
) -> tuple[dict[str, Any], dict[str, str]]:
    """
    Get the Visual Studio manifest for the specified channel.

    This is the main public interface for accessing Visual Studio manifests.

    Args:
        channel (str): The channel to get the manifest for. Either 'release' or 'preview'.
        cache (bool): Whether to use and update the local cache.
        cache_dir (str): Directory to store cached manifests.
        cache_ttl (int): Time-to-live for cached manifests in seconds.

    Returns:
        dict: The Visual Studio manifest as a dictionary.

    Raises:
        ValueError: If the channel is unknown or the manifest structure is invalid.
        IOError: If there's a network error and no valid cache exists.
    """
    # Step 0: Validate inputs
    if channel not in ["release", "preview"]:
        raise ValueError(f"Unknown channel: {channel}")
    if not isinstance(cache, bool):
        raise TypeError("cache parameter must be a boolean")
    if cache_ttl <= 0:
        raise ValueError("cache_ttl must be a positive integer")
    if cache:
        if not cache_dir:
            raise ValueError("cache_dir must be specified if cache is enabled")
        try:
            Path(cache_dir).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            raise ValueError(f"Failed to create cache directory: {e}") from e

    # Step 1: Download the channel manifest
    channel_manifest, channel_url, channel_hash = _download_channel_manifest(
        channel=channel,
        cache=cache,
        cache_dir=cache_dir,
        cache_ttl=cache_ttl,
        vs_version=vs_version,
    )

    # Step 2: Parse the channel manifest to get the VS manifest URL
    vs_manifest_url, vs_manifest_hash = _parse_channel_manifest(channel_manifest, channel=channel)

    identity = _CatalogIdentity(
        vs_version,
        _catalog_id(channel).rsplit(".", 1)[-1],
        channel_manifest["info"]["buildVersion"],
    )
    vs_manifest, final_url, final_hash = _download_vs_manifest(
        vs_manifest_url,
        identity=identity,
        expected_hash=vs_manifest_hash,
        cache=cache,
        cache_dir=cache_dir,
        cache_ttl=cache_ttl,
    )

    return vs_manifest, {
        "channel_manifest_url": channel_url,
        "channel_manifest_hash": channel_hash,
        "vs_manifest_url": vs_manifest_url,
        "vs_manifest_hash": final_hash,
        "vs_manifest_downloaded_hash": final_hash,
        "vs_manifest_declared_hash": vs_manifest_hash,
        "channel_payload_url": final_url,
    }


def get_license_url(
    *,
    channel: str = "release",
    cache: bool = True,
    cache_dir: Path = CACHE_DIR,
    cache_ttl: int = MANIFEST_CACHE_TTL,
    vs_version: int = DEFAULT_VS_VERSION,
) -> str:
    """
    Return the URL of the BuildTools license for the given channel.
    """
    chan, _, _ = _download_channel_manifest(
        channel=channel,
        cache=cache,
        cache_dir=cache_dir,
        cache_ttl=cache_ttl,
        vs_version=vs_version,
    )
    for item in chan.get("channelItems", []):
        if item.get("id") == "Microsoft.VisualStudio.Product.BuildTools":
            for res in item.get("localizedResources", []):
                if res.get("language", "").lower() == "en-us":
                    return res["license"]
    raise ValueError("Could not find BuildTools license in channel manifest")
