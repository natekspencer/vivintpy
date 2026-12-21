"""Read the PKCS#12 bundles that Space Monkey issues, without parsing certificates.

cryptography's PKCS#12 loader parses every certificate in a bundle, and its parser
is phasing out serial numbers that aren't positive: they already raise a
deprecation warning, and a future release will refuse them. Space Monkey's root CA
has serial number 0, and about half of its client certificates have a negative
one. TLS doesn't need the certificates parsed, only their bytes, so this reads the
bundle's structure itself and hands each certificate on as DER. Only the private
key is loaded with cryptography, which doesn't involve a certificate.

It reads what Space Monkey sends (certificates encrypted with 40-bit RC2, the key
with 3DES, a SHA-1 MAC) and the modern PBES2 form (PBKDF2 with AES), as written by
OpenSSL 3 and cryptography. Unencrypted bundles are read too.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# DER tags
_INTEGER = 0x02
_OCTET_STRING = 0x04
_OCTET_STRING_CONSTRUCTED = 0x24
_OID = 0x06
_SEQUENCE = 0x30
_SET = 0x31
_CONTEXT_0 = 0xA0
_CONTEXT_0_PRIMITIVE = 0x80

# Content types
_DATA = "1.2.840.113549.1.7.1"
_ENCRYPTED_DATA = "1.2.840.113549.1.7.6"

# Bag types
_KEY_BAG = "1.2.840.113549.1.12.10.1.1"
_SHROUDED_KEY_BAG = "1.2.840.113549.1.12.10.1.2"
_CERT_BAG = "1.2.840.113549.1.12.10.1.3"
_X509_CERTIFICATE = "1.2.840.113549.1.9.22.1"
_LOCAL_KEY_ID = "1.2.840.113549.1.9.21"

# PKCS#12 password-based encryption: (key size, RC2 effective bits or 0 for 3DES)
_PKCS12_PBE = {
    "1.2.840.113549.1.12.1.3": (24, 0),  # pbeWithSHAAnd3-KeyTripleDES-CBC
    "1.2.840.113549.1.12.1.4": (16, 0),  # pbeWithSHAAnd2-KeyTripleDES-CBC
    "1.2.840.113549.1.12.1.5": (16, 128),  # pbeWithSHAAnd128BitRC2-CBC
    "1.2.840.113549.1.12.1.6": (5, 40),  # pbeWithSHAAnd40BitRC2-CBC
}
_PBES2 = "1.2.840.113549.1.5.13"
_PBKDF2 = "1.2.840.113549.1.5.12"
_PBKDF2_PRFS = {
    "1.2.840.113549.2.7": "sha1",
    "1.2.840.113549.2.8": "sha224",
    "1.2.840.113549.2.9": "sha256",
    "1.2.840.113549.2.10": "sha384",
    "1.2.840.113549.2.11": "sha512",
}
# PBES2 ciphers: (key size, cipher)
_PBES2_CIPHERS: dict[str, tuple[int, type[algorithms.AES | TripleDES]]] = {
    "2.16.840.1.101.3.4.1.2": (16, algorithms.AES),
    "2.16.840.1.101.3.4.1.22": (24, algorithms.AES),
    "2.16.840.1.101.3.4.1.42": (32, algorithms.AES),
    "1.2.840.113549.3.7": (24, TripleDES),
}
# MAC digests
_DIGESTS = {
    "1.3.14.3.2.26": "sha1",
    "2.16.840.1.101.3.4.2.4": "sha224",
    "2.16.840.1.101.3.4.2.1": "sha256",
    "2.16.840.1.101.3.4.2.2": "sha384",
    "2.16.840.1.101.3.4.2.3": "sha512",
}

# Purposes of the PKCS#12 key derivation
_KDF_KEY = 1
_KDF_IV = 2
_KDF_MAC = 3


@dataclass
class Pkcs12Bundle:
    """What a PKCS#12 bundle holds; the certificates are DER."""

    key: PrivateKeyTypes | None = None
    certificate: bytes | None = None
    authorities: list[bytes] = field(default_factory=list)


