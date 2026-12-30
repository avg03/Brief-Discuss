from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import httpx
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row, tuple_row
from pydantic import BaseModel
import pytest
from sqlalchemy import create_engine, event, select, text

from briefready.api import auth, briefs, extraction, projects
from briefready.capability_classifier import DecisionsClassifier
from briefready.db import Base, session_scope
from briefready.input_screening import InputScreeningError
from briefready.main import create_app
from briefready.model_provider import AzureOpenAIProvider
from briefready.model_resilience import Circuits
from briefready.models import AnswerRecord, BriefVersionRecord, EvidenceRecord, ProjectRecord, RequirementRecord, SourceRecord, TrialBudgetRecord, now_utc
from briefready.public_trial import TrialScope, TrialSettings, TrialUnavailable, reserve_attempt, trial_scope, trial_settings
from briefready.repository import add_question, create_project
from briefready.security import issue_owner_token
from briefready.service import ProjectService
from briefready.trial_cleanup import purge_expired_trial_projects
from briefready.workflow import build_workflow

_screen_intake = projects.screen_input


class Probe(BaseModel):
    ok: bool


@pytest.fixture
def trial_db(tmp_path):
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    if url:
        # The trial owns a singleton counter. Give each test its own PostgreSQL schema.
        schema = f"trial_test_{uuid4().hex}"
        admin = create_engine(url)
        with admin.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        db = create_engine(url, connect_args={"options": f"-c search_path={schema}"})
        try:
            yield db
        finally:
            db.dispose()
            with admin.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            admin.dispose()
    else:
        db = create_engine(f"sqlite:///{(tmp_path / 'trial.db').as_posix()}")

        @event.listens_for(db, "connect")
        def enforce_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys = ON")

        try:
            yield db
        finally:
            db.dispose()


@pytest.fixture
def trial(monkeypatch, trial_db):
    db = trial_db
    Base.metadata.create_all(db)
    with session_scope(db) as session:
        session.add(TrialBudgetRecord(id=1, charged_nanos=0, blocked=False))
    for module in (auth, briefs, extraction, projects):
        monkeypatch.setattr(module, "engine", lambda: db)
    for name, value in {
        "PYTHON_DOTENV_DISABLED": "1", "DATABASE_URL": "", "PRIMARY_ENGINE": "adaptive",
        "BRIEFREADY_PUBLIC_TRIAL_ENABLED": "true", "BRIEFREADY_PUBLIC_TRIAL_BUDGET_USD": "1",
        "BRIEFREADY_PUBLIC_TRIAL_INPUT_USD_PER_MILLION": "1",
        "BRIEFREADY_PUBLIC_TRIAL_OUTPUT_USD_PER_MILLION": "5",
        "BRIEFREADY_PUBLIC_TRIAL_SCREENING_USD_PER_CALL": "0.001",
        "BRIEFREADY_PUBLIC_TRIAL_MAX_OUTPUT_TOKENS": "256", "BRIEFREADY_PUBLIC_TRIAL_ACTIVE_PROJECTS": "2",
        "API_PROVIDER": "azure", "AZURE_OPENAI_ENDPOINT": "https://trial.openai.azure.com",
        "AZURE_OPENAI_API_KEY": "fixture-key", "AZURE_OPENAI_LIGHT_DEPLOYMENT": "fixture-model",
        "AZURE_OPENAI_PRIMARY_DEPLOYMENT": "fixture-primary", "AZURE_OPENAI_EXTRACTION_ATTEMPTS": "1",
        "AZURE_OPENAI_EXTRACTION_FALLBACK_DEPLOYMENT": "fixture-fallback",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("briefready.model_provider.circuits", Circuits())
    monkeypatch.setattr(projects, "screen_input", lambda *args, **kwargs: None)
    with TestClient(create_app()) as client:
        yield client, db


def new_project(client, source):
    response = client.post("/api/projects", json={"raw_request": source})
    assert response.status_code == 201, response.text
    project = response.json()
    return project, {"X-Project-Token": f"Bearer {project['owner_token']}"}


def project_path(project):
    return f"/api/projects/{project['project_id']}"


def model_reply(content="{}"):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}})


