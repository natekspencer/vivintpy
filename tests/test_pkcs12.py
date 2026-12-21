"""Test reading PKCS#12 bundles without parsing their certificates."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12

from tests.test_spacemonkey import _certificate
from vivintpy import _pkcs12, spacemonkey
from vivintpy._pkcs12 import load_pkcs12
from vivintpy.exceptions import SpaceMonkeyError

# A bundle shaped like Space Monkey's, made with OpenSSL from throwaway test keys:
# certificates encrypted with 40-bit RC2, the key with 3DES, a SHA-1 MAC and an
# empty password. Its root CA has serial number 0 and its client certificate a
# negative one, which cryptography's certificate parser is phasing out.
#
#   openssl req -x509 -newkey rsa:2048 -nodes -subj "/CN=test-root-ca" \
#       -set_serial 0 -addext basicConstraints=critical,CA:TRUE ...
#   (an intermediate "test-intermediate-ca" with serial 1, and a 1024-bit
#   client certificate "<hardware id>:0" with serial -0x2804b1...)
#   openssl pkcs12 -export -legacy -passout pass: -certpbe PBE-SHA1-RC2-40 \
#       -keypbe PBE-SHA1-3DES -macalg sha1 -iter 2048 ...
LEGACY_BUNDLE = Path(__file__).parent / "fixtures" / "spacemonkey_legacy.p12"
CLIENT_NAME = b"0123456789abcdef0123456789abcdef01234567:0"


@pytest.fixture(name="legacy")
def legacy_fixture() -> bytes:
    """Return the legacy bundle's bytes."""
    return LEGACY_BUNDLE.read_bytes()


@pytest.mark.filterwarnings("error")
def test_reads_legacy_bundle_without_parsing_certificates(legacy: bytes) -> None:
    """Test a bundle whose certificates cryptography would refuse is read."""
    bundle = load_pkcs12(legacy)

    assert isinstance(bundle.key, rsa.RSAPrivateKey)
    assert bundle.key.key_size == 1024
    assert bundle.certificate is not None
    assert CLIENT_NAME in bundle.certificate
    assert len(bundle.authorities) == 2
    assert any(b"test-root-ca" in cert for cert in bundle.authorities)
    assert all(CLIENT_NAME not in cert for cert in bundle.authorities)


@pytest.mark.filterwarnings("error")
def test_ssl_context_from_legacy_bundle(legacy: bytes) -> None:
    """Test the DVR's TLS context is built from a bundle like Space Monkey's."""
    context = spacemonkey._build_ssl_context(legacy)  # pylint: disable=protected-access

    assert {ca["serialNumber"] for ca in context.get_ca_certs()} == {"00", "01"}


def test_wrong_password_is_refused(legacy: bytes) -> None:
    """Test a bundle opened with the wrong password fails its MAC check."""
    with pytest.raises(ValueError, match="MAC doesn't match"):
        load_pkcs12(legacy, "wrong")


def test_corrupt_bundle_is_refused(legacy: bytes) -> None:
    """Test a changed byte in the content fails the MAC check."""
    corrupt = bytearray(legacy)
    corrupt[200] ^= 0xFF
    with pytest.raises(ValueError):
        load_pkcs12(bytes(corrupt))


@pytest.mark.parametrize("size", [0, 1, 10, 100])
def test_truncated_bundle_is_refused(legacy: bytes, size: int) -> None:
    """Test a cut-off bundle raises ValueError rather than another error."""
    with pytest.raises(ValueError):
        load_pkcs12(legacy[:size])


def test_ssl_context_reports_unreadable_legacy_bundle(legacy: bytes) -> None:
    """Test the DVR reports a bundle it can't read as a DVR error."""
    with pytest.raises(SpaceMonkeyError, match="could not be read"):
        spacemonkey._build_ssl_context(legacy[:-1])  # pylint: disable=protected-access