def load_pkcs12(data: bytes, password: str = "") -> Pkcs12Bundle:
    """Read a PKCS#12 bundle's key and certificates, without parsing certificates.

    The certificate is the one whose local key id matches the key's, or else the
    first one; the others are returned as authorities. Raise ValueError if the
    bundle can't be read, its MAC doesn't match, or it uses an unknown algorithm.
    """
    try:
        return _load(data, password)
    except (
        IndexError,
        OverflowError,
        RecursionError,
        TypeError,
        UnsupportedAlgorithm,
    ) as err:
        # a missing element, an absurd size or depth, or a key cryptography can't load
        raise ValueError("Malformed or unsupported PKCS#12 bundle") from err


def _load(data: bytes, password: str) -> Pkcs12Bundle:
    """Read a bundle; malformed ones may raise more than ValueError."""
    pfx = _children(_expect(data, _SEQUENCE))
    if len(pfx) < 2 or pfx[0] != (_INTEGER, b"\x03"):
        raise ValueError("Not a version 3 PKCS#12 bundle")
    content_type, content = _content_info(pfx[1][1])
    if content_type != _DATA:
        raise ValueError(f"Unsupported PKCS#12 content type {content_type}")
    authenticated_safe = _octets(*_single(content))

    passwords = _passwords(password)
    if len(pfx) > 2:
        passwords = [_check_mac(pfx[2][1], authenticated_safe, passwords)]

    keys: list[tuple[PrivateKeyTypes, bytes | None]] = []
    certificates: list[tuple[bytes, bytes | None]] = []
    for tag, info in _children(_expect(authenticated_safe, _SEQUENCE)):
        if tag != _SEQUENCE:
            raise ValueError("Malformed PKCS#12 content")
        content_type, content = _content_info(info)
        if content_type == _DATA:
            safe_contents = _octets(*_single(content))
        elif content_type == _ENCRYPTED_DATA:
            safe_contents = _decrypt_data(content, passwords[0], password)
        else:
            raise ValueError(f"Unsupported PKCS#12 content type {content_type}")
        _read_bags(safe_contents, passwords[0], password, keys, certificates)

    bundle = Pkcs12Bundle()
    key_id: bytes | None = None
    if keys:
        bundle.key, key_id = keys[0]
    leaf = next(
        (
            i
            for i, (_, cert_id) in enumerate(certificates)
            if key_id and cert_id == key_id
        ),
        0 if certificates else None,
    )
    if leaf is not None:
        bundle.certificate = certificates[leaf][0]
        bundle.authorities = [
            cert for i, (cert, _) in enumerate(certificates) if i != leaf
        ]
    return bundle


def _read_bags(
    safe_contents: bytes,
    pkcs12_password: bytes,
    password: str,
    keys: list[tuple[PrivateKeyTypes, bytes | None]],
    certificates: list[tuple[bytes, bytes | None]],
) -> None:
    """Add the keys and certificates in a SafeContents to the lists."""
    for tag, bag in _children(_expect(safe_contents, _SEQUENCE)):
        if tag != _SEQUENCE:
            raise ValueError("Malformed PKCS#12 bag")
        parts = _children(bag)
        if len(parts) < 2 or parts[0][0] != _OID or parts[1][0] != _CONTEXT_0:
            raise ValueError("Malformed PKCS#12 bag")
        bag_type = _oid(parts[0][1])
        value = _single(parts[1][1])
        local_key_id = _local_key_id(parts[2][1]) if len(parts) > 2 else None

        if bag_type == _CERT_BAG:
            cert_bag = _children(value[1])
            if _oid(cert_bag[0][1]) != _X509_CERTIFICATE:
                continue  # an SDSI certificate, which TLS can't use
            certificates.append((_octets(*_single(cert_bag[1][1])), local_key_id))
        elif bag_type in (_KEY_BAG, _SHROUDED_KEY_BAG):
            der = _encode(*value)
            if bag_type == _SHROUDED_KEY_BAG:
                algorithm, encrypted = _pair(value[1])
                der = _decrypt(algorithm[1], encrypted[1], pkcs12_password, password)
            keys.append((serialization.load_der_private_key(der, None), local_key_id))