def charged(db):
    with session_scope(db) as session:
        return session.get(TrialBudgetRecord, 1).charged_nanos


def test_guests_are_isolated_and_paid_side_channels_require_invites(trial):
    client, db = trial
    assert client.get("/api/auth/public-trial").json() == {"state": "open", "retention_hours": 24}
    first, owner_a = new_project(client, "First portfolio website")
    second, owner_b = new_project(client, "Second online shop")
    assert owner_a != owner_b
    assert client.get(project_path(first), headers=owner_a).json()["raw_request"] == "First portfolio website"
    assert client.get(project_path(second), headers=owner_b).json()["raw_request"] == "Second online shop"
    assert client.get(project_path(first), headers=owner_a).headers["cache-control"] == "private, no-store"
    assert client.get(project_path(first)).status_code == 401
    assert client.get(project_path(first), headers=owner_b).status_code == 404
    assert client.get(project_path(first), headers={**owner_a, "Authorization": "Basic broken"}).status_code == 401
    assert client.post("/api/projects", json={"raw_request": "Another project"}).json()["detail"]["code"] == "trial_capacity"
    with session_scope(db) as session:
        legacy_credential = issue_owner_token()
        legacy = create_project(session, legacy_credential.digest)
    assert client.get(project_path({"project_id": legacy.id}), headers={
        "X-Project-Token": f"Bearer {legacy_credential.plaintext}",
    }).status_code == 404
    for suffix in ("/speech/token", "/shares", "/delivery/slack"):
        assert client.post(project_path(first) + suffix, headers=owner_a, json={}).status_code == 401


def test_budget_reservation_and_exhaustion_through_guest_intake(trial, monkeypatch):
    client, db = trial
    first, owner = new_project(client, "Create a portfolio for a fiction writer.")
    pending, pending_owner = new_project(client, "Design a bookshop homepage.")
    attempts = []

    def post(_url, *, json, **_):
        attempts.append(json)
        assert json["max_completion_tokens"] == 256 and json["n"] == 1
        assert charged(db) > 200_000
        assert DecisionsClassifier.from_env(voice_intent=True) is None
        return model_reply()

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    response = client.post(project_path(first) + "/extract", headers=owner, json={"expected_project_version": 1})
    assert response.status_code == 200, response.text
    assert charged(db) == 200_000
    with session_scope(db) as session:
        session.add(BriefVersionRecord(project_id=UUID(first["project_id"]), version=1, source_project_version=2,
            incomplete=True, origin="generated", review_status="reviewed_draft", content_markdown="# Trial brief"))
        session.get(TrialBudgetRecord, 1).charged_nanos = trial_settings().budget_nanos

    assert client.get("/api/auth/public-trial").json()["state"] == "budget_exhausted"
    response = client.post(project_path(pending) + "/extract", headers=pending_owner, json={"expected_project_version": 1})
    assert response.status_code == 429 and response.json()["detail"]["code"] == "trial_budget_exhausted"
    assert len(attempts) == 1
    assert client.post("/api/projects", json={"raw_request": "New brief"}).status_code == 429
    assert "Trial brief" in client.get(project_path(first) + "/brief/text", headers=owner).text


def test_fallback_reserves_separately_and_ambiguous_usage_stays_charged(trial, monkeypatch):
    _, db = trial
    charges = []

    def post(_url, *, json, **_):
        charges.append((json["model"], charged(db)))
        if len(charges) == 1:
            raise httpx.ReadTimeout("Synthetic timeout")
        return model_reply('{"ok":true}')

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    token = trial_scope.set(TrialScope(db, now_utc() + timedelta(hours=1)))
    try:
        assert AzureOpenAIProvider().generate("Synthetic project", Probe).ok
    finally:
        trial_scope.reset(token)
    assert [deployment for deployment, _ in charges] == ["fixture-model", "fixture-fallback"]
    assert charges[1][1] > charges[0][1] > 0
    assert charged(db) == charges[0][1] + 200_000


