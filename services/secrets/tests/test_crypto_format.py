"""The stored format of the encryption, as another implementation would write it
(OPS-SECRET-3, OPS-SECRET-15).

A row written by an earlier release must still decrypt, so the format is checked
against blobs built here with `cryptography`'s AES-GCM directly, never through the
service's own helpers on both sides:

- a wrapped data key is a 12-byte nonce followed by the AES-GCM ciphertext and tag of
  the key, with `herd-secrets:kek-wrap:<version>` as associated data;
- a value's nonce is 12 bytes, stored in its own column, and its ciphertext is
  AES-GCM under the data key with `herd-secrets:value:<secret id>:<key version>`
  as associated data.

`load_kek` takes strict base64 only: a key with one character outside the alphabet is
refused, even where the rest decodes to 32 bytes, and the refusal never repeats the
key. Every key is generated here with `os.urandom`.
"""

import base64
import os
import uuid

import pytest
from app.services import crypto
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _wrap_aad(version: int) -> bytes:
    return f"herd-secrets:kek-wrap:{version}".encode()


def _value_aad(secret_id: uuid.UUID, key_version: int) -> bytes:
    return f"herd-secrets:value:{secret_id}:{key_version}".encode()


@pytest.mark.parametrize("version", [1, 2, 17])
def test_a_wrapped_key_is_a_12_byte_nonce_then_the_ciphertext(version):
    kek, dek = os.urandom(32), os.urandom(32)
    wrapped = crypto.wrap_dek(kek, dek, version)
    assert len(wrapped) == 12 + 32 + 16
    assert AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], _wrap_aad(version)) == dek


@pytest.mark.parametrize("version", [1, 2, 17])
def test_a_key_wrapped_in_that_format_unwraps(version):
    kek, dek, nonce = os.urandom(32), os.urandom(32), os.urandom(12)
    wrapped = nonce + AESGCM(kek).encrypt(nonce, dek, _wrap_aad(version))
    assert crypto.unwrap_dek(kek, wrapped, version) == dek


@pytest.mark.parametrize("plaintext", [b"", b"x", b'{"password":"pw"}', os.urandom(300)])
def test_a_value_nonce_is_12_bytes_and_the_ciphertext_is_aes_gcm_over_the_row(plaintext):
    dek, secret_id = os.urandom(32), uuid.uuid4()
    nonce, ciphertext = crypto.encrypt_value(dek, plaintext, secret_id=secret_id, key_version=3)
    assert len(nonce) == 12
    assert AESGCM(dek).decrypt(nonce, ciphertext, _value_aad(secret_id, 3)) == plaintext


@pytest.mark.parametrize("plaintext", [b"", b"x", b'{"password":"pw"}', os.urandom(300)])
def test_a_value_encrypted_in_that_format_decrypts(plaintext):
    dek, secret_id, nonce = os.urandom(32), uuid.uuid4(), os.urandom(12)
    ciphertext = AESGCM(dek).encrypt(nonce, plaintext, _value_aad(secret_id, 3))
    assert (
        crypto.decrypt_value(dek, nonce, ciphertext, secret_id=secret_id, key_version=3)
        == plaintext
    )


def _with_inserted(encoded: str, character: str, at: int) -> str:
    return encoded[:at] + character + encoded[at:]


@pytest.mark.parametrize("character", ["*", " ", "\n", "-", "_", "."], ids=repr)
@pytest.mark.parametrize("at", [0, 20, 44], ids=["first", "middle", "last"])
def test_load_kek_refuses_a_character_outside_the_base64_alphabet(character, at):
    encoded = base64.b64encode(os.urandom(32)).decode()
    assert len(base64.b64decode(encoded, validate=True)) == 32
    with pytest.raises(crypto.KekError) as refused:
        crypto.load_kek(_with_inserted(encoded, character, at))
    message = str(refused.value)
    assert message.startswith("SECRETS_KEK is not valid base64: ")
    assert encoded not in message
    assert encoded[:8] not in message
