from collections import deque
import os
from secrets import token_urlsafe
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from briefready.accounts import AccountMaintenanceError, assign_legacy, reset_password, seed_accounts
from briefready.api import auth, living_brief, projects, shares, speech
from briefready.auth import PASSWORDS, issue_access_token
from briefready.db import Base, session_scope
from briefready.main import create_app
from briefready.models import BriefVersionRecord, ProjectRecord, UserRecord
from briefready.repository import create_project
from briefready.security import issue_owner_token
from briefready.share_store import create_share


@pytest.fixture
def invites(monkeypatch):
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    db = create_engine(url) if url else create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    if not url:
        Base.metadata.create_all(db)
    secret = token_urlsafe(48)
    monkeypatch.setenv("BRIEFREADY_JWT_SECRET", secret)
    monkeypatch.delenv("BRIEFREADY_JWT_TTL_SECONDS", raising=False)
    monkeypatch.setattr(auth, "_attempts", deque())
    credentials = {}
    for role in ("admin", "judge"):
        username, password = f"{role}-{uuid4().hex}", token_urlsafe(24)
        credentials[role] = {"username": username, "password": password}
        monkeypatch.setenv(f"BRIEFREADY_{role.upper()}_USERNAME", username)
        monkeypatch.setenv(f"BRIEFREADY_{role.upper()}_PASSWORD", password)
    for module in (auth, living_brief, projects, shares, speech):
        monkeypatch.setattr(module, "engine", lambda: db)
    with session_scope(db) as session:
        assert seed_accounts(session) == 2
    with TestClient(create_app()) as client:
        yield client, db, credentials, secret
    db.dispose()


def _login(client, credential):
    response = client.post("/api/auth/login", json=credential)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def _bearer(payload):
    return {"Authorization": f"Bearer {payload['access_token']}"}


def test_login_me_expiration_and_invalid_credentials(invites):
    client, db, credentials, secret = invites
    payload = _login(client, credentials["admin"])
    assert payload["expires_in"] == 28_800
    assert set(payload["account"]) == {"id", "username", "role"}
    response = client.get("/api/auth/me", headers=_bearer(payload))
    assert response.json() == payload["account"]
    assert client.get("/api/health").json() == {"status": "ok"}
    assert client.get("/api/auth/me").status_code == 401
    bad = client.post("/api/auth/login", json={**credentials["admin"], "password": token_urlsafe()})
    missing = client.post("/api/auth/login", json={**credentials["admin"], "username": uuid4().hex})
    invalid_body = client.post("/api/auth/login", json={"password": credentials["admin"]["password"]})
    assert bad.status_code == missing.status_code == invalid_body.status_code == 401
    assert bad.json() == missing.json() == invalid_body.json()
    assert credentials["admin"]["password"] not in invalid_body.text
    with session_scope(db) as session:
        row = session.scalar(select(UserRecord).where(UserRecord.username == credentials["admin"]["username"]))
        assert row.password_hash.startswith("$argon2id$")
        expired = issue_access_token(row, secret, -1)
    assert client.get("/api/auth/me", headers=_bearer({"access_token": expired})).status_code == 401


def test_seeding_is_idempotent_and_reset_revokes_existing_tokens(invites, monkeypatch):
    client, db, credentials, _ = invites
    before = _login(client, credentials["judge"])
    new_password = token_urlsafe(24)
    monkeypatch.setenv("BRIEFREADY_JUDGE_PASSWORD", new_password)
    with session_scope(db) as session:
        assert seed_accounts(session) == 0
    assert client.get("/api/auth/me", headers=_bearer(before)).status_code == 200
    assert client.post("/api/auth/login", json={**credentials["judge"], "password": new_password}).status_code == 401
    monkeypatch.setenv("BRIEFREADY_RESET_PASSWORD", new_password)
    with session_scope(db) as session:
        reset_password(session, "judge")
    assert client.get("/api/auth/me", headers=_bearer(before)).status_code == 401
    assert client.post("/api/auth/login", json=credentials["judge"]).status_code == 401
    replacement = _login(client, {**credentials["judge"], "password": new_password})
    assert replacement["account"] == before["account"]


