import base64
import copy
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from asn1crypto import cms
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID

from portablemsvc import manifest_signature as verifier

FIXTURES = Path(__file__).parents[1] / "fixtures" / "signatures"


@pytest.fixture
def raw_channel():
    return (FIXTURES / "vs2022-release.chman").read_bytes()


@pytest.fixture
def chain_checks(monkeypatch):
    """Offline crypto tests retain real RSA/CMS verification, isolating OS trust."""
    calls = []

    def check(certificates, eku, when=None):
        calls.append((certificates, eku, when))
        return []

    monkeypatch.setattr(verifier, "_windows_chain", check)
    return calls


def replace_signature(raw, change):
    document, content = verifier._parse_envelope(raw)
    signature = copy.deepcopy(document["signature"])
    change(signature)
    return content + b'"signature":' + json.dumps(signature).encode() + b"}"


@pytest.mark.parametrize("name", ["vs2022-release", "vs2026-release", "vs2022-preview"])
def test_real_signatures_and_historical_validity(name, chain_checks):
    raw = (FIXTURES / (name + ".chman")).read_bytes()
    parsed = verifier.verify_manifest(raw)
    assert parsed == json.loads(raw)
    assert [call[1] for call in chain_checks] == ["1.3.6.1.5.5.7.3.8", "1.3.6.1.5.5.7.3.3"]
    timestamp = chain_checks[0][2]
    assert timestamp == chain_checks[1][2]
    certificate = x509.load_der_x509_certificate(chain_checks[1][0][0])
    assert certificate.not_valid_before_utc <= timestamp <= certificate.not_valid_after_utc
    if name == "vs2022-preview":
        assert timestamp.year == 2025
        assert certificate.not_valid_after_utc < datetime(2026, 10, 7, tzinfo=timezone.utc)


def test_fixture_provenance():
    for name, info in json.loads((FIXTURES / "provenance.json").read_text()).items():
        raw = (FIXTURES / name).read_bytes()
        assert len(raw) == info["size"]
        assert hashlib.sha256(raw).hexdigest() == info["sha256"]


@pytest.mark.parametrize("kind", ["content", "digest", "rsa", "key", "method", "canonicalization"])
def test_rejects_modified_signed_fields(raw_channel, chain_checks, kind):
    if kind == "content":
        altered = raw_channel.replace(b"17.14.41", b"17.14.42", 1)
    else:

        def change(sig):
            if kind == "digest":
                sig["signInfo"]["digestValue"] = base64.b64encode(b"\0" * 32).decode()
            elif kind == "rsa":
                value = bytearray(base64.b64decode(sig["signatureValue"]))
                value[0] ^= 1
                sig["signatureValue"] = base64.b64encode(value).decode()
            elif kind == "key":
                sig["keyInfo"]["keyValue"]["rsaKeyValue"]["exponent"] = "Aw=="
            elif kind == "method":
                sig["signInfo"]["signatureMethod"] = "sha1RSA"
            else:
                sig["signInfo"]["canonicalization"] = "unsupported"

        altered = replace_signature(raw_channel, change)
    assert altered != raw_channel
    with pytest.raises(verifier.ManifestVerificationError):
        verifier.verify_manifest(altered)
    assert not chain_checks


def test_recomputed_digest_cannot_authenticate_changed_content(raw_channel, chain_checks):
    altered = raw_channel.replace(b"17.14.41", b"17.14.42", 1)
    _, prefix = verifier._parse_envelope(altered)
    altered = replace_signature(
        altered,
        lambda sig: sig["signInfo"].update(
            digestValue=base64.b64encode(hashlib.sha256(prefix).digest()).decode()
        ),
    )
    with pytest.raises(verifier.ManifestVerificationError):
        verifier.verify_manifest(altered)
    assert not chain_checks


@pytest.mark.parametrize("kind", ["other-token", "cms-signature", "cms-padding", "certificate"])
def test_rejects_timestamp_substitution(raw_channel, chain_checks, kind):
    def change(sig):
        other = json.loads((FIXTURES / "vs2026-release.chman").read_bytes())["signature"]
        if kind == "other-token":
            sig["counterSign"] = other["counterSign"]
        elif kind == "certificate":
            sig["counterSign"]["x509Data"] = other["counterSign"]["x509Data"]
        elif kind == "cms-padding":
            sig["counterSign"]["counterSignature"] = base64.b64encode(
                base64.b64decode(sig["counterSign"]["counterSignature"]) + b"junk"
            ).decode()
        else:
            token = cms.ContentInfo.load(base64.b64decode(sig["counterSign"]["counterSignature"]))
            signer = token["content"]["signer_infos"][0]
            value = bytearray(signer["signature"].native)
            value[0] ^= 1
            signer["signature"] = bytes(value)
            sig["counterSign"]["counterSignature"] = base64.b64encode(token.dump()).decode()

    with pytest.raises(verifier.ManifestVerificationError):
        verifier.verify_manifest(replace_signature(raw_channel, change))
    assert not chain_checks