def test_parallel_reservations_cannot_cross_the_global_cap(trial):
    _, db = trial
    settings = TrialSettings(1100, 1, 1, 10, 24, 2)
    scope = TrialScope(db, now_utc() + timedelta(hours=1))

    def attempt(_):
        try:
            return reserve_attempt(scope, settings, 66)
        except TrialUnavailable as exc:
            assert exc.code == "trial_budget_exhausted"
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        reservations = list(pool.map(attempt, range(8)))
    assert sum(reservation is not None for reservation in reservations) == 1
    assert charged(db) == settings.budget_nanos


def test_parallel_admission_respects_the_project_limit_on_postgres(trial):
    client, db = trial
    if db.dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL project admission locking")

    def attempt(_):
        return client.post("/api/projects", json={"raw_request": "Fictional portfolio"}).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sorted(pool.map(attempt, range(6))) == [201, 201, 429, 429, 429, 429]


def test_expired_trial_data_is_deleted_without_resetting_spend(trial):
    client, db = trial
    expired, owner = new_project(client, "Fictional shop")
    current, current_owner = new_project(client, "Fictional website")
    expired_id = UUID(expired["project_id"])
    with session_scope(db) as session:
        session.get(ProjectRecord, expired_id).trial_expires_at = now_utc() - timedelta(seconds=1)
        session.get(TrialBudgetRecord, 1).charged_nanos = 123
        legacy = create_project(session, issue_owner_token().digest)
        requirement = RequirementRecord(project_id=expired_id, text="Fictional shop", status="confirmed", origin="extracted")
        session.add(requirement)
        session.flush()
        evidence = EvidenceRecord(requirement_id=requirement.id, requirement_version=1, source_id=UUID(expired["source_id"]),
                                  start_offset=0, end_offset=14, quote="Fictional shop")
        session.add(evidence)
        session.flush()
    assert client.get(project_path(expired), headers=owner).status_code == 404
    assert purge_expired_trial_projects(db) == 1
    assert purge_expired_trial_projects(db) == 0
    assert client.get(project_path(current), headers=current_owner).status_code == 200
    with session_scope(db) as session:
        assert session.get(EvidenceRecord, evidence.id) is None
        assert session.get(RequirementRecord, requirement.id) is None
        assert session.get(SourceRecord, UUID(expired["source_id"])) is None
        assert session.get(ProjectRecord, legacy.id) is not None
    assert charged(db) == 123


def test_postgres_cleanup_removes_only_expired_checkpoint_threads(trial):
    client, db = trial
    if db.dialect.name != "postgresql":
        pytest.skip("Requires an isolated PostgreSQL checkpointer")

    expired, _ = new_project(client, "Fictional shop")
    current, _ = new_project(client, "Fictional website")
    project_ids = [UUID(project["project_id"]) for project in (expired, current)]
    with session_scope(db) as session:
        for project_id in project_ids:
            add_question(session, project_id, "Goal", "What should the project do?")

    connection = db.raw_connection()
    driver = connection.driver_connection
    try:
        driver.autocommit = True
        driver.row_factory = dict_row
        saver = PostgresSaver(driver)
        saver.setup()
        graph = build_workflow(saver)
        for project_id in project_ids:
            ProjectService(db, graph).ensure_workflow_started(project_id)
        expired_config, current_config = [{"configurable": {"thread_id": str(project_id)}} for project_id in project_ids]
        assert saver.get_tuple(expired_config) is not None
        assert saver.get_tuple(current_config) is not None
        with session_scope(db) as session:
            session.get(ProjectRecord, project_ids[0]).trial_expires_at = now_utc() - timedelta(seconds=1)
        assert purge_expired_trial_projects(db) == 1
        assert saver.get_tuple(expired_config) is None
        assert saver.get_tuple(current_config) is not None
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            count = driver.execute(f"SELECT count(*) FROM {table} WHERE thread_id = %s", (str(project_ids[0]),)).fetchone()
            assert count["count"] == 0
    finally:
        driver.row_factory = tuple_row
        driver.autocommit = False
        connection.close()