def test_login_rate_limit_expires_and_has_a_bounded_window(invites, monkeypatch):
    client, _, credentials, _ = invites
    now = 100.
    monkeypatch.setattr(auth, "monotonic", lambda: now)
    invalid = {**credentials["judge"], "password": token_urlsafe()}
    for _ in range(auth._PAIR_ATTEMPTS):
        assert client.post("/api/auth/login", json=invalid).status_code == 401
    blocked = client.post("/api/auth/login", json=credentials["judge"])
    assert blocked.status_code == 429 and blocked.headers["retry-after"] == "300"
    now += auth._LOGIN_WINDOW
    assert _login(client, credentials["judge"])["account"]["role"] == "judge"
    assert len(auth._attempts) == 1


def test_project_account_binding_owner_token_and_disabled_account(invites, monkeypatch):
    client, db, credentials, _ = invites
    admin = _bearer(_login(client, credentials["admin"]))
    judge = _bearer(_login(client, credentials["judge"]))
    response = client.post("/api/projects", headers=admin, json={"raw_request": "A portfolio website."})
    assert response.status_code == 201, response.text
    created = response.json()
    project_path = f"/api/projects/{created['project_id']}"
    owner = {"X-Project-Token": f"Bearer {created['owner_token']}"}
    assert client.get(project_path, headers=owner).status_code == 401
    assert client.get(project_path, headers=admin).status_code == 401
    assert client.get(project_path, headers={**judge, **owner}).status_code == 404
    assert client.get(project_path, headers={**admin, **owner}).json()["raw_request"] == "A portfolio website."
    with session_scope(db) as session:
        project = session.get(ProjectRecord, UUID(created["project_id"]))
        account = session.get(UserRecord, project.owner_account_id)
        assert account.username == credentials["admin"]["username"]
    assert client.post("/api/projects", headers=admin, json={"raw_request": ""}).status_code == 422
    delivery = client.post(project_path + "/delivery/slack", headers={**admin, **owner},
                           json={"confirm_send": False, "expected_project_version": 1, "idempotency_key": "confirmation"})
    assert delivery.status_code == 422
    monkeypatch.setenv("BRIEFREADY_LIVING_BRIEF_ENABLED", "true")
    proposal = client.post(project_path + "/change-proposals", headers={**admin, **owner, "Idempotency-Key": uuid4().hex},
                           json={"expected_project_version": 1, "raw_request": "Add a workshop calendar."})
    assert proposal.status_code == 201
    assert client.get(project_path + "/change-proposals", headers={**admin, **owner}).json()[0]["id"] == proposal.json()["id"]
    assert client.get(project_path + "/change-proposals", headers={**judge, **owner}).status_code == 404

    mock_grant = token_urlsafe()
    monkeypatch.setenv("BRIEFREADY_MANAGED_SPEECH_ENABLED", "true")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    monkeypatch.setenv("AZURE_SPEECH_KEY", token_urlsafe())
    monkeypatch.setattr(speech, "_issuance", deque())
    monkeypatch.setattr(speech.httpx, "post", lambda url, **kwargs:
                        httpx.Response(200, request=httpx.Request("POST", url), text=mock_grant))
    grant = client.post(project_path + "/speech/token", headers={**admin, **owner})
    assert grant.status_code == 200 and grant.json()["token"] == mock_grant
    monkeypatch.setattr(speech.httpx, "post", lambda *args, **kwargs: pytest.fail("Speech provider must not be called"))
    with session_scope(db) as session:
        account = session.scalar(select(UserRecord).where(UserRecord.username == credentials["admin"]["username"]))
        account.is_active = False
    assert client.get("/api/auth/me", headers=admin).status_code == 401
    assert client.post(project_path + "/speech/token", headers={**admin, **owner}).status_code == 401
    assert client.post("/api/auth/login", json=credentials["admin"]).status_code == 401


