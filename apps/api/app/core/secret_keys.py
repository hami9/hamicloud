import base64
import hashlib
import re


# Fingerprint of the retired sample key. It must never encrypt new secrets.
_RETIRED_KEY_ID = "861009ec4d599fab1f40abc76e6f8988"


def decode_secret_key(value: str | None) -> bytes:
    if value is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}=?", value):
        raise ValueError("must be 32 bytes encoded as canonical URL-safe Base64")

    unpadded = value.removesuffix("=")
    key = base64.b64decode(unpadded + "=", altchars=b"-_", validate=True)
    if base64.urlsafe_b64encode(key).decode("ascii").removesuffix("=") != unpadded:
        raise ValueError("must be 32 bytes encoded as canonical URL-safe Base64")
    return key


def secret_key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:32]


def validate_active_key(key: bytes) -> None:
    if len(key) != 32:
        raise ValueError("must be a 32-byte key")
    if secret_key_id(key) == _RETIRED_KEY_ID:
        raise ValueError("must not use the retired sample key")
