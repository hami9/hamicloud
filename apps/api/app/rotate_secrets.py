"""Offline, transactional rotation of workspace secret encryption keys."""

import argparse
import json
import os
import sys
import uuid

from sqlalchemy import Connection, create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.crypto import SecretDecryptionError, WorkspaceSecretCipher, decrypt_legacy_secret
from app.core.secret_keys import decode_secret_key
from app.models.secret import SecretReference


def rotate_secrets(
    connection: Connection,
    active: WorkspaceSecretCipher,
    previous: dict[str, WorkspaceSecretCipher],
    legacy_keys: tuple[bytes, ...],
    *,
    apply: bool,
) -> tuple[int, int]:
    # Block concurrent secret writes for the entire transaction, and fail if a writer is active.
    connection.execute(text("LOCK TABLE secret_references IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    page = (
        select(
            SecretReference.id,
            SecretReference.workspace_id,
            SecretReference.name,
            SecretReference.encrypted_value,
        )
        .order_by(SecretReference.id)
        .limit(500)
    )
    cursor: uuid.UUID | None = None
    checked = changed = 0
    while True:
        query = page if cursor is None else page.where(SecretReference.id > cursor)
        rows = connection.execute(query).tuples().all()
        if not rows:
            return checked, changed

        for row_id, workspace_id, name, token in rows:
            checked += 1
            try:
                if token.startswith(active.prefix):
                    active.decrypt(token, workspace_id, name)
                    continue
                if token.startswith("v1:") and legacy_keys:
                    value = decrypt_legacy_secret(token, workspace_id, name, legacy_keys)
                else:
                    prefix = token.rpartition(":")[0] + ":"
                    source_cipher = previous.get(prefix)
                    if source_cipher is None:
                        raise SecretDecryptionError("no matching source key or format")
                    value = source_cipher.decrypt(token, workspace_id, name)
            except SecretDecryptionError as exc:
                raise RuntimeError(f"Secret row {row_id}: {exc}") from None

            changed += 1
            if apply:
                connection.execute(
                    update(SecretReference)
                    .where(SecretReference.id == row_id)
                    .values(
                        encrypted_value=active.encrypt(value, workspace_id, name),
                        updated_at=SecretReference.updated_at,
                    )
                )
        cursor = rows[-1][0]


def _source_keys(name: str) -> tuple[bytes, ...]:
    value = os.environ.get(name)
    if value is None:
        return ()
    try:
        entries = json.loads(value)
        if not isinstance(entries, list) or any(not isinstance(item, str) for item in entries):
            raise ValueError
        return tuple(dict.fromkeys(decode_secret_key(item) for item in entries))
    except ValueError:
        raise RuntimeError(f"{name} must be a JSON array of canonical URL-safe Base64 32-byte keys") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Verify every row without updating it (default)"
    )
    mode.add_argument("--apply", action="store_true", help="Commit the verified rotation")
    args = parser.parse_args()
    try:
        active_key = settings.active_secret_key()
        active = WorkspaceSecretCipher(active_key)
        previous = {
            cipher.prefix: cipher
            for cipher in map(WorkspaceSecretCipher, _source_keys("SECRET_ENCRYPTION_PREVIOUS_KEYS"))
        }
        legacy_keys = _source_keys("SECRET_ENCRYPTION_LEGACY_KEYS")
        if active.prefix in previous or active_key in legacy_keys:
            raise ValueError("The source and destination keys must be distinct")
        database_url = os.environ.get("DATABASE_URL_SYNC")
        if not database_url:
            raise ValueError("DATABASE_URL_SYNC is required for rotation")
        try:
            url = make_url(database_url)
        except ValueError:
            raise ValueError("DATABASE_URL_SYNC must be a valid PostgreSQL URL") from None
        if url.drivername not in {"postgresql", "postgresql+psycopg2"}:
            raise ValueError("DATABASE_URL_SYNC must be a synchronous PostgreSQL URL")

        engine = create_engine(url, hide_parameters=True)
        try:
            with engine.begin() as connection:
                checked, changed = rotate_secrets(
                    connection, active, previous, legacy_keys, apply=args.apply
                )
        finally:
            engine.dispose()
    except SQLAlchemyError:
        print(
            "Rotation failed. Check database configuration, connectivity, schema, and active writers.",
            file=sys.stderr,
        )
        return 1
    except (ValueError, RuntimeError) as exc:
        print(f"Rotation failed. {exc}", file=sys.stderr)
        return 1

    action = "rotated" if args.apply else "eligible for rotation"
    print(f"Checked {checked} secret rows. {changed} {action}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