def _local_key_id(attributes: bytes) -> bytes | None:
    """Return the localKeyId from a bag's attributes, if it has one."""
    for _, attribute in _children(attributes):
        attribute_type, values = _pair(attribute)
        if _oid(attribute_type[1]) == _LOCAL_KEY_ID:
            return _octets(*_single(values[1]))
    return None


def _decrypt_data(content: bytes, pkcs12_password: bytes, password: str) -> bytes:
    """Decrypt an EncryptedData's content into its SafeContents."""
    encrypted_data = _children(_expect(content, _SEQUENCE))
    content_info = _children(encrypted_data[1][1])
    if len(content_info) < 3:
        raise ValueError("The PKCS#12 encrypted data is empty")
    tag, encrypted = content_info[2]
    if tag == _CONTEXT_0:  # constructed: the ciphertext comes in pieces
        encrypted = b"".join(_octets(*piece) for piece in _children(encrypted))
    elif tag != _CONTEXT_0_PRIMITIVE:
        raise ValueError("Malformed PKCS#12 encrypted data")
    return _decrypt(content_info[1][1], encrypted, pkcs12_password, password)


def _decrypt(
    algorithm: bytes, data: bytes, pkcs12_password: bytes, password: str
) -> bytes:
    """Decrypt data with a password-based encryption algorithm identifier."""
    parts = _children(algorithm)
    if len(parts) < 2:
        raise ValueError("Malformed PKCS#12 encryption algorithm")
    oid, params = _oid(parts[0][1]), parts[1][1]
    if oid in _PKCS12_PBE:
        return _decrypt_pkcs12_pbe(oid, params, data, pkcs12_password)
    if oid == _PBES2:
        return _decrypt_pbes2(params, data, password)
    raise ValueError(f"Unsupported PKCS#12 encryption {oid}")


def _decrypt_pkcs12_pbe(
    oid: str, params: bytes, data: bytes, pkcs12_password: bytes
) -> bytes:
    """Decrypt data with one of PKCS#12's own password-based schemes."""
    key_size, rc2_bits = _PKCS12_PBE[oid]
    salt, iterations = _pair(params)
    salt_bytes, rounds = _octets(*salt), _int(iterations[1])
    key = _pkcs12_kdf(
        "sha1", pkcs12_password, salt_bytes, rounds, purpose=_KDF_KEY, size=key_size
    )
    iv = _pkcs12_kdf(
        "sha1", pkcs12_password, salt_bytes, rounds, purpose=_KDF_IV, size=8
    )
    if rc2_bits:
        return _unpad(_rc2_cbc_decrypt(key, iv, data, rc2_bits), 8)
    return _unpad(_cbc_decrypt(TripleDES(key), iv, data), 8)


def _decrypt_pbes2(params: bytes, data: bytes, password: str) -> bytes:
    """Decrypt data with PBES2 (PBKDF2 and AES or 3DES), as newer writers do."""
    kdf, scheme = _pair(params)
    salt, rounds, prf = _pbkdf2_params(kdf[1])
    cipher_id, iv = _pair(scheme[1])
    cipher_oid = _oid(cipher_id[1])
    if cipher_oid not in _PBES2_CIPHERS:
        raise ValueError(f"Unsupported PBES2 cipher {cipher_oid}")
    key_size, cipher = _PBES2_CIPHERS[cipher_oid]
    key = hashlib.pbkdf2_hmac(prf, password.encode(), salt, rounds, key_size)
    block = 16 if cipher is algorithms.AES else 8
    return _unpad(_cbc_decrypt(cipher(key), _octets(*iv), data), block)


