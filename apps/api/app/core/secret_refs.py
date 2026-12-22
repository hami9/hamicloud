"""Secret references in workload environment variables.

A job or app env var value of exactly ``secret://NAME`` references the
workspace secret called NAME. The reference is stored as submitted; the
value is only decrypted by the runtime when the workload starts. Any other
value that starts with ``secret://`` is malformed and must be rejected,
never passed through.
"""

import re
import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.secret import SecretReference

SECRET_REF_PREFIX = "secret://"
# Same name rules as secret creation (app.schemas.secret).
_SECRET_REF_PATTERN = re.compile(r"^secret://([A-Z0-9_]{1,100})$")


class SecretReferenceError(ValueError):
    """Raised when an env var holds a malformed secret reference."""


def parse_secret_references(env_vars: dict[str, str]) -> dict[str, str]:
    """Return {env var name: secret name} for every secret reference.

    Plain values are ignored. A value starting with ``secret://`` that is
    not exactly ``secret://NAME`` raises SecretReferenceError. Error text
    names the env var only, never the submitted value.
    """
    references: dict[str, str] = {}
    for env_name in sorted(env_vars):
        value = env_vars[env_name]
        if not value.startswith(SECRET_REF_PREFIX):
            continue
        match = _SECRET_REF_PATTERN.match(value)
        if match is None:
            raise SecretReferenceError(
                f"Env var '{env_name}' has a malformed secret reference; "
                "use secret://NAME where NAME uses only A-Z, 0-9 and _"
            )
        references[env_name] = match.group(1)
    return references


def env_vars_from_config(config_json: dict[str, Any] | None) -> dict[str, str]:
    """Return the env vars stored in a release config, or {} if none.

    Only string values count; anything else in a stored config is ignored
    here and never reaches the workload.
    """
    env_vars = (config_json or {}).get("env_vars")
    if not isinstance(env_vars, dict):
        return {}
    return {str(k): v for k, v in env_vars.items() if isinstance(v, str)}


async def validate_secret_references(
    db: AsyncSession, workspace_id: uuid.UUID, env_vars: dict[str, str]
) -> None:
    """Reject malformed or missing secret:// references with 422.

    Only the reference is stored in env_vars; the secret value is decrypted
    by the runtime at workload start and never appears here or in audit
    details. Errors name the secret and env var, never a value.
    """
    try:
        references = parse_secret_references(env_vars or {})
    except SecretReferenceError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    if not references:
        return
    names = sorted(set(references.values()))
    stmt = select(SecretReference.name).where(
        SecretReference.workspace_id == workspace_id,
        SecretReference.name.in_(names),
    )
    existing = set((await db.execute(stmt)).scalars().all())
    for env_name in sorted(references):
        secret_name = references[env_name]
        if secret_name not in existing:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Secret '{secret_name}' referenced by env var '{env_name}' "
                    "does not exist in this workspace"
                ),
            )
