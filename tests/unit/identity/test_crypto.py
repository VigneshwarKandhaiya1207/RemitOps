"""Token encryption at rest: what a reader of Redis gets from a stored session.

Sessions keep the user's tokens in Redis, encrypted with AES-256-GCM. These tests fix the
guarantees: only the key holder can read a blob, any change to it is detected, and a blob
belongs to one context (the session ID) and cannot be moved to another.
"""

import secrets

import pytest

from remitops.identity.crypto import DecryptionError, TokenCipher

KEY = bytes(range(32))
CONTEXT = b"session-id-1"
TOKENS = b'{"access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature"}'


@pytest.fixture
def cipher() -> TokenCipher:
    return TokenCipher(KEY)


def test_round_trip(cipher: TokenCipher) -> None:
    sealed = cipher.encrypt(TOKENS, context=CONTEXT)

    assert cipher.decrypt(sealed, context=CONTEXT) == TOKENS


def test_empty_plaintext_round_trips(cipher: TokenCipher) -> None:
    assert cipher.decrypt(cipher.encrypt(b"", context=CONTEXT), context=CONTEXT) == b""


def test_ciphertext_does_not_contain_the_plaintext(cipher: TokenCipher) -> None:
    sealed = cipher.encrypt(TOKENS, context=CONTEXT)

    assert b"access_token" not in sealed
    assert b"eyJhbGciOiJSUzI1NiJ9" not in sealed


def test_encrypting_twice_gives_different_ciphertexts(cipher: TokenCipher) -> None:
    # A fresh random nonce each time: equal tokens are not recognisable as equal.
    assert cipher.encrypt(TOKENS, context=CONTEXT) != cipher.encrypt(TOKENS, context=CONTEXT)


@pytest.mark.parametrize("position", [0, 11, 12, 20, -1], ids=lambda p: f"byte{p}")
def test_any_changed_byte_is_detected(cipher: TokenCipher, position: int) -> None:
    # Covers the nonce (0, 11), the ciphertext (12, 20) and the authentication tag (-1).
    sealed = bytearray(cipher.encrypt(TOKENS, context=CONTEXT))
    sealed[position] ^= 0x01

    with pytest.raises(DecryptionError):
        cipher.decrypt(bytes(sealed), context=CONTEXT)


def test_a_blob_cannot_be_moved_to_another_context(cipher: TokenCipher) -> None:
    sealed = cipher.encrypt(TOKENS, context=CONTEXT)

    with pytest.raises(DecryptionError):
        cipher.decrypt(sealed, context=b"session-id-2")


def test_another_key_cannot_decrypt(cipher: TokenCipher) -> None:
    sealed = cipher.encrypt(TOKENS, context=CONTEXT)

    with pytest.raises(DecryptionError):
        TokenCipher(secrets.token_bytes(32)).decrypt(sealed, context=CONTEXT)


@pytest.mark.parametrize("length", [0, 11, 27])
def test_truncated_blobs_are_refused(cipher: TokenCipher, length: int) -> None:
    sealed = cipher.encrypt(TOKENS, context=CONTEXT)

    with pytest.raises(DecryptionError):
        cipher.decrypt(sealed[:length], context=CONTEXT)


def test_decryption_errors_do_not_reveal_details(cipher: TokenCipher) -> None:
    with pytest.raises(DecryptionError) as raised:
        cipher.decrypt(b"x" * 40, context=CONTEXT)

    assert str(raised.value) == "token data could not be decrypted"


@pytest.mark.parametrize("length", [16, 24, 31, 33])
def test_only_256_bit_keys_are_accepted(length: int) -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        TokenCipher(bytes(length))