def _pbkdf2_params(kdf: bytes) -> tuple[bytes, int, str]:
    """Return the salt, iteration count and hash of a PBKDF2 identifier."""
    kdf_id, kdf_params = _pair(kdf)
    if _oid(kdf_id[1]) != _PBKDF2:
        raise ValueError(f"Unsupported key derivation {_oid(kdf_id[1])}")
    params = _children(kdf_params[1])
    if len(params) < 2:
        raise ValueError("Malformed PBKDF2 parameters")
    prf = "sha1"
    for tag, value in params[2:]:
        if tag == _SEQUENCE:
            prf_oid = _oid(_children(value)[0][1])
            if prf_oid not in _PBKDF2_PRFS:
                raise ValueError(f"Unsupported PBKDF2 hash {prf_oid}")
            prf = _PBKDF2_PRFS[prf_oid]
    return _octets(*params[0]), _int(params[1][1]), prf


def _cbc_decrypt(cipher: algorithms.AES | TripleDES, iv: bytes, data: bytes) -> bytes:
    """Decrypt CBC data with one of cryptography's ciphers."""
    decryptor = Cipher(cipher, modes.CBC(iv)).decryptor()
    plain: bytes = decryptor.update(data) + decryptor.finalize()
    return plain


def _unpad(data: bytes, block: int) -> bytes:
    """Remove PKCS#7 padding, which a wrong password usually leaves invalid."""
    if not data or len(data) % block or not 0 < data[-1] <= block:
        raise ValueError("Wrong password or corrupt PKCS#12 data")
    if data[-data[-1] :] != bytes([data[-1]]) * data[-1]:
        raise ValueError("Wrong password or corrupt PKCS#12 data")
    return data[: -data[-1]]


def _passwords(password: str) -> list[bytes]:
    """Return the PKCS#12 encodings of a password to try, most likely first.

    PKCS#12 encodes a password as null-terminated UTF-16BE, but some writers
    treat an empty password as no password at all, as OpenSSL does when reading.
    """
    encoded = (password + "\0").encode("utf-16-be")
    return [encoded, b""] if not password else [encoded]


def _check_mac(mac_data: bytes, content: bytes, passwords: list[bytes]) -> bytes:
    """Return the password encoding whose MAC matches the content's."""
    parts = _children(mac_data)
    digest_info = _children(parts[0][1])
    algorithm = _oid(_children(digest_info[0][1])[0][1])
    if algorithm not in _DIGESTS:
        raise ValueError(f"Unsupported PKCS#12 MAC {algorithm}")
    digest = _DIGESTS[algorithm]
    expected = _octets(*digest_info[1])
    salt = _octets(*parts[1])
    rounds = _int(parts[2][1]) if len(parts) > 2 else 1
    size = hashlib.new(digest).digest_size
    for candidate in passwords:
        key = _pkcs12_kdf(digest, candidate, salt, rounds, purpose=_KDF_MAC, size=size)
        if hmac.compare_digest(hmac.new(key, content, digest).digest(), expected):
            return candidate
    raise ValueError("The PKCS#12 MAC doesn't match: wrong password or corrupt data")


