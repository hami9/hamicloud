"""Secret references in job environment variables.

A job env var value of exactly ``secret://NAME`` references the workspace
secret called NAME. The reference is stored as submitted; the value is only
decrypted by the runtime when the job starts. Any other value that starts
with ``secret://`` is malformed and must be rejected, never passed through.
"""

import re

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