@pytest.mark.parametrize("tail", [b',"channelItems":[]', b',"extra":true'])
def test_unsigned_root_data_is_rejected(raw_channel, chain_checks, tail):
    end = raw_channel.rfind(b"}")
    with pytest.raises(verifier.ManifestVerificationError):
        verifier.verify_manifest(raw_channel[:end] + tail + raw_channel[end:])
    assert not chain_checks


def test_duplicate_nested_keys_are_rejected(raw_channel, chain_checks):
    altered = raw_channel.replace(
        b'"signatureMethod"', b'"digestMethod":"sha256","signatureMethod"', 1
    )
    with pytest.raises(verifier.ManifestVerificationError, match="duplicate JSON key"):
        verifier.verify_manifest(altered)
    assert not chain_checks


@pytest.mark.parametrize(
    "kind", ["bom", "trailing-whitespace", "signature-format", "unsigned-date"]
)
def test_representation_changes_preserve_authentication(raw_channel, chain_checks, kind):
    if kind == "bom":
        altered = b"\xef\xbb\xbf" + raw_channel
    elif kind == "trailing-whitespace":
        altered = raw_channel + b"\r\n\t "
    else:
        altered = replace_signature(
            raw_channel,
            lambda sig: (
                sig["counterSign"].update(timestamp="1900-01-01-01:01:01")
                if kind == "unsigned-date"
                else None
            ),
        )
    verifier.verify_manifest(altered)
    assert len(chain_checks) == 2
    # The unsigned JSON timestamp can never determine historical trust.
    assert chain_checks[0][2].year == 2026


def test_unavailable_revocation_does_not_silently_accept(raw_channel, monkeypatch):
    def unavailable(*args):
        raise verifier.ManifestVerificationError("revocation status unavailable")

    monkeypatch.setattr(verifier, "_windows_chain", unavailable)
    with pytest.raises(verifier.ManifestVerificationError, match="revocation status unavailable"):
        verifier.verify_manifest(raw_channel)


def test_windows_does_not_trust_a_certificate_claiming_microsoft():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    real = json.loads((FIXTURES / "vs2022-release.chman").read_bytes())["signature"]
    subject = x509.load_der_x509_certificate(
        base64.b64decode(real["keyInfo"]["x509Data"][0])
    ).subject
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), False)
        .sign(key, hashes.SHA256())
    )
    verifier._microsoft_subject(certificate, "Microsoft Corporation")
    with pytest.raises(
        verifier.ManifestVerificationError, match="Windows certificate trust errors"
    ):
        verifier._windows_chain(
            [certificate.public_bytes(serialization.Encoding.DER)], "1.3.6.1.5.5.7.3.3", now
        )


LEAF = {"subject": "CN=Microsoft Corporation,O=Microsoft Corporation", "sha256": "11" * 32}
INSPECTION_ROOT = {"subject": "CN=Contoso TLS Inspection Root", "sha256": "ab" * 32}


@pytest.mark.parametrize("root", sorted(verifier.MICROSOFT_ROOTS))
def test_chain_ending_at_a_pinned_microsoft_root_is_accepted(monkeypatch, root):
    chain = [LEAF, {"subject": verifier.MICROSOFT_ROOTS[root], "sha256": root}]
    monkeypatch.setattr(verifier, "_windows_trusted_chain", lambda *args: chain)
    assert verifier._windows_chain([b"leaf"], "1.3.6.1.5.5.7.3.3") == chain


@pytest.mark.parametrize(
    ("chain", "message"),
    [([LEAF, INSPECTION_ROOT], "not a pinned Microsoft root"), ([], "empty trusted chain")],
    ids=["inspection-root", "empty"],
)
def test_windows_trusted_chain_must_end_at_a_pinned_microsoft_root(monkeypatch, chain, message):
    monkeypatch.setattr(verifier, "_windows_trusted_chain", lambda *args: chain)
    with pytest.raises(verifier.ManifestVerificationError, match=message):
        verifier._windows_chain([b"leaf"], "1.3.6.1.5.5.7.3.3")


def test_manifest_trusted_only_through_a_local_root_is_rejected(raw_channel, monkeypatch):
    """Windows trusts a chain to a locally installed root; the verifier must not."""
    monkeypatch.setattr(
        verifier, "_windows_trusted_chain", lambda *args: [LEAF, INSPECTION_ROOT], raising=False
    )
    with pytest.raises(verifier.ManifestVerificationError, match="not a pinned Microsoft root"):
        verifier.verify_manifest(raw_channel)


@pytest.mark.network
@pytest.mark.parametrize("name", ["vs2022-release", "vs2026-release", "vs2022-preview"])
def test_real_manifests_chain_to_pinned_microsoft_roots(name):
    # Real Windows trust, including online revocation checks for both chains.
    raw = (FIXTURES / (name + ".chman")).read_bytes()
    assert verifier.verify_manifest(raw) == json.loads(raw)
