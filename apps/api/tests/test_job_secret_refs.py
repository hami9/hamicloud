import json
import time

import psycopg2
import pytest
from fastapi.testclient import TestClient

from app.core.secret_refs import SecretReferenceError, parse_secret_references

TEST_DATABASE_URL_SYNC = "postgresql://hamicloud:hamicloud_secret@localhost:5432/hamicloud_test"


def test_parse_secret_references_plain_and_valid():
    assert parse_secret_references({}) == {}
    assert parse_secret_references({"MODE": "plain", "URL": "https://example.com"}) == {}
    assert parse_secret_references(
        {"TOKEN": "secret://API_TOKEN", "MODE": "plain", "OTHER": "secret://A1_2"}
    ) == {"TOKEN": "API_TOKEN", "OTHER": "A1_2"}


@pytest.mark.parametrize(
    "value",
    [
        "secret://",
        "secret://lower",
        "secret://HAS-DASH",
        "secret://API_TOKEN/extra",
        "secret://" + "A" * 101,
    ],
)
def test_parse_secret_references_malformed(value: str):
    with pytest.raises(SecretReferenceError, match="TOKEN"):
        parse_secret_references({"TOKEN": value})


def _workspace_and_secret(client: TestClient) -> tuple[str, dict[str, str]]:
    headers = {"X-Dev-Subject": "alice", "Idempotency-Key": f"idemp-ws-{time.time()}"}
    ws_resp = client.post(
        "/v1/workspaces",
        json={"name": "Secret Job Space", "slug": "secret-job-space"},
        headers=headers,
    )
    assert ws_resp.status_code == 201, ws_resp.text
    ws_id = ws_resp.json()["id"]
    secret_resp = client.post(
        f"/v1/workspaces/{ws_id}/secrets",
        json={"name": "API_TOKEN", "value": "s3cr3t-test-value"},
        headers=headers,
    )
    assert secret_resp.status_code == 201, secret_resp.text
    return ws_id, headers


def _submit_job(
    client: TestClient, ws_id: str, headers: dict[str, str], env_vars: dict[str, str]
):
    return client.post(
        f"/v1/workspaces/{ws_id}/jobs",
        json={
            "name": "secret-job",
            "image_digest": "docker.io/library/python:3.12-alpine",
            "command_args": ["python", "-c", "print('ok')"],
            "env_vars": env_vars,
            "timeout_seconds": 30,
            "max_retries": 0,
        },
        headers={**headers, "Idempotency-Key": f"idemp-job-{time.time()}"},
    )


def test_submit_job_with_existing_secret_reference(client: TestClient, clean_db: None):
    ws_id, headers = _workspace_and_secret(client)

    resp = _submit_job(
        client, ws_id, headers, {"TOKEN": "secret://API_TOKEN", "MODE": "plain"}
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["operation_id"]

    # Only the reference is stored, never the secret value.
    conn = psycopg2.connect(TEST_DATABASE_URL_SYNC)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT env_vars FROM jobs WHERE id = %s", (job_id,))
            stored = cur.fetchone()[0]
            cur.execute(
                "SELECT details_json FROM audit_events WHERE target_id = %s", (job_id,)
            )
            audit_details = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    if isinstance(stored, str):
        stored = json.loads(stored)
    assert stored == {"TOKEN": "secret://API_TOKEN", "MODE": "plain"}
    assert "s3cr3t-test-value" not in json.dumps(audit_details)


def test_submit_job_with_missing_secret_rejected(client: TestClient, clean_db: None):
    ws_id, headers = _workspace_and_secret(client)

    resp = _submit_job(client, ws_id, headers, {"TOKEN": "secret://MISSING_TOKEN"})
    assert resp.status_code == 422, resp.text
    assert "MISSING_TOKEN" in resp.text
    assert "s3cr3t-test-value" not in resp.text


def test_submit_job_with_malformed_secret_reference_rejected(
    client: TestClient, clean_db: None
):
    ws_id, headers = _workspace_and_secret(client)

    for value in ("secret://", "secret://lower", "secret://API_TOKEN/extra"):
        resp = _submit_job(client, ws_id, headers, {"TOKEN": value})
        assert resp.status_code == 422, resp.text


def test_submit_job_with_plain_env_unchanged(client: TestClient, clean_db: None):
    ws_id, headers = _workspace_and_secret(client)

    resp = _submit_job(client, ws_id, headers, {"MODE": "plain", "EMPTY": ""})
    assert resp.status_code == 202, resp.text
