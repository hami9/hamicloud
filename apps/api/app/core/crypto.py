import base64
import binascii
import os
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import settings
from app.core.secret_keys import secret_key_id, validate_active_key


_V2_CONTEXT = b"hamicloud/workspace-secret/v2"
_NONCE_BYTES = 12
_TAG_BYTES = 16


class SecretDecryptionError(ValueError):
    """Raised when a secret's format, key, or authentication check fails."""


class WorkspaceSecretCipher:
    def __init__(self, key: bytes) -> None:
        validate_active_key(key)
        self._key = key
        key_id = secret_key_id(key)
        self.prefix = f"v2:{key_id}:"
        self._aad_prefix = _V2_CONTEXT + b"\x00" + bytes.fromhex(key_id)

    def _workspace_key(self, workspace_id: uuid.UUID) -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=workspace_id.bytes,
            info=_V2_CONTEXT,
        ).derive(self._key)

    def _aad(self, workspace_id: uuid.UUID, secret_name: str) -> bytes:
        return self._aad_prefix + workspace_id.bytes + secret_name.encode("utf-8")

    def encrypt(self, plaintext: str, workspace_id: uuid.UUID, secret_name: str) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = AESGCM(self._workspace_key(workspace_id)).encrypt(
            nonce, plaintext.encode("utf-8"), self._aad(workspace_id, secret_name)
        )
        return self.prefix + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")

    def decrypt(self, token: str, workspace_id: uuid.UUID, secret_name: str) -> str:
        if not token.startswith(self.prefix):
            raise SecretDecryptionError("Unsupported encrypted secret format or key ID")
        return _decrypt_payload(
            token[len(self.prefix) :],
            self._workspace_key(workspace_id),
            self._aad(workspace_id, secret_name),
        )


def encrypt_secret(plaintext: str, workspace_id: uuid.UUID, secret_name: str) -> str:
    return WorkspaceSecretCipher(settings.active_secret_key()).encrypt(
        plaintext, workspace_id, secret_name
    )


def decrypt_secret(token: str, workspace_id: uuid.UUID, secret_name: str) -> str:
    return WorkspaceSecretCipher(settings.active_secret_key()).decrypt(
        token, workspace_id, secret_name
    )


def decrypt_legacy_secret(
    token: str, workspace_id: uuid.UUID, secret_name: str, legacy_keys: tuple[bytes, ...]
) -> str:
    """Read a v1 row during offline rotation using explicitly supplied legacy keys."""
    if not token.startswith("v1:"):
        raise SecretDecryptionError("Unsupported legacy secret format")
    aad = f"{workspace_id}:{secret_name}".encode("utf-8")
    nonce, ciphertext = _decode_payload(token[3:])
    for key in legacy_keys:
        try:
            return _decrypt(nonce, ciphertext, key, aad)
        except InvalidTag:
            continue
    raise SecretDecryptionError("Legacy secret failed authentication with all supplied keys")


def _decrypt_payload(payload: str, key: bytes, aad: bytes) -> str:
    nonce, ciphertext = _decode_payload(payload)
    try:
        return _decrypt(nonce, ciphertext, key, aad)
    except InvalidTag:
        raise SecretDecryptionError("Encrypted secret authentication failed") from None


def _decode_payload(payload: str) -> tuple[bytes, bytes]:
    try:
        raw = base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise SecretDecryptionError("Invalid Base64 secret payload") from None

    canonical = base64.urlsafe_b64encode(raw).decode("ascii")
    if payload not in (canonical, canonical.rstrip("=")):
        raise SecretDecryptionError("Invalid Base64 secret payload")
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise SecretDecryptionError("Encrypted secret payload is truncated")

    return raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]


def _decrypt(nonce: bytes, ciphertext: bytes, key: bytes, aad: bytes) -> str:
    if len(key) != 32:
        raise SecretDecryptionError("Invalid AES-256 key length")
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, aad).decode("utf-8")
    except UnicodeDecodeError:
        raise SecretDecryptionError("Encrypted secret could not be decoded") from None