def _pkcs12_kdf(
    digest: str, password: bytes, salt: bytes, rounds: int, *, purpose: int, size: int
) -> bytes:
    """Derive key material as PKCS#12 does (RFC 7292, appendix B.2)."""
    v = hashlib.new(digest).block_size

    def fill(value: bytes) -> bytes:
        """Repeat a value to the next multiple of v bytes, or none if empty."""
        length = v * -(-len(value) // v)
        return (value * (length // len(value) + 1))[:length] if value else b""

    diversifier = bytes([purpose]) * v
    i = bytearray(fill(salt) + fill(password))
    out = b""
    while len(out) < size:
        a = hashlib.new(digest, diversifier + i).digest()
        for _ in range(rounds - 1):
            a = hashlib.new(digest, a).digest()
        out += a
        b = int.from_bytes(fill(a), "big")
        for start in range(0, len(i), v):
            block = int.from_bytes(i[start : start + v], "big") + b + 1
            i[start : start + v] = (block % (1 << (8 * v))).to_bytes(v, "big")
    return out[:size]


# RC2 (RFC 2268): only decryption is needed. cryptography's RC2 only takes 128-bit
# keys, and Space Monkey encrypts its certificates with 40-bit RC2.
_PITABLE = bytes.fromhex(
    "d978f9c419ddb5ed28e9fd794aa0d89dc67e37832b76538e624c6488448bfba2"
    "179a59f587b34f1361456d8d09817d32bd8f40eb86b77b0bf09521225c6b4e82"
    "54d66593ce60b21c7356c014a78cf1dc1275ca1f3bbee4d1423dd430a33cb626"
    "6fbf0eda4669075727f21d9bbc944303f811c7f690ef3ee706c3d52fc8661ed7"
    "08e8eade8052eef784aa72ac354d6a2a961ad2715a1549744b9fd05e0418a4ec"
    "c2e0416e0f51cbcc2491af50a1f47039997c3a8523b8b47afc02365b25559731"
    "2d5dfa98e38a92ae05df2910676cbac9d300e6cfe19ea82c6316013f58e289a9"
    "0d38341bab33ffb0bb480c5fb9b1cd2ec5f3db47e5a59c770aa62068fe7fc1ad"
)


def _rc2_key_schedule(key: bytes, effective_bits: int) -> list[int]:
    """Expand an RC2 key into its 64 16-bit subkeys."""
    t8 = (effective_bits + 7) // 8
    tm = 0xFF >> (8 * t8 - effective_bits)
    expanded = bytearray(128)
    expanded[: len(key)] = key
    for i in range(len(key), 128):
        expanded[i] = _PITABLE[(expanded[i - 1] + expanded[i - len(key)]) & 0xFF]
    expanded[128 - t8] = _PITABLE[expanded[128 - t8] & tm]
    for i in range(127 - t8, -1, -1):
        expanded[i] = _PITABLE[expanded[i + 1] ^ expanded[i + t8]]
    return [expanded[2 * i] | expanded[2 * i + 1] << 8 for i in range(64)]


def _rc2_decrypt_block(subkeys: list[int], block: bytes) -> bytes:
    """Decrypt one 8-byte RC2 block."""
    r = [int.from_bytes(block[i : i + 2], "little") for i in range(0, 8, 2)]
    j = 63
    shifts = (1, 2, 3, 5)

    def unmix() -> None:
        nonlocal j
        for i in range(3, -1, -1):
            r[i] = ((r[i] >> shifts[i]) | (r[i] << (16 - shifts[i]))) & 0xFFFF
            r[i] = (
                r[i]
                - subkeys[j]
                - (r[i - 1] & r[i - 2])
                - (~r[i - 1] & 0xFFFF & r[i - 3])
            ) & 0xFFFF
            j -= 1

    def unmash() -> None:
        for i in range(3, -1, -1):
            r[i] = (r[i] - subkeys[r[i - 1] & 63]) & 0xFFFF

    # encryption is 5 mixes, a mash, 6 mixes, a mash and 5 mixes; undo it in reverse
    for _ in range(5):
        unmix()
    unmash()
    for _ in range(6):
        unmix()
    unmash()
    for _ in range(5):
        unmix()
    return b"".join(word.to_bytes(2, "little") for word in r)


def _rc2_cbc_decrypt(key: bytes, iv: bytes, data: bytes, effective_bits: int) -> bytes:
    """Decrypt RC2-CBC data."""
    if len(data) % 8:
        raise ValueError("RC2 data isn't a whole number of blocks")
    subkeys = _rc2_key_schedule(key, effective_bits)
    out = bytearray()
    previous = iv
    for start in range(0, len(data), 8):
        block = data[start : start + 8]
        plain = _rc2_decrypt_block(subkeys, block)
        out += bytes(a ^ b for a, b in zip(plain, previous, strict=True))
        previous = block
    return bytes(out)


# A minimal DER reader: enough for PKCS#12's structure


def _read(data: bytes, pos: int) -> tuple[int, bytes, int]:
    """Read the element at `pos`; return its tag, value and the next position."""
    if pos + 2 > len(data):
        raise ValueError("Truncated DER data")
    tag = data[pos]
    if tag & 0x1F == 0x1F:
        raise ValueError("Unsupported DER tag")
    length = data[pos + 1]
    pos += 2
    if length == 0x80:
        raise ValueError("Indefinite DER lengths aren't supported")
    if length & 0x80:
        count = length & 0x7F
        if pos + count > len(data):
            raise ValueError("Truncated DER length")
        length = int.from_bytes(data[pos : pos + count], "big")
        pos += count
    if pos + length > len(data):
        raise ValueError("Truncated DER value")
    return tag, data[pos : pos + length], pos + length


def _children(data: bytes) -> list[tuple[int, bytes]]:
    """Return the elements in a constructed value."""
    children = []
    pos = 0
    while pos < len(data):
        tag, value, pos = _read(data, pos)
        children.append((tag, value))
    return children


def _single(data: bytes) -> tuple[int, bytes]:
    """Return the one element in a value, such as an explicitly tagged one."""
    children = _children(data)
    if len(children) != 1:
        raise ValueError("Expected exactly one DER element")
    return children[0]


def _pair(data: bytes) -> tuple[tuple[int, bytes], tuple[int, bytes]]:
    """Return the first two elements of a constructed value."""
    children = _children(data)
    if len(children) < 2:
        raise ValueError("Malformed PKCS#12 structure")
    return children[0], children[1]


def _expect(data: bytes, tag: int) -> bytes:
    """Return the value of the single element in `data`, checking its tag."""
    found, value, end = _read(data, 0)
    if found != tag or end != len(data):
        raise ValueError(f"Expected DER tag {tag:#x}, found {found:#x}")
    return value


def _encode(tag: int, value: bytes) -> bytes:
    """Encode an element back into DER."""
    length = len(value)
    if length < 0x80:
        header = bytes([tag, length])
    else:
        size = length.to_bytes((length.bit_length() + 7) // 8, "big")
        header = bytes([tag, 0x80 | len(size)]) + size
    return header + value


def _content_info(data: bytes) -> tuple[str, bytes]:
    """Return a ContentInfo's type and its explicitly tagged content."""
    parts = _children(data)
    if len(parts) != 2 or parts[0][0] != _OID or parts[1][0] != _CONTEXT_0:
        raise ValueError("Malformed PKCS#12 ContentInfo")
    return _oid(parts[0][1]), parts[1][1]


def _octets(tag: int, value: bytes) -> bytes:
    """Return the bytes of an OCTET STRING, joining a constructed one's pieces."""
    if tag == _OCTET_STRING:
        return value
    if tag == _OCTET_STRING_CONSTRUCTED:
        return b"".join(_octets(*piece) for piece in _children(value))
    raise ValueError(f"Expected an OCTET STRING, found tag {tag:#x}")


def _int(value: bytes) -> int:
    """Return a DER INTEGER's value."""
    return int.from_bytes(value, "big", signed=True)


def _oid(value: bytes) -> str:
    """Return an OBJECT IDENTIFIER in dotted form."""
    if not value:
        raise ValueError("Empty OBJECT IDENTIFIER")
    arcs: list[int] = []
    current = 0
    for byte in value:
        current = current << 7 | byte & 0x7F
        if not byte & 0x80:
            arcs.append(current)
            current = 0
    first = min(arcs[0] // 40, 2)
    return ".".join(str(arc) for arc in (first, arcs[0] - 40 * first, *arcs[1:]))