@pytest.mark.parametrize(
    "algorithm",
    [
        pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC,
        pkcs12.PBES.PBESv2SHA256AndAES256CBC,
    ],
)
def test_reads_encrypted_bundles_from_cryptography(algorithm: pkcs12.PBES) -> None:
    """Test bundles cryptography writes, old and new encryption, are read.

    cryptography won't write an empty password; the legacy bundle has one.
    """
    password = "secret"
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root = _certificate("root", "root", root_key, root_key, ca=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    leaf = _certificate("leaf", "root", key, root_key, ca=False)
    encryption = (
        serialization.PrivateFormat.PKCS12.encryption_builder()
        .kdf_rounds(1000)
        .key_cert_algorithm(algorithm)
        .hmac_hash(hashes.SHA256())
        .build(password.encode())
    )
    data = pkcs12.serialize_key_and_certificates(
        b"client", key, leaf, [root], encryption
    )

    bundle = load_pkcs12(data, password)

    assert bundle.certificate == leaf.public_bytes(serialization.Encoding.DER)
    assert bundle.authorities == [root.public_bytes(serialization.Encoding.DER)]
    assert isinstance(bundle.key, rsa.RSAPrivateKey)
    assert bundle.key.private_numbers() == key.private_numbers()


def _der(tag: int, *parts: bytes) -> bytes:
    """Encode a DER element from its parts."""
    return _pkcs12._encode(tag, b"".join(parts))  # pylint: disable=protected-access


def _oid(dotted: str) -> bytes:
    """Encode an OBJECT IDENTIFIER."""
    arcs = [int(arc) for arc in dotted.split(".")]
    body = bytearray([40 * arcs[0] + arcs[1]])
    for arc in arcs[2:]:
        chunk = [arc & 0x7F]
        while arc := arc >> 7:
            chunk.insert(0, 0x80 | arc & 0x7F)
        body += bytes(chunk)
    return _der(0x06, bytes(body))


def _bag(bag_type: str, value: bytes, key_id: bytes | None) -> bytes:
    """Encode a SafeBag, with a localKeyId attribute if given."""
    attributes = b""
    if key_id is not None:
        attributes = _der(
            0x31,
            _der(0x30, _oid("1.2.840.113549.1.9.21"), _der(0x31, _der(0x04, key_id))),
        )
    return _der(0x30, _oid(bag_type), _der(0xA0, value), attributes)


def _cert_bag(der: bytes, key_id: bytes | None) -> bytes:
    """Encode a certificate bag."""
    cert_bag = _der(0x30, _oid("1.2.840.113549.1.9.22.1"), _der(0xA0, _der(0x04, der)))
    return _bag("1.2.840.113549.1.12.10.1.3", cert_bag, key_id)


def test_leaf_is_found_by_its_local_key_id() -> None:
    """Test the certificate that matches the key is the leaf, wherever it is."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    leaf = _certificate("leaf", "root", key, key, ca=False)
    root = _certificate("root", "root", key, key, ca=True)
    leaf_der = leaf.public_bytes(serialization.Encoding.DER)
    root_der = root.public_bytes(serialization.Encoding.DER)
    key_der = key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    safe_contents = _der(
        0x30,
        _cert_bag(root_der, None),
        _cert_bag(leaf_der, b"id"),
        _bag("1.2.840.113549.1.12.10.1.1", key_der, b"id"),  # an unencrypted key
    )
    data_info = _der(
        0x30, _oid("1.2.840.113549.1.7.1"), _der(0xA0, _der(0x04, safe_contents))
    )
    authenticated_safe = _der(0x30, data_info)
    # no MAC
    pfx = _der(
        0x30,
        _der(0x02, b"\x03"),
        _der(
            0x30,
            _oid("1.2.840.113549.1.7.1"),
            _der(0xA0, _der(0x04, authenticated_safe)),
        ),
    )

    bundle = load_pkcs12(pfx)

    assert bundle.certificate == leaf_der
    assert bundle.authorities == [root_der]
    assert isinstance(bundle.key, rsa.RSAPrivateKey)
    assert bundle.key.private_numbers() == key.private_numbers()


def test_empty_mac_is_reported_as_unreadable() -> None:
    """Test a bundle with elements missing is a DVR error, not an IndexError."""
    data = _oid("1.2.840.113549.1.7.1")
    content = _der(0x30, data, _der(0xA0, _der(0x04, _der(0x30))))
    pfx = _der(0x30, _der(0x02, b"\x03"), content, _der(0x30))

    with pytest.raises(ValueError, match="Malformed"):
        load_pkcs12(pfx)
    with pytest.raises(SpaceMonkeyError, match="could not be read"):
        spacemonkey._build_ssl_context(pfx)  # pylint: disable=protected-access


def test_deeply_nested_bundle_is_reported_as_unreadable() -> None:
    """Test nesting past Python's recursion limit is a DVR error."""
    nested = _der(0x04)
    for _ in range(sys.getrecursionlimit() + 100):
        nested = _der(0x24, nested)
    content = _der(0x30, _oid("1.2.840.113549.1.7.1"), _der(0xA0, nested))
    pfx = _der(0x30, _der(0x02, b"\x03"), content)

    with pytest.raises(SpaceMonkeyError, match="could not be read"):
        spacemonkey._build_ssl_context(pfx)  # pylint: disable=protected-access


# RFC 2268, section 5: (key, effective key bits, plaintext, ciphertext)
RC2_VECTORS = [
    ("0000000000000000", 63, "0000000000000000", "ebb773f993278eff"),
    ("ffffffffffffffff", 64, "ffffffffffffffff", "278b27e42e2f0d49"),
    ("3000000000000000", 64, "1000000000000001", "30649edf9be7d2c2"),
    ("88", 64, "0000000000000000", "61a8a244adacccf0"),
    ("88bca90e90875a", 64, "0000000000000000", "6ccf4308974c267f"),
    ("88bca90e90875a7f0f79c384627bafb2", 64, "0000000000000000", "1a807d272bbe5db1"),
    ("88bca90e90875a7f0f79c384627bafb2", 128, "0000000000000000", "2269552ab0f85ca6"),
]


@pytest.mark.parametrize(("key", "bits", "plain", "cipher"), RC2_VECTORS)
def test_rc2_decrypts_rfc_2268_vectors(
    key: str, bits: int, plain: str, cipher: str
) -> None:
    """Test RC2 against the RFC's test vectors."""
    subkeys = _pkcs12._rc2_key_schedule(bytes.fromhex(key), bits)  # pylint: disable=protected-access
    block = _pkcs12._rc2_decrypt_block(subkeys, bytes.fromhex(cipher))  # pylint: disable=protected-access
    assert block.hex() == plain
