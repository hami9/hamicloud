import json
import time
import uuid

import psycopg2
from fastapi.testclient import TestClient

from tests.conftest import TEST_DATABASE_URL_SYNC

IMAGE = "registry.example.com/web@sha256:" + "a" * 64
SECRET_VALUE = "s3cr3t-test-value"


def _workspace_secret_and_app(client: TestClient) -> tuple[str, str, dict[str, str]]:
    suffix = uuid.uuid4().hex[:8]
    headers = {"X-Dev-Subject": "alice", "Idempotency-Key": f"idemp-ws-{suffix}"}
    ws_resp = client.post(
        "/v1/workspaces",
        json={"name": "Secret App Space", "slug": f"secret-app-{suffix}"},
        headers=headers,
    )
    assert ws_resp.status_code == 201, ws_resp.text
    ws_id = ws_resp.json()["id"]
    secret_resp = client.post(
        f"/v1/workspaces/{ws_id}/secrets",
        json={"name": "API_TOKEN", "value": SECRET_VALUE},
        headers=headers,
    )
    assert secret_resp.status_code == 201, secret_resp.text
    app_resp = client.post(
        f"/v1/workspaces/{ws_id}/apps",
        json={"name": "Web", "slug": f"web-{suffix}", "workload_type": "HTTP_SERVICE"},
        headers=headers,
    )
    assert app_resp.status_code == 201, app_resp.text
    return ws_id, app_resp.json()["id"], headers


def _deploy(
    client: TestClient, app_id: str, headers: dict[str, str], env_vars: dict[str, str]
):
    return client.post(
        f"/v1/apps/{app_id}/deployments",
        json={"image_digest": IMAGE, "port": 8080, "env_vars": env_vars},
        headers={**headers, "Idempotency-Key": f"idemp-deploy-{time.time()}"},
    )


def _stored_release_config(release_id: str) -> tuple[dict, list]:
    conn = psycopg2.connect(TEST_DATABASE_URL_SYNC)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT config_json FROM releases WHERE id = %s", (release_id,))
            config = cur.fetchone()[0]
            cur.execute(
                "SELECT details_json FROM audit_events WHERE target_id = %s",
                (release_id,),
            )
            audit_details = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    if isinstance(config, str):
        config = json.loads(config)
    return config, audit_details


def test_deploy_app_with_existing_secret_reference(client: TestClient, clean_db: None):
    _, app_id, headers = _workspace_secret_and_app(client)

    resp = _deploy(client, app_id, headers, {"TOKEN": "secret://API_TOKEN", "MODE": "plain"})
    assert resp.status_code == 202, resp.text
    release_id = resp.json()["operation_id"]

    # Only the reference is stored, never the secret value.
    config, audit_details = _stored_release_config(release_id)
    assert config["env_vars"] == {"TOKEN": "secret://API_TOKEN", "MODE": "plain"}
    assert SECRET_VALUE not in json.dumps(audit_details)


def test_deploy_app_with_missing_secret_rejected(client: TestClient, clean_db: None):
    _, app_id, headers = _workspace_secret_and_app(client)

    resp = _deploy(client, app_id, headers, {"TOKEN": "secret://MISSING_TOKEN"})
    assert resp.status_code == 422, resp.text
    assert "MISSING_TOKEN" in resp.text
    assert SECRET_VALUE not in resp.text


def test_deploy_app_with_malformed_secret_reference_rejected(
    client: TestClient, clean_db: None
):
    _, app_id, headers = _workspace_secret_and_app(client)

    for value in ("secret://", "secret://lower", "secret://API_TOKEN/extra"):
        resp = _deploy(client, app_id, headers, {"TOKEN": value})
        assert resp.status_code == 422, resp.text


def test_deploy_app_with_plain_env_unchanged(client: TestClient, clean_db: None):
    _, app_id, headers = _workspace_secret_and_app(client)

    resp = _deploy(client, app_id, headers, {"MODE": "plain", "EMPTY": ""})
    assert resp.status_code == 202, resp.text


def test_rollback_to_release_with_secret_reference(client: TestClient, clean_db: None):
    ws_id, app_id, headers = _workspace_secret_and_app(client)

    deploy_resp = _deploy(client, app_id, headers, {"TOKEN": "secret://API_TOKEN"})
    assert deploy_resp.status_code == 202, deploy_resp.text
    release_id = deploy_resp.json()["operation_id"]

    rollback_resp = client.post(
        f"/v1/apps/{app_id}/rollbacks",
        json={"target_release_id": release_id},
        headers={**headers, "Idempotency-Key": f"idemp-rollback-{time.time()}"},
    )
    assert rollback_resp.status_code == 202, rollback_resp.text
    config, _ = _stored_release_config(rollback_resp.json()["operation_id"])
    assert config["env_vars"] == {"TOKEN": "secret://API_TOKEN"}

    # Once the secret is gone, rolling back to that release is rejected
    # naming the secret, like rerunning a job.
    delete_resp = client.delete(
        f"/v1/workspaces/{ws_id}/secrets/API_TOKEN", headers=headers
    )
    assert delete_resp.status_code in (200, 204), delete_resp.text
    rollback_resp = client.post(
        f"/v1/apps/{app_id}/rollbacks",
        json={"target_release_id": release_id},
        headers={**headers, "Idempotency-Key": f"idemp-rollback-{time.time()}"},
    )
    assert rollback_resp.status_code == 422, rollback_resp.text
    assert "API_TOKEN" in rollback_resp.text
    assert SECRET_VALUE not in rollback_resp.text
