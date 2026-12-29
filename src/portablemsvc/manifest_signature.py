"""Microsoft sha256RSA_cng manifests with RFC 3161 timestamps.

The signature covers the original UTF-8 prefix through the comma before the
signature property. RSA authenticates Microsoft's tab/CRLF rendering of the
signature metadata. Keep this independent from package resolution.
"""

import base64
import ctypes as C
import hashlib
import hmac
import json
import sys
from ctypes import wintypes as W
from datetime import datetime, timezone
from typing import Any, NoReturn

from asn1crypto import cms, tsp  # noqa: F401 -- registers TSTInfo content type
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# Crypt32 constants from the Windows SDK's wincrypt.h.
CERT_STORE_PROV_MEMORY = 2
CERT_STORE_CREATE_NEW_FLAG = 0x2000
CERT_STORE_ADD_ALWAYS = 4
X509_ASN_ENCODING = 1
USAGE_MATCH_TYPE_AND = 0
CERT_CHAIN_REVOCATION_ACCUMULATIVE_TIMEOUT = 0x08000000
CERT_CHAIN_REVOCATION_CHECK_CHAIN_EXCLUDE_ROOT = 0x40000000
CERT_CHAIN_POLICY_BASE = 1

# SHA-256 fingerprints of the roots that anchor Visual Studio manifests: code
# signing chains to Root Certificate Authority 2011, timestamps to 2010. Windows
# trusts other roots too, including locally added inspection CAs, so require these.
MICROSOFT_ROOTS = {
    "df545bf919a2439c36983b54cdfc903dfa4f37d3996d8d84b4c31eec6f3c163e": (
        "Microsoft Root Certificate Authority 2010"
    ),
    "847df6a78497943f27fc72eb93f9a637320a02b561d0a91b09e87a7807ed7c61": (
        "Microsoft Root Certificate Authority 2011"
    ),
}


