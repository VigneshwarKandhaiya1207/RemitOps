"""Encryption of tokens at rest, with AES-256-GCM.

A sealed blob is ``nonce (12 bytes) || ciphertext || tag (16 bytes)``. The caller's context (the
session ID) is authenticated as associated data but not stored: a blob decrypts only under the
context it was sealed for, so it cannot be copied into another session.
"""

import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16


class DecryptionError(Exception):
    """A blob that is not readable with this key and context. Never says which check failed."""

    def __init__(self) -> None:
        super().__init__("token data could not be decrypted")


class TokenCipher:
    """Seals and opens token data with one 256-bit key."""

    def __init__(self, key: bytes) -> None:
        # AES also accepts 128- and 192-bit keys; refusing them keeps weaker keys out by design.
        if len(key) != KEY_BYTES:
            raise ValueError(f"the token encryption key must be {KEY_BYTES} bytes")
        self._aead = AESGCM(key)

    def encrypt(self, plaintext: bytes, *, context: bytes) -> bytes:
        # A random 96-bit nonce per message. A nonce must never repeat under one key; at the
        # rate sessions are written, random nonces keep that risk negligible.
        nonce = os.urandom(NONCE_BYTES)
        return nonce + self._aead.encrypt(nonce, plaintext, context)

    def decrypt(self, sealed: bytes, *, context: bytes) -> bytes:
        if len(sealed) < NONCE_BYTES + TAG_BYTES:
            raise DecryptionError
        nonce, ciphertext = sealed[:NONCE_BYTES], sealed[NONCE_BYTES:]
        try:
            return self._aead.decrypt(nonce, ciphertext, context)
        except InvalidTag:
            raise DecryptionError from None
