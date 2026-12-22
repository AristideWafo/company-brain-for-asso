"""Cryptographic primitives for the encrypted RGPD contacts vault."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MIN_MASTER_KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
SUBKEY_BYTES = 32

ENC_KEY_INFO = b"company-brain-contacts-aes256gcm-v1"
IDX_KEY_INFO = b"company-brain-contacts-blind-index-v1"

_E164_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")
_COUNTRY_CODE_RE = re.compile(r"^\+[1-9][0-9]{0,3}$")
_SEPARATOR_RE = re.compile(r"[\s.\-()]+")
_FR_LOCAL_MOBILE_RE = re.compile(r"^0[67][0-9]{8}$")
_FR_BARE_MOBILE_RE = re.compile(r"^33[67][0-9]{8}$")
_WHITESPACE_RE = re.compile(r"\s")


def validate_master_key(master_key: str) -> bytes:
    """Validate ``BRAIN_CONTACTS_MASTER_KEY`` and return its UTF-8 bytes.

    Fails closed if the key is missing, shorter than 32 UTF-8 bytes, or still
    starts with a ``CHANGE_ME`` placeholder prefix.
    """
    if not isinstance(master_key, str) or not master_key.strip():
        raise ValueError("BRAIN_CONTACTS_MASTER_KEY must be a non-empty string.")
    if master_key.strip().upper().startswith("CHANGE_ME"):
        raise ValueError(
            "BRAIN_CONTACTS_MASTER_KEY must not start with CHANGE_ME placeholder."
        )
    key_bytes = master_key.encode("utf-8")
    if len(key_bytes) < MIN_MASTER_KEY_BYTES:
        raise ValueError(
            f"BRAIN_CONTACTS_MASTER_KEY must be at least {MIN_MASTER_KEY_BYTES} UTF-8 bytes."
        )
    return key_bytes


def derive_subkeys(master_key: str) -> tuple[bytes, bytes]:
    """Derive domain-separated ``(enc_key, idx_key)`` 32-byte keys via HKDF-SHA256."""
    ikm = validate_master_key(master_key)
    enc_key = HKDF(
        algorithm=hashes.SHA256(),
        length=SUBKEY_BYTES,
        salt=None,
        info=ENC_KEY_INFO,
    ).derive(ikm)
    idx_key = HKDF(
        algorithm=hashes.SHA256(),
        length=SUBKEY_BYTES,
        salt=None,
        info=IDX_KEY_INFO,
    ).derive(ikm)
    return enc_key, idx_key


def _require_subkey(key: bytes, name: str) -> None:
    if not isinstance(key, (bytes, bytearray)) or len(key) != SUBKEY_BYTES:
        raise ValueError(f"{name} must be exactly {SUBKEY_BYTES} bytes.")


def encrypt_payload(enc_key: bytes, payload: dict[str, Any], aad: str) -> bytes:
    """Encrypt a JSON payload with AES-256-GCM and a random 96-bit nonce.

    The returned blob layout is ``nonce (12 bytes) || ciphertext_with_tag``.
    ``aad`` (typically ``person_id``) is authenticated to prevent row swapping.
    """
    _require_subkey(enc_key, "enc_key")
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dictionary.")
    if not isinstance(aad, str) or not aad:
        raise ValueError("aad must be a non-empty string.")

    nonce = os.urandom(NONCE_BYTES)
    plaintext = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    ciphertext = AESGCM(bytes(enc_key)).encrypt(nonce, plaintext, aad.encode("utf-8"))
    return nonce + ciphertext


def decrypt_payload(enc_key: bytes, blob: bytes, aad: str) -> dict[str, Any]:
    """Decrypt and authenticate an AES-256-GCM blob produced by ``encrypt_payload``."""
    _require_subkey(enc_key, "enc_key")
    if not isinstance(aad, str) or not aad:
        raise ValueError("aad must be a non-empty string.")
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < NONCE_BYTES + TAG_BYTES:
        raise InvalidTag("Encrypted payload is truncated or malformed.")

    raw = bytes(blob)
    nonce = raw[:NONCE_BYTES]
    ciphertext = raw[NONCE_BYTES:]
    plaintext = AESGCM(bytes(enc_key)).decrypt(nonce, ciphertext, aad.encode("utf-8"))

    decoded = json.loads(plaintext.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise TypeError("Decrypted payload must be a JSON object.")
    return decoded


def normalize_email(email: str) -> str:
    """Strip, lowercase, and validate an email address."""
    if not isinstance(email, str):
        raise TypeError("Email must be a string.")
    normalized = email.strip().lower()
    if not normalized or _WHITESPACE_RE.search(normalized):
        raise ValueError(f"Invalid email address: {email!r}")
    if normalized.count("@") != 1:
        raise ValueError(f"Invalid email address: {email!r}")
    local, domain = normalized.split("@", 1)
    if (
        not local
        or not domain
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
        or ".." in domain
    ):
        raise ValueError(f"Invalid email address: {email!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized):
        raise ValueError(f"Invalid email address: {email!r}")
    return normalized


def normalize_e164_phone(phone: str, default_country_code: str = "+33") -> str:
    """Normalize a phone number to strict E.164 format (``+[1-9][0-9]{7,14}``)."""
    if not isinstance(phone, str):
        raise TypeError("Phone number must be a string.")
    if not _COUNTRY_CODE_RE.fullmatch(default_country_code):
        raise ValueError(f"Invalid default_country_code: {default_country_code!r}")

    cleaned = _SEPARATOR_RE.sub("", phone.strip())
    if not cleaned:
        raise ValueError(f"Invalid phone number: {phone!r}")

    if cleaned.startswith("00"):
        candidate = "+" + cleaned[2:]
    elif cleaned.startswith("+"):
        candidate = cleaned
    elif default_country_code == "+33" and _FR_LOCAL_MOBILE_RE.fullmatch(cleaned):
        candidate = "+33" + cleaned[1:]
    elif default_country_code == "+33" and _FR_BARE_MOBILE_RE.fullmatch(cleaned):
        candidate = "+" + cleaned
    else:
        raise ValueError(f"Invalid or unsupported phone number format: {phone!r}")

    if not _E164_RE.fullmatch(candidate):
        raise ValueError(f"Phone number does not match E.164 format: {phone!r}")
    return candidate


def blind_index(idx_key: bytes, domain: str, normalized_value: str) -> str:
    """Compute a domain-separated HMAC-SHA256 hex digest for blind lookups."""
    _require_subkey(idx_key, "idx_key")
    if not isinstance(domain, str) or not domain or ":" in domain:
        raise ValueError("domain must be a non-empty string without ':'.")
    if not isinstance(normalized_value, str) or not normalized_value:
        raise ValueError("normalized_value must be a non-empty string.")

    message = f"{domain}:{normalized_value}".encode()
    return hmac.new(bytes(idx_key), message, hashlib.sha256).hexdigest()


def sha256_hex(value: str) -> str:
    """Return the SHA-256 hex digest of a UTF-8 string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
