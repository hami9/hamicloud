import base64
import json
import os
import sys
import uuid

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, insert, select

from app.core import secret_keys
from app.core.config import settings
from app.core.crypto import SecretDecryptionError, WorkspaceSecretCipher
from app.main import app
from app.models.secret import SecretReference
from app.models.workspace import Workspace
from app.rotate_secrets import main


def encode(key):
    return base64.urlsafe_b64encode(key).decode("ascii")


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize("value", [None, "", "not-a-key", encode(os.urandom(31))])
def test_invalid_key_prevents_startup(monkeypatch, environment, value):
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", "hamicloud-api")
    monkeypatch.setattr(settings, "SECRET_ENCRYPTION_KEY", None if value is None else SecretStr(value))
    with pytest.raises(RuntimeError, match="SECRET_ENCRYPTION_KEY (is required|must be)"):
        with TestClient(app):
            pass


def test_key_decoder_accepts_canonical_forms_only(monkeypatch):
    key = os.urandom(32)
    encoded = encode(key)
    assert secret_keys.decode_secret_key(encoded) == key
    assert secret_keys.decode_secret_key(encoded[:-1]) == key
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    noncanonical_tail = alphabet[alphabet.index(encoded[-2]) + 1]
    for invalid in (encoded + "=", encoded + "\n", "+" + encoded[1:], encoded[:-2] + noncanonical_tail + "="):
        with pytest.raises(ValueError, match="canonical URL-safe Base64"):
            secret_keys.decode_secret_key(invalid)

    monkeypatch.setattr(secret_keys, "_RETIRED_KEY_ID", secret_keys.secret_key_id(key))
    for value in (encoded, encoded[:-1]):
        monkeypatch.setattr(settings, "SECRET_ENCRYPTION_KEY", SecretStr(value))
        with pytest.raises(RuntimeError, match="retired sample key"):
            settings.active_secret_key()


def test_workspace_cipher_uses_distinct_keys_and_nonces():
    first, second = uuid.uuid4(), uuid.uuid4()
    cipher = WorkspaceSecretCipher(os.urandom(32))
    assert cipher._workspace_key(first) != cipher._workspace_key(second)
    token = cipher.encrypt("stored value", first, "TOKEN")
    assert token != cipher.encrypt("stored value", first, "TOKEN")
    assert cipher.decrypt(token, first, "TOKEN") == "stored value"
    with pytest.raises(SecretDecryptionError):
        cipher.decrypt(token, second, "TOKEN")
    with pytest.raises(SecretDecryptionError):
        cipher.decrypt(token, first, "OTHER_TOKEN")


def test_rotation_checks_legacy_and_previous_keys_and_rolls_back_on_failure(clean_db, monkeypatch, capsys):
    workspace_id = uuid.uuid4()
    legacy_key, another_legacy_key, previous_key, active_key = (os.urandom(32) for _ in range(4))
    active = WorkspaceSecretCipher(active_key)
    legacy_id, another_legacy_id, previous_id = (uuid.UUID(int=i) for i in range(1, 4))
    engine = create_engine(settings.DATABASE_URL_SYNC)
    snapshot = select(
        SecretReference.id,
        SecretReference.encrypted_value,
        SecretReference.key_version,
        SecretReference.updated_at,
    ).order_by(SecretReference.id)

    def legacy_token(key, name):
        nonce = os.urandom(12)
        blob = AESGCM(key).encrypt(nonce, b"legacy value", f"{workspace_id}:{name}".encode())
        return "v1:" + encode(nonce + blob)

    try:
        with engine.begin() as connection:
            connection.execute(insert(Workspace).values(id=workspace_id, name="Rotation", slug="rotation"))
            connection.execute(insert(SecretReference), [
                {"id": legacy_id, "workspace_id": workspace_id, "name": "LEGACY",
                 "encrypted_value": legacy_token(legacy_key, "LEGACY"), "key_version": 2},
                {"id": another_legacy_id, "workspace_id": workspace_id, "name": "OTHER_LEGACY",
                 "encrypted_value": legacy_token(another_legacy_key, "OTHER_LEGACY"), "key_version": 3},
                {"id": previous_id, "workspace_id": workspace_id, "name": "PREVIOUS",
                 "encrypted_value": WorkspaceSecretCipher(previous_key).encrypt("previous value", workspace_id, "PREVIOUS"),
                 "key_version": 4},
            ])
            original = connection.execute(snapshot).all()

        monkeypatch.setattr(settings, "SECRET_ENCRYPTION_KEY", SecretStr(encode(active_key)))
        monkeypatch.setenv("SECRET_ENCRYPTION_LEGACY_KEYS", json.dumps([encode(legacy_key), encode(another_legacy_key)]))
        monkeypatch.delenv("SECRET_ENCRYPTION_PREVIOUS_KEYS", raising=False)
        monkeypatch.setattr(sys, "argv", ["rotate_secrets", "--apply"])
        assert main() == 1
        assert str(previous_id) in capsys.readouterr().err
        with engine.connect() as connection:
            assert connection.execute(snapshot).all() == original

        monkeypatch.setenv("SECRET_ENCRYPTION_PREVIOUS_KEYS", json.dumps([encode(previous_key)]))
        monkeypatch.setattr(sys, "argv", ["rotate_secrets", "--dry-run"])
        assert main() == 0
        assert "3 eligible for rotation" in capsys.readouterr().out
        with engine.connect() as connection:
            assert connection.execute(snapshot).all() == original

        monkeypatch.setattr(sys, "argv", ["rotate_secrets", "--apply"])
        assert main() == 0
        assert "3 rotated" in capsys.readouterr().out
        with engine.connect() as connection:
            rotated = connection.execute(snapshot).all()
        assert active.decrypt(rotated[0].encrypted_value, workspace_id, "LEGACY") == "legacy value"
        assert active.decrypt(rotated[1].encrypted_value, workspace_id, "OTHER_LEGACY") == "legacy value"
        assert active.decrypt(rotated[2].encrypted_value, workspace_id, "PREVIOUS") == "previous value"
        assert [(row.id, row.key_version, row.updated_at) for row in rotated] == [
            (row.id, row.key_version, row.updated_at) for row in original
        ]

        monkeypatch.delenv("SECRET_ENCRYPTION_LEGACY_KEYS")
        monkeypatch.delenv("SECRET_ENCRYPTION_PREVIOUS_KEYS")
        assert main() == 0
        assert "0 rotated" in capsys.readouterr().out
        with engine.connect() as connection:
            assert connection.execute(snapshot).all() == rotated
    finally:
        engine.dispose()
