from collections import deque
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from briefready.api import speech
from briefready.db import Base, session_scope
from briefready.repository import create_project
from briefready.security import hash_token


@pytest.fixture
def speech_route(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with session_scope(engine) as session:
        project = create_project(session, hash_token("test-owner"))
        other = create_project(session, hash_token("other-owner"))
    monkeypatch.setattr(speech, "engine", lambda: engine)
    monkeypatch.setattr(speech, "_issuance", deque())
    monkeypatch.setenv("BRIEFREADY_MANAGED_SPEECH_ENABLED", "true")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    monkeypatch.setenv("AZURE_SPEECH_KEY", "test-resource-key")
    api = FastAPI()
    api.include_router(speech.router)
    with TestClient(api) as client:
        yield client, project.id, other.id
    engine.dispose()


def test_speech_token_never_calls_azure_when_disabled_or_before_owner_check(monkeypatch, speech_route):
    client, project, _ = speech_route
    path = f"/api/projects/{project}/speech/token"
    headers = {"X-Project-Token": "Bearer test-owner"}

    def unexpected(*args, **kwargs):
        pytest.fail("Unauthenticated or disabled speech must not call Azure")

    monkeypatch.setattr(speech.httpx, "post", unexpected)
    monkeypatch.setenv("BRIEFREADY_MANAGED_SPEECH_ENABLED", "false")
    assert client.post(path, headers=headers).status_code == 404
    monkeypatch.delenv("BRIEFREADY_MANAGED_SPEECH_ENABLED")
    assert client.post(path).status_code == 401
    assert client.post(path, headers={"X-Project-Token": "Bearer other-owner"}).status_code == 404
    assert client.post(f"/api/projects/{uuid4()}/speech/token", headers=headers).status_code == 404


def test_speech_token_is_enabled_by_default_and_bounds_issuance(monkeypatch, speech_route):
    client, project, other = speech_route
    clock = [10.0]
    calls = []
    monkeypatch.delenv("BRIEFREADY_MANAGED_SPEECH_ENABLED")
    monkeypatch.setattr(speech, "monotonic", lambda: clock[0])
    monkeypatch.setattr(speech, "_project_limit", 2)
    monkeypatch.setattr(speech, "_process_limit", 3)

    def issue(url, *, headers, timeout):
        assert url == "https://centralindia.api.cognitive.microsoft.com/sts/v1.0/issueToken"
        assert headers == {"Ocp-Apim-Subscription-Key": "test-resource-key"}
        assert timeout == 3.0
        calls.append(url)
        return httpx.Response(200, text="token.fixture", request=httpx.Request("POST", url))

    monkeypatch.setattr(speech.httpx, "post", issue)
    path = f"/api/projects/{project}/speech/token"
    headers = {"X-Project-Token": "Bearer test-owner"}
    response = client.post(path, headers=headers)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"token": "token.fixture", "region": "centralindia", "reuse_for_seconds": 480}
    assert "test-resource-key" not in response.text
    assert client.post(path, headers=headers).status_code == 200
    limited = client.post(path, headers=headers)
    assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
    other_path = f"/api/projects/{other}/speech/token"
    other_headers = {"X-Project-Token": "Bearer other-owner"}
    assert client.post(other_path, headers=other_headers).status_code == 200
    assert client.post(other_path, headers=other_headers).status_code == 429
    assert len(calls) == 3
    clock[0] += 60
    assert client.post(path, headers=headers).status_code == 200
    assert len(calls) == 4


@pytest.mark.parametrize("failure", ["bad_region", "bad_token", "provider_error", "timeout"])
def test_speech_token_failure_has_safe_fallback_message(monkeypatch, speech_route, failure):
    client, project, _ = speech_route
    calls = []
    if failure == "bad_region":
        monkeypatch.setenv("AZURE_SPEECH_REGION", "invalid.example/path")

    def issue(url, **kwargs):
        calls.append(url)
        if failure == "timeout":
            raise httpx.ReadTimeout("Private upstream details")
        return httpx.Response(503 if failure == "provider_error" else 200, text="Private upstream details",
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(speech.httpx, "post", issue)
    response = client.post(f"/api/projects/{project}/speech/token", headers={"X-Project-Token": "Bearer test-owner"})
    assert response.status_code == 503
    assert "test-resource-key" not in response.text and "Private upstream details" not in response.text
    assert len(calls) == (0 if failure == "bad_region" else 1)