def test_trial_fails_closed_when_prices_or_counter_are_missing(trial, monkeypatch):
    client, db = trial
    monkeypatch.setenv("BRIEFREADY_PUBLIC_TRIAL_INPUT_USD_PER_MILLION", "invalid")
    assert client.get("/api/auth/public-trial").json()["state"] == "unavailable"
    assert client.post("/api/projects", json={"raw_request": "New brief"}).status_code == 503
    monkeypatch.setenv("BRIEFREADY_PUBLIC_TRIAL_INPUT_USD_PER_MILLION", "1")
    with session_scope(db) as session:
        session.delete(session.get(TrialBudgetRecord, 1))
    assert client.get("/api/auth/public-trial").json()["state"] == "unavailable"
    assert client.post("/api/projects", json={"raw_request": "New brief"}).status_code == 503


@pytest.mark.parametrize(("choice", "confidence", "status", "code"), [
    ("no", .95, 201, None), ("yes", .95, 422, "input_blocked"),
    ("review", .95, 422, "input_needs_review"), ("no", .5, 422, "input_needs_review"),
    ("timeout", .0, 503, "input_screening_unavailable"),
])
def test_public_screening_is_charged_before_classification(trial, monkeypatch, choice, confidence, status, code):
    client, db = trial
    monkeypatch.setattr(projects, "screen_input", _screen_intake)
    monkeypatch.setenv("MICROSOFT_DECISIONS_ENDPOINT", "https://screen.test")
    monkeypatch.setenv("MICROSOFT_DECISIONS_DEPLOYMENT", "screening-test")
    monkeypatch.setenv("MICROSOFT_DECISIONS_API_KEY", "fixture")
    monkeypatch.setattr("briefready.capability_classifier.circuits", Circuits())
    calls = []

    class Foundry:
        def __init__(self, **_): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass

        def post(self, url, *, json, **_):
            assert charged(db) == 1_000_000
            assert url == "https://screen.test/providers/microsoft/v1/systemone"
            calls.append(json)
            if choice == "timeout":
                raise httpx.ReadTimeout("fixture timeout")
            probabilities = {label: confidence if label == choice else (1 - confidence) / 2
                             for label in ("yes", "no", "review")}
            return httpx.Response(200, request=httpx.Request("POST", url), json={"answers": {
                key: {"type": "choice", "choice": choice, "probabilities": probabilities} for key in json["questions"]
            }})

    monkeypatch.setattr("briefready.capability_classifier.httpx.Client", Foundry)
    response = client.post("/api/projects", json={"raw_request": "Reviewed portfolio request",
                                                  "recognized_text": "Raw portfolio request"})
    assert response.status_code == status, response.text
    assert len(calls) == 1 and len(calls[0]["questions"]) == 2
    assert "Reviewed portfolio request" in calls[0]["state"].values()
    assert charged(db) == 1_000_000
    with session_scope(db) as session:
        assert len(session.query(ProjectRecord).all()) == (1 if status == 201 else 0)
    if code:
        assert response.json()["detail"]["code"] == code
        assert "Reviewed portfolio request" not in response.text
    with session_scope(db) as session:
        session.get(TrialBudgetRecord, 1).charged_nanos = trial_settings().budget_nanos
    assert client.post("/api/projects", json={"raw_request": "Next project"}).status_code == 429
    assert len(calls) == 1


def test_blocked_answer_never_reserves_a_workflow_answer(trial, monkeypatch):
    client, db = trial
    project, owner = new_project(client, "Fictional bakery website")
    with session_scope(db) as session:
        question = add_question(session, UUID(project["project_id"]), "Goal", "What should the homepage do?")

    def block(prompt, raw, recognized):
        assert prompt == "What should the homepage do?"
        assert (raw, recognized) == ("Reviewed answer", "Raw transcript")
        assert trial_scope.get() is not None
        raise InputScreeningError("input_blocked", "Please rephrase.")

    monkeypatch.setattr(projects, "screen_input", block)
    response = client.post(project_path(project) + f"/questions/{question.id}/answers",
                           headers={**owner, "Idempotency-Key": "fixture-answer"}, json={
                               "expected_project_version": 1, "raw_text": "Reviewed answer",
                               "voice": {"session_id": str(uuid4()), "recognized_text": "Raw transcript"},
                           })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "input_blocked"
    with session_scope(db) as session:
        assert session.scalar(select(AnswerRecord.id)) is None
