"""Encrypted RGPD contacts vault and magic-link identity resolution."""

from contacts.crypto import (
    ENC_KEY_INFO,
    IDX_KEY_INFO,
    MIN_MASTER_KEY_BYTES,
    blind_index,
    decrypt_payload,
    derive_subkeys,
    encrypt_payload,
    normalize_e164_phone,
    normalize_email,
    validate_master_key,
)
from contacts.magic_link import MagicLinkError, MagicLinkManager
from contacts.store import ContactRecord, ContactsVault

__all__ = [
    "ENC_KEY_INFO",
    "IDX_KEY_INFO",
    "MIN_MASTER_KEY_BYTES",
    "ContactRecord",
    "ContactsVault",
    "MagicLinkError",
    "MagicLinkManager",
    "blind_index",
    "decrypt_payload",
    "derive_subkeys",
    "encrypt_payload",
    "normalize_e164_phone",
    "normalize_email",
    "validate_master_key",
]
