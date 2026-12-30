import json
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from briefready.api.projects import CreateProjectRequest, SubmitAnswerRequest
from briefready.conversation import TurnInput
from briefready.main import create_app


def test_multilingual_input_is_preserved():
    value = "\tCrème • दुकान • متجر 👩🏽‍💻\r\n"
    data = CreateProjectRequest(raw_request=value, recognized_text=value)
    assert data.raw_request == data.recognized_text == value


@pytest.mark.parametrize("value", ["\x00", "Draft\x1b", "A\x85B", " \n\t", 17, "example\ud800", "x" * 30001])
def test_invalid_intake_input_is_rejected(value):
    with pytest.raises(ValidationError):
        CreateProjectRequest(raw_request=value)


def test_original_transcript_and_conversation_limits_are_validated():
    with pytest.raises(ValidationError, match="recognized_text"):
        SubmitAnswerRequest(raw_text="Ready", expected_project_version=1,
                            voice={"recognized_text": "Hidden\x00text", "session_id": uuid4()})
    with pytest.raises(ValidationError, match="original_text"):
        TurnInput(client_turn_id=uuid4(), expected_project_version=1,
                  reviewed_text="Ready", original_text="Hidden\x1btext")
    with pytest.raises(ValidationError, match="at most 3000"):
        TurnInput(client_turn_id=uuid4(), expected_project_version=1, reviewed_text="a" * 3001)


def test_api_does_not_echo_invalid_text(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_PUBLIC_TRIAL_ENABLED", "true")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("DATABASE_URL", "")
    with TestClient(create_app()) as client:
        response = client.post("/api/projects", content=json.dumps({"raw_request": "private sample\ud800"}),
                               headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "client_text_encoding"
    assert "private sample" not in response.text