def test_legacy_projects_and_reviewed_shares_require_an_invited_account(invites):
    client, db, credentials, _ = invites
    admin = _bearer(_login(client, credentials["admin"]))
    judge = _bearer(_login(client, credentials["judge"]))
    credential = issue_owner_token()
    owner = {"X-Project-Token": f"Bearer {credential.plaintext}"}
    with session_scope(db) as session:
        project = create_project(session, credential.digest)
        project_id = project.id
        brief = BriefVersionRecord(project_id=project_id, version=1, source_project_version=1, incomplete=True,
            origin="generated", review_status="reviewed_draft", content_markdown="# Fictional approved scope")
        session.add(brief)
        session.flush()
        invite = create_share(session, project_id, brief.id, expected_project_version=1)
    path, share_header = f"/api/shares/{invite.row.id}", {"X-Share-Token": invite.token}
    assert client.get(path, headers=share_header).status_code == 401
    assert client.get(path, headers={**judge, **share_header}).status_code == 404
    assert client.get(f"/api/projects/{project_id}/status", headers={**admin, **owner}).status_code == 404
    with session_scope(db) as session:
        assign_legacy(session, project_id)
        assign_legacy(session, project_id)
        other = session.scalar(select(UserRecord.id).where(UserRecord.username == credentials["judge"]["username"]))
        private = create_project(session, credential.digest, owner_account_id=other)
        with pytest.raises(AccountMaintenanceError, match="different account"):
            assign_legacy(session, private.id)
    assert client.get(path, headers=judge).status_code == 404
    assert client.get(path, headers={**judge, **share_header}).json()["content_markdown"] == "# Fictional approved scope"
    assert client.get(f"/api/projects/{project_id}/status", headers={**judge, **owner}).status_code == 404
    assert client.get(f"/api/projects/{project_id}/status", headers={**admin, **owner}).status_code == 200


def test_public_demo_displays_only_its_own_credentials_and_stays_isolated(invites, monkeypatch):
    client, db, credentials, _ = invites
    monkeypatch.setenv("BRIEFREADY_DEMO_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_DEMO_USERNAME", credentials["judge"]["username"])
    monkeypatch.setenv("BRIEFREADY_DEMO_PASSWORD", credentials["judge"]["password"])
    assert client.get("/api/auth/demo").status_code == 404

    demo = {"username": f"demo-{uuid4().hex}", "password": token_urlsafe(24)}
    monkeypatch.setenv("BRIEFREADY_DEMO_USERNAME", demo["username"])
    monkeypatch.setenv("BRIEFREADY_DEMO_PASSWORD", demo["password"])
    with session_scope(db) as session:
        assert seed_accounts(session) == 1
        assert seed_accounts(session) == 0

    response = client.get("/api/auth/demo")
    assert response.status_code == 200
    assert response.json() == demo
    assert response.headers["cache-control"] == "no-store"
    payload = _login(client, demo)
    assert payload["account"]["role"] == "demo"
    demo_auth = _bearer(payload)
    created = client.post("/api/projects", headers=demo_auth, json={"raw_request": "A demo website."}).json()
    project = f"/api/projects/{created['project_id']}"
    owner = {"X-Project-Token": f"Bearer {created['owner_token']}"}
    assert client.get(project, headers={**demo_auth, **owner}).status_code == 200
    assert client.post(project + "/delivery/slack", headers={**demo_auth, **owner}, json={
        "confirm_send": True, "expected_project_version": 1, "idempotency_key": uuid4().hex,
    }).status_code == 403

    admin = _bearer(_login(client, credentials["admin"]))
    with session_scope(db) as session:
        account_id = session.scalar(select(UserRecord.id).where(UserRecord.username == credentials["admin"]["username"]))
        private = create_project(session, issue_owner_token().digest, owner_account_id=account_id)
        brief = BriefVersionRecord(project_id=private.id, version=1, source_project_version=1, incomplete=True,
            origin="generated", review_status="reviewed_draft", content_markdown="# Private scope")
        session.add(brief)
        session.flush()
        share = create_share(session, private.id, brief.id, expected_project_version=1)
    path = f"/api/shares/{share.row.id}"
    share_header = {"X-Share-Token": share.token}
    assert client.get(path, headers={**admin, **share_header}).status_code == 200
    assert client.get(path, headers={**demo_auth, **share_header}).status_code == 404

    monkeypatch.setenv("BRIEFREADY_DEMO_ENABLED", "false")
    assert client.get("/api/auth/demo").status_code == 404
    assert client.get("/api/auth/me", headers=demo_auth).status_code == 401
    assert client.post("/api/auth/login", json=demo).status_code == 401
    assert client.get("/api/auth/me", headers=admin).status_code == 200


def test_demo_refuses_to_publish_password_that_matches_a_private_account(invites, monkeypatch):
    client, db, credentials, _ = invites
    username = f"demo-{uuid4().hex}"
    password = credentials["admin"]["password"]
    monkeypatch.setenv("BRIEFREADY_DEMO_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_DEMO_USERNAME", username)
    monkeypatch.setenv("BRIEFREADY_DEMO_PASSWORD", password)
    with session_scope(db) as session:
        session.add(UserRecord(username=username, password_hash=PASSWORDS.hash(password), role="demo", is_active=True))
    assert client.get("/api/auth/demo").status_code == 404
