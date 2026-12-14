from uuid import uuid4

from fastapi.testclient import TestClient

from briefready.main import app


client = TestClient(app)


def test_private_project_routes_require_owner_token() -> None:
    project_id = uuid4()
    for path in (
        f"/api/projects/{project_id}",
        f"/api/projects/{project_id}/status",
        f"/api/projects/{project_id}/workflow",
        f"/api/projects/{project_id}/requirements",
        f"/api/projects/{project_id}/questions",
        f"/api/projects/{project_id}/questions/planning",
        f"/api/projects/{project_id}/brief",
        f"/api/projects/{project_id}/brief/pdf",
        f"/api/projects/{project_id}/brief/text",
        f"/api/projects/{project_id}/quality",
        f"/api/projects/{project_id}/shares",
    ):
        response = client.get(path)
        assert response.status_code == 401, path


def test_create_project_checks_the_invitation_before_validating_input() -> None:
    response = client.post("/api/projects", json={"raw_request": ""})
    assert response.status_code == 401


def test_external_delivery_checks_the_invitation_before_processing_input() -> None:
    project_id = uuid4()
    response = client.post(
        f"/api/projects/{project_id}/delivery/slack",
        json={"confirm_send": False, "expected_project_version": 1, "idempotency_key": "send-one"},
    )
    assert response.status_code == 401


def test_share_credential_does_not_authorize_owner_routes() -> None:
    project_id = uuid4()
    response = client.get(
        f"/api/projects/{project_id}",
        headers={"X-Share-Token": "share-secret"},
    )
    assert response.status_code == 401
    response = client.get(f"/api/shares/{uuid4()}")
    assert response.status_code == 401

