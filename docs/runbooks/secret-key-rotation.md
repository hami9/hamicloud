# Secret key rotation

The API reads `SECRET_ENCRYPTION_KEY` at startup. Use an independent, randomly generated 32-byte key for each installation, encoded as padded or unpadded URL-safe Base64. Keep the key in a secret manager and share it across the API replicas that use the same database. In Helm, the API reads it from the Kubernetes Secret named by `api.encryption.existingSecret`.

New secrets use AES-256-GCM with a random 96-bit nonce and an HKDF-SHA256 key derived for the workspace. The ciphertext carries a format version and a key ID. The secret's name and workspace are authenticated. The `key_version` API field counts updates to the secret value.

## Prepare the upgrade

1. Schedule downtime and stop all API replicas and other processes that can write `secret_references`. Keep them stopped through verification.
2. Take a database backup and verify that the matching source key and a restore procedure are available. Keep backup access restricted. A backup predating rotation still needs the key used when it was taken.
3. Generate a fresh destination key in your secret manager. In a maintenance process running the new release, inject `SECRET_ENCRYPTION_KEY` with that key and `DATABASE_URL_SYNC` with the target PostgreSQL URL. Use a database role that can read, lock, and update `secret_references`.
4. For `v1` rows, inject `SECRET_ENCRYPTION_LEGACY_KEYS` as a JSON array of URL-safe Base64 strings containing the exact 32-byte AES keys used by the old deployments. If an old configuration used the legacy fallback, recover the effective AES key using your authorized copy of that release and its configuration. For `v2` rows under prior keys, inject `SECRET_ENCRYPTION_PREVIOUS_KEYS` in the same JSON array format. Scope both variables to the maintenance process and omit any that do not apply.

## Rotate and verify

Run from the new release with the application package installed.

```sh
python -m app.rotate_secrets --dry-run
python -m app.rotate_secrets --apply
```

The dry run authenticates every row and reports how many need rotation. Apply repeats the checks and commits the rewritten ciphertexts together. A row with a missing source key, unsupported format, or failed authentication stops the operation and leaves all ciphertexts as they were. If the command fails, keep the API stopped while you resolve the reported error and retry.

Remove the source-key variables from the maintenance process and run `python -m app.rotate_secrets --dry-run` again. Confirm that the checked count matches and zero rows are eligible. Configure all replicas with the destination key, start them on the new release, and verify readiness. Retain the source key only as long as the corresponding backups need it.

After a successful apply, rolling back to an older API or key requires restoring the pre-rotation backup together with its matching key. If a source key was exposed, rotate or revoke the underlying credentials at their providers as well. Re-encrypting the live database cannot protect credentials already copied from an older snapshot.