class ManifestVerificationError(ValueError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ManifestVerificationError(message)


def _decode64(value: str) -> bytes:
    _require(isinstance(value, str), "base64 value must be a string")
    try:
        return base64.b64decode(value, validate=True)
    except ValueError as error:
        raise ManifestVerificationError("invalid base64") from error


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _require(key not in result, f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> NoReturn:
    raise ManifestVerificationError(f"invalid JSON constant: {value}")


def _parse_envelope(data: bytes) -> tuple[dict[str, Any], bytes]:
    """Parse root properties while retaining the signed prefix's exact bytes."""
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    text = data[len(bom) :].decode("utf-8", errors="strict")
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_reject_constant)

    def whitespace(index: int) -> int:
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        return index

    pos = whitespace(0)
    _require(text[pos : pos + 1] == "{", "catalog root must be an object")
    pos += 1
    document: dict[str, Any] = {}
    preceding_comma = None
    signed_content = None
    while True:
        pos = whitespace(pos)
        key_start = pos
        key, pos = decoder.raw_decode(text, pos)
        _require(isinstance(key, str), "root key must be a string")
        key_end = pos
        _require(key not in document, f"duplicate root key: {key}")
        pos = whitespace(pos)
        _require(text[pos : pos + 1] == ":", "expected root colon")
        value, pos = decoder.raw_decode(text, whitespace(pos + 1))
        document[key] = value
        pos = whitespace(pos)
        if key == "signature":
            if preceding_comma is None:
                raise ManifestVerificationError("missing signed content")
            _require(text[key_start:key_end] == '"signature"', "escaped signature key")
            _require(text.find('"signature"') == key_start, "ambiguous signature marker")
            _require(text[pos : pos + 1] == "}", "signature must be the final root property")
            signed_content = bom + text[: preceding_comma + 1].encode("utf-8")
        if text[pos : pos + 1] == "}":
            _require(whitespace(pos + 1) == len(text), "trailing JSON content")
            break
        _require(text[pos : pos + 1] == ",", "expected root comma")
        preceding_comma = pos
        pos += 1
    if signed_content is None:
        raise ManifestVerificationError("missing signature")
    return document, signed_content


def _signed_metadata(signature: dict[str, Any]) -> bytes:
    """Match the fixed tab/CRLF serialization, NOT json.dumps(signature)."""
    info = signature["signInfo"]
    key_info = signature["keyInfo"]
    rsa_info = key_info["keyValue"]["rsaKeyValue"]

    def element(key: str, value: str, last: bool = False) -> str:
        _require(isinstance(value, str), f"{key} must be a string")
        _require(not any(ch in value for ch in '\r\n"\\'), f"unsafe signed string: {key}")
        return '\t"' + key + '" : "' + value + '"' + ("" if last else ",") + "\r\n"

    def nested(key: str, values: list[str], last: bool = False) -> list[str]:
        return [
            '\t"' + key + '" : {\r\n',
            *("\t\t" + v for v in values),
            "\t}" + ("" if last else ",") + "\r\n",
        ]

    sign_info = "".join(
        element(key, info[key], key == "canonicalization")
        for key in ("signatureMethod", "digestMethod", "digestValue", "canonicalization")
    )
    rsa_values = [
        element("modulus", rsa_info["modulus"]),
        element("exponent", rsa_info["exponent"], True),
    ]
    key_values = nested("rsaKeyValue", rsa_values, True)
    certs = key_info["x509Data"]
    _require(isinstance(certs, list) and 0 < len(certs) <= 16, "invalid certificate list")
    cert_text = '\t"x509Data" : [\r\n'
    for index, value in enumerate(certs):
        _decode64(value)
        cert_text += '\t\t"' + value + '"' + ("," if index + 1 < len(certs) else "") + "\r\n"
    cert_text += "\t]\r\n"
    return (sign_info + "".join(nested("keyValue", key_values)) + cert_text).encode("utf-8")


# Only the leading fields used from returned Windows structures are declared.
class TrustStatus(C.Structure):
    _fields_ = [("error", W.DWORD), ("info", W.DWORD)]


class CertContext(C.Structure):
    _fields_ = [
        ("encoding", W.DWORD),
        ("data", C.POINTER(C.c_ubyte)),
        ("size", W.DWORD),
        ("info", C.c_void_p),
        ("store", C.c_void_p),
    ]


class ChainElement(C.Structure):
    _fields_ = [("size", W.DWORD), ("cert", C.POINTER(CertContext))]


class SimpleChain(C.Structure):
    _fields_ = [
        ("size", W.DWORD),
        ("trust", TrustStatus),
        ("count", W.DWORD),
        ("elements", C.POINTER(C.POINTER(ChainElement))),
    ]


class ChainContext(C.Structure):
    _fields_ = [
        ("size", W.DWORD),
        ("trust", TrustStatus),
        ("count", W.DWORD),
        ("chains", C.POINTER(C.POINTER(SimpleChain))),
    ]


class EnhancedUsage(C.Structure):
    _fields_ = [("count", W.DWORD), ("oids", C.POINTER(C.c_char_p))]


class UsageMatch(C.Structure):
    _fields_ = [("type", W.DWORD), ("usage", EnhancedUsage)]


class ChainParameters(C.Structure):
    _fields_ = [
        ("size", W.DWORD),
        ("usage", UsageMatch),
        ("issuance", UsageMatch),
        ("url_timeout", W.DWORD),
        ("freshness_check", W.BOOL),
        ("freshness_time", W.DWORD),
        ("resync", C.c_void_p),
        ("strong_sign", C.c_void_p),
        ("strong_flags", W.DWORD),
    ]


class PolicyParameters(C.Structure):
    _fields_ = [("size", W.DWORD), ("flags", W.DWORD), ("extra", C.c_void_p)]


class PolicyStatus(C.Structure):
    _fields_ = [
        ("size", W.DWORD),
        ("error", W.DWORD),
        ("chain", W.LONG),
        ("element", W.LONG),
        ("extra", C.c_void_p),
    ]


def _require_microsoft_root(chain: list[dict[str, str]]) -> None:
    _require(bool(chain), "empty trusted chain")
    root = chain[-1]
    _require(
        root["sha256"] in MICROSOFT_ROOTS,
        f"certificate chain ends at {root['subject']}, not a pinned Microsoft root",
    )


def _windows_chain(
    certificates: list[bytes], eku: str, when: datetime | None = None
) -> list[dict[str, str]]:
    """Windows trust and revocation checks, then require a pinned Microsoft root."""
    chain = _windows_trusted_chain(certificates, eku, when)
    _require_microsoft_root(chain)
    return chain


def _windows_trusted_chain(
    certificates: list[bytes], eku: str, when: datetime | None = None
) -> list[dict[str, str]]:
    """Windows user trust engine, online revocation excluding root, no ignores."""
    _require(sys.platform == "win32", "Windows trust verification is required")
    dll = C.WinDLL("crypt32", use_last_error=True)
    ctx_ptr = C.POINTER(CertContext)
    chain_ptr = C.POINTER(ChainContext)
    functions = {
        "CertOpenStore": (C.c_void_p, [C.c_void_p, W.DWORD, C.c_void_p, W.DWORD, C.c_void_p]),
        "CertCloseStore": (W.BOOL, [C.c_void_p, W.DWORD]),
        "CertAddEncodedCertificateToStore": (
            W.BOOL,
            [C.c_void_p, W.DWORD, C.c_void_p, W.DWORD, W.DWORD, C.POINTER(ctx_ptr)],
        ),
        "CertFreeCertificateContext": (W.BOOL, [ctx_ptr]),
        "CertGetCertificateChain": (
            W.BOOL,
            [
                C.c_void_p,
                ctx_ptr,
                C.c_void_p,
                C.c_void_p,
                C.POINTER(ChainParameters),
                W.DWORD,
                C.c_void_p,
                C.POINTER(chain_ptr),
            ],
        ),
        "CertFreeCertificateChain": (None, [chain_ptr]),
        "CertVerifyCertificateChainPolicy": (
            W.BOOL,
            [C.c_void_p, chain_ptr, C.POINTER(PolicyParameters), C.POINTER(PolicyStatus)],
        ),
    }
    for name, (restype, argtypes) in functions.items():
        getattr(dll, name).restype = restype
        getattr(dll, name).argtypes = argtypes
    store = dll.CertOpenStore(
        C.c_void_p(CERT_STORE_PROV_MEMORY), 0, None, CERT_STORE_CREATE_NEW_FLAG, None
    )
    _require(bool(store), f"cannot open memory certificate store: {C.get_last_error()}")
    leaf = ctx_ptr()
    chain = chain_ptr()
    try:
        for index, der in enumerate(certificates):
            _require(
                bool(
                    dll.CertAddEncodedCertificateToStore(
                        store,
                        X509_ASN_ENCODING,
                        der,
                        len(der),
                        CERT_STORE_ADD_ALWAYS,
                        C.byref(leaf) if index == 0 else None,
                    )
                ),
                f"cannot decode certificate: {C.get_last_error()}",
            )
        oids = (C.c_char_p * 1)(eku.encode("ascii"))
        params = ChainParameters()
        params.size = C.sizeof(params)
        params.usage = UsageMatch(USAGE_MATCH_TYPE_AND, EnhancedUsage(1, oids))
        params.url_timeout = 15000
        validation_time = None
        if when is not None:
            elapsed = when - datetime(1601, 1, 1, tzinfo=timezone.utc)
            ticks = (
                elapsed.days * 864000000000 + elapsed.seconds * 10000000 + elapsed.microseconds * 10
            )
            validation_time = W.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        _require(
            bool(
                dll.CertGetCertificateChain(
                    None,
                    leaf,
                    C.byref(validation_time) if validation_time else None,
                    store,
                    C.byref(params),
                    CERT_CHAIN_REVOCATION_CHECK_CHAIN_EXCLUDE_ROOT
                    | CERT_CHAIN_REVOCATION_ACCUMULATIVE_TIMEOUT,
                    None,
                    C.byref(chain),
                )
            ),
            f"cannot build certificate chain: {C.get_last_error()}",
        )
        _require(
            chain.contents.trust.error == 0,
            f"Windows certificate trust errors: 0x{chain.contents.trust.error:08x}",
        )
        policy = PolicyParameters(C.sizeof(PolicyParameters), 0, None)
        status = PolicyStatus()
        status.size = C.sizeof(status)
        _require(
            bool(
                dll.CertVerifyCertificateChainPolicy(
                    C.c_void_p(CERT_CHAIN_POLICY_BASE), chain, C.byref(policy), C.byref(status)
                )
            ),
            f"cannot evaluate certificate policy: {C.get_last_error()}",
        )
        _require(status.error == 0, f"Windows certificate policy error: 0x{status.error:08x}")
        _require(chain.contents.count == 1, "unsupported multi-chain trust result")
        simple = chain.contents.chains[0].contents
        trusted = []
        for index in range(simple.count):
            certificate = simple.elements[index].contents.cert.contents
            der = C.string_at(certificate.data, certificate.size)
            trusted.append(x509.load_der_x509_certificate(der))
        _require(bool(trusted), "empty trusted chain")
        return [
            {
                "subject": cert.subject.rfc4514_string(),
                "sha256": cert.fingerprint(hashes.SHA256()).hex(),
            }
            for cert in trusted
        ]
    finally:
        if chain:
            dll.CertFreeCertificateChain(chain)
        if leaf:
            dll.CertFreeCertificateContext(leaf)
        dll.CertCloseStore(store, 0)


def _microsoft_subject(certificate: x509.Certificate, common_name: str) -> None:
    _require(
        certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        == [x509.NameAttribute(NameOID.COMMON_NAME, common_name)],
        "unexpected signer CN",
    )
    _require(
        certificate.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
        == [x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Microsoft Corporation")],
        "unexpected signer organization",
    )


def _verify_timestamp(signature: dict[str, Any], leaf: x509.Certificate) -> datetime:
    # Bind the RFC 3161 token to this manifest's RSA signature.
    counter = signature["counterSign"]
    _require(counter["counterSignatureMethod"] == "timeStamp", "unsupported timestamp format")
    der = _decode64(counter["counterSignature"])
    content_info = cms.ContentInfo.load(der)
    consumed = len(content_info.dump())
    _require(der[consumed:] in (b"", b"\0"), "unexpected trailing timestamp data")
    content_info = cms.ContentInfo.load(der[:consumed], strict=True)
    _require(
        content_info["content_type"].native == "signed_data", "timestamp is not CMS SignedData"
    )
    signed_data = content_info["content"]
    _require(len(signed_data["signer_infos"]) == 1, "unsupported CMS signer count")
    encap = signed_data["encap_content_info"]
    _require(encap["content_type"].native == "tst_info", "timestamp content is not TSTInfo")
    content = encap["content"].contents
    info = encap["content"].parsed
    imprint = info["message_imprint"]
    _require(
        imprint["hash_algorithm"]["algorithm"].native == "sha256", "unsupported timestamp hash"
    )
    _require(
        hmac.compare_digest(
            imprint["hashed_message"].native,
            hashlib.sha256(signature["signatureValue"].encode("ascii")).digest(),
        ),
        "timestamp is not bound to this signature",
    )
    # Authenticate the CMS signer, its certificate binding and signed attributes.
    certificates = [_decode64(value) for value in counter["x509Data"]]
    _require(bool(certificates), "missing timestamp certificate")
    signer_der = certificates[0]
    signer_cert = x509.load_der_x509_certificate(signer_der)
    _microsoft_subject(signer_cert, "Microsoft Time-Stamp Service")
    signer = signed_data["signer_infos"][0]
    _require(signer["sid"].name == "issuer_and_serial_number", "unsupported timestamp signer ID")
    sid = signer["sid"].chosen
    _require(
        sid["serial_number"].native == signer_cert.serial_number
        and sid["issuer"].dump() == signer_cert.issuer.public_bytes(),
        "timestamp signer certificate mismatch",
    )
    _require(
        any(
            choice.name == "certificate" and choice.chosen.dump() == signer_der
            for choice in signed_data["certificates"]
        ),
        "timestamp signer absent from CMS",
    )
    _require(signer["digest_algorithm"]["algorithm"].native == "sha256", "unsupported CMS digest")
    _require(
        signer["signature_algorithm"]["algorithm"].native in {"sha256_rsa", "rsassa_pkcs1v15"},
        "unsupported CMS signature algorithm",
    )
    attrs = {}
    for attribute in signer["signed_attrs"]:
        name = attribute["type"].native
        _require(name not in attrs, "duplicate signed CMS attribute")
        attrs[name] = attribute["values"]
    _require(
        len(attrs.get("message_digest", [])) == 1
        and hmac.compare_digest(
            attrs["message_digest"][0].native, hashlib.sha256(content).digest()
        ),
        "CMS content digest mismatch",
    )
    _require(
        len(attrs.get("content_type", [])) == 1 and attrs["content_type"][0].native == "tst_info",
        "CMS content type mismatch",
    )
    ess = attrs.get("signing_certificate_v2")
    if ess is None or len(ess) != 1:
        raise ManifestVerificationError("missing timestamp certificate binding")
    ess_cert = ess[0]["certs"][0]
    _require(
        ess_cert["hash_algorithm"]["algorithm"].native == "sha256"
        and hmac.compare_digest(ess_cert["cert_hash"].native, hashlib.sha256(signer_der).digest()),
        "timestamp ESS certificate binding mismatch",
    )
    public_key = signer_cert.public_key()
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise ManifestVerificationError("timestamp key is not RSA")
    public_key.verify(
        signer["signature"].native,
        signer["signed_attrs"].untag().dump(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    # Evaluate historical validity only after authenticating the timestamp.
    generation_time = info["gen_time"].native
    _require(
        leaf.not_valid_before_utc <= generation_time <= leaf.not_valid_after_utc,
        "timestamp outside catalog certificate validity",
    )
    _require(generation_time <= datetime.now(timezone.utc), "timestamp is in the future")
    # The separate JSON timestamp is unsigned and timezone-less; use signed genTime.
    _windows_chain(certificates, ExtendedKeyUsageOID.TIME_STAMPING.dotted_string, generation_time)
    return generation_time


def _verify_manifest(data: bytes) -> dict[str, Any]:
    document, signed_content = _parse_envelope(data)
    signature = document["signature"]
    info = signature["signInfo"]
    _require(
        info["signatureMethod"] == "sha256RSA_cng"
        and info["digestMethod"] == "sha256"
        and info["canonicalization"] == "",
        "unsupported manifest signature format",
    )
    expected = _decode64(info["digestValue"])
    content_digest = hashlib.sha256(signed_content).digest()
    if not hmac.compare_digest(content_digest, expected) and signed_content.startswith(
        b"\xef\xbb\xbf"
    ):
        content_digest = hashlib.sha256(signed_content[3:]).digest()
    _require(hmac.compare_digest(content_digest, expected), "signed content digest mismatch")
    certificates = [_decode64(value) for value in signature["keyInfo"]["x509Data"]]
    _require(bool(certificates), "missing signing certificate")
    leaf = x509.load_der_x509_certificate(certificates[0])
    _microsoft_subject(leaf, "Microsoft Corporation")
    public_key = leaf.public_key()
    if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 2048:
        raise ManifestVerificationError("invalid signing key")
    key_info = signature["keyInfo"]["keyValue"]["rsaKeyValue"]
    _require(
        public_key.public_numbers()
        == rsa.RSAPublicNumbers(
            int.from_bytes(_decode64(key_info["exponent"]), "big"),
            int.from_bytes(_decode64(key_info["modulus"]), "big"),
        ),
        "keyInfo does not match certificate",
    )
    metadata = _signed_metadata(signature)
    public_key.verify(
        _decode64(signature["signatureValue"]), metadata, padding.PKCS1v15(), hashes.SHA256()
    )
    timestamp = _verify_timestamp(signature, leaf)
    _windows_chain(certificates, ExtendedKeyUsageOID.CODE_SIGNING.dotted_string, timestamp)
    return document


def verify_manifest(data: bytes) -> dict[str, Any]:
    """Authenticate original manifest bytes and return that same parsed document.

    Historical validity comes from the authenticated RFC 3161 timestamp; root
    trust and revocation data are evaluated by Windows' current trust engine,
    and each chain must end at a pinned Microsoft root (MICROSOFT_ROOTS).
    Unsupported formats and unavailable/invalid trust checks fail closed.
    """
    try:
        return _verify_manifest(data)
    except ManifestVerificationError:
        raise
    except (ValueError, KeyError, TypeError, IndexError, InvalidSignature) as error:
        raise ManifestVerificationError(
            f"Invalid Visual Studio manifest signature: {str(error) or type(error).__name__}"
        ) from error
