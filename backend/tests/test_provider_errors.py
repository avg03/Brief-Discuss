from types import SimpleNamespace
from uuid import uuid4
import json

import httpx
import httpx2
import pytest
from fastapi import HTTPException
from google.genai.errors import ClientError
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from briefready.api.extraction import ExtractRequest, extract_project
from briefready.db import Base
from briefready.errors import ModelConfigurationError, ModelOutputError, ModelUnavailableError
from briefready.extraction import ExtractionProposal
from briefready.model_provider import GeminiProvider, GroqProvider, model_provider_from_env, output_schema, post_primary_provider
from briefready.primary_nlu import interpret_primary
from briefready.models import EvidenceRecord, RequirementRecord
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.security import issue_owner_token


class Probe(BaseModel):
    ok: bool


def test_legacy_stage_override_cannot_route_to_gemini(monkeypatch, azure_settings):
    monkeypatch.setenv("POST_PRIMARY_SECONDARY_ROUTE", "flash_lite")
    provider = post_primary_provider("secondary", request_timeout=3)
    assert provider.name == "Azure OpenAI"
    assert provider.request_timeout.read == 3 and provider.max_attempts == 1


@pytest.mark.parametrize("provider_name", ["google", "groq"])
def test_runtime_rejects_non_azure_provider(monkeypatch, provider_name):
    monkeypatch.setenv("API_PROVIDER", provider_name)
    with pytest.raises(ModelConfigurationError, match="API_PROVIDER=azure"):
        model_provider_from_env()


@pytest.fixture
def azure_settings(monkeypatch):
    from briefready.model_resilience import Circuits

    monkeypatch.setattr("briefready.model_provider.circuits", Circuits())
    monkeypatch.setenv("API_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-fixture-key")
    monkeypatch.setenv("AZURE_OPENAI_LIGHT_DEPLOYMENT", "fast-review")
    monkeypatch.setenv("AZURE_OPENAI_REASONING_DEPLOYMENT", "deep-review")


def test_role_fallback_respects_retry_after_budget_and_circuit_scope(monkeypatch, azure_settings):
    monkeypatch.setenv("AZURE_OPENAI_SYNTHESIS_FALLBACK_DEPLOYMENT", "synthesis-reserve")
    monkeypatch.setenv("BRIEFREADY_MODEL_CIRCUIT_THRESHOLD", "1")
    calls = []

    def post(url, **kwargs):
        deployment = kwargs["json"]["model"]
        calls.append(deployment)
        if deployment == "deep-review":
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    provider = post_primary_provider("synthesis")
    assert provider.generate("Fictional draft", Probe, reasoning=True).ok
    assert provider.generate("Fictional draft", Probe, reasoning=True).ok
    with pytest.raises(ModelUnavailableError) as caught:
        post_primary_provider("verification").generate("Fictional audit", Probe, reasoning=True)
    assert caught.value.code == "circuit_open"
    assert calls == ["deep-review", "synthesis-reserve", "synthesis-reserve"]


def test_circuit_allows_one_recovery_probe_then_closes(monkeypatch):
    from briefready.model_resilience import Circuits

    current_time = 100.
    monkeypatch.setenv("BRIEFREADY_MODEL_CIRCUIT_THRESHOLD", "1")
    monkeypatch.setenv("BRIEFREADY_MODEL_CIRCUIT_COOLDOWN_SECONDS", "2")
    monkeypatch.setattr("briefready.model_resilience.monotonic", lambda: current_time)
    circuit = Circuits()
    key = ("resource", "deployment")
    assert circuit.allow(key)
    assert circuit.record(key, failed=True) == "circuit_opened"
    assert not circuit.allow(key)
    current_time += 2
    assert circuit.allow(key)
    assert not circuit.allow(key)
    assert circuit.record(key, failed=False) == "circuit_recovered"
    assert circuit.allow(key)


@pytest.mark.parametrize("status", [401, 503])
def test_azure_failure_classification_and_bounded_fallback(monkeypatch, azure_settings, status):
    monkeypatch.setenv("AZURE_OPENAI_VERIFICATION_FALLBACK_DEPLOYMENT", "verification-reserve")
    calls = []

    def post(url, **kwargs):
        calls.append(kwargs["json"]["model"])
        return httpx.Response(status)

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    with pytest.raises(ModelUnavailableError) as caught:
        post_primary_provider("verification").generate("Fictional audit", Probe, reasoning=True)
    if status == 401:
        assert caught.value.failure.code == "authentication_failed" and calls == ["deep-review"]
    else:
        assert caught.value.failure.code == "provider_unavailable" and calls == ["deep-review", "verification-reserve"]


@pytest.mark.parametrize("endpoint_suffix", ["", "/openai/v1/"])
def test_azure_routes_deployments_and_reports_usage(monkeypatch, azure_settings, endpoint_suffix):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", f"https://example.openai.azure.com{endpoint_suffix}")
    requests = []

    def post(url, **kwargs):
        requests.append(kwargs["json"]["model"])
        assert url == "https://example.openai.azure.com/openai/v1/chat/completions"
        assert kwargs["headers"] == {"api-key": "azure-fixture-key"}
        assert kwargs["json"]["response_format"] == {"type": "json_object"}
        assert "temperature" not in kwargs["json"]
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}],
                                         "usage": {"total_tokens": 12}})

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    provider = model_provider_from_env()
    assert provider.generate("Fictional prompt", Probe).ok
    assert provider.generate("Fictional prompt", Probe, reasoning=True).ok
    assert provider.last_token_usage == 12
    assert requests == ["fast-review", "deep-review"]


def test_azure_short_answer_timeout_and_redaction(monkeypatch, azure_settings):
    monkeypatch.setenv("AZURE_OPENAI_REASONING_DEPLOYMENT", "")
    monkeypatch.setenv("BRIEFREADY_MODEL_DEBUG", "true")
    timeouts = []

    def post(_url, **kwargs):
        timeouts.append(kwargs["timeout"])
        assert kwargs["json"]["model"] == "fast-review"
        return httpx.Response(429, json={"error": {"code": "RateLimitExceeded",
                                                   "message": "Limit exceeded for azure-fixture-key"}})

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    with pytest.raises(ModelUnavailableError) as exc:
        model_provider_from_env(request_timeout=3.0).generate("Fictional answer", Probe, reasoning=True)
    assert exc.value.diagnostic == "Azure OpenAI API HTTP 429 (RateLimitExceeded): Limit exceeded for [redacted]"
    assert len(timeouts) == 1 and timeouts[0].connect == timeouts[0].read == 3.0


def test_azure_read_timeout_logs_one_attempt_without_request_content(monkeypatch, azure_settings, caplog):
    calls = []

    def post(url, **kwargs):
        calls.append(httpx.Request("POST", url, json=kwargs["json"]))
        assert kwargs["timeout"].connect == 5.0 and kwargs["timeout"].read == 25.0
        raise httpx.ReadTimeout("fixture read deadline")

    caplog.set_level("INFO", logger="uvicorn.error.workflow")
    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    with pytest.raises(ModelUnavailableError) as error:
        model_provider_from_env().generate("Private fixture ₹500", Probe, reasoning=True)
    assert error.value.code == "ReadTimeout" and len(calls) == 1
    assert f"payload_bytes={len(calls[0].content)}" in caplog.text
    assert "outcome=ReadTimeout" in caplog.text and "deployment=deep-review" in caplog.text
    assert "Private fixture" not in caplog.text and "azure-fixture-key" not in caplog.text


def test_secondary_timeout_preserves_explicit_directives_without_resolving_a_parent(monkeypatch):
    from briefready.answer_extraction import enrich_answer
    from briefready.answer_facts import answered_by_facts

    def unavailable(*args, **kwargs):
        raise ModelUnavailableError("fixture could not read", code="ReadTimeout")

    monkeypatch.setattr("briefready.model_provider.post_primary_provider", unavailable)
    raw = "The website should be restored within four hours. The routing details remain open. Maybe notify the office manager."
    direct, pending, ambiguous = enrich_answer(raw)
    assert direct.literal_only and not direct.uncertain
    assert raw[direct.start:direct.end] == direct.text
    assert pending.review_pending and ambiguous.uncertain and not ambiguous.review_pending
    assert not answered_by_facts([direct, pending, ambiguous])
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    with Session(db) as session, session.begin():
        project = create_project(session, "fixture-owner")
        question = add_question(session, project.id, "Site recovery", "How should site recovery work?",
                                phase="secondary", rule_id="backup_recovery")
        saved = submit_answer(session, project.id, question.id, raw, "fixture-answer",
                              expected_project_version=project.version, reviewed_facts=[direct, pending, ambiguous])
        rows = {row.text: row for row in session.scalars(select(RequirementRecord))}
        assert rows[direct.text].status == "confirmed"
        assert rows[pending.text].decision_coverage["review_pending"]
        assert not rows[ambiguous.text].decision_coverage["review_pending"]
        assert question.state == "deferred"
        assert saved.answer.raw_text == raw


@pytest.mark.parametrize("azure_status", [200, 429, 503])
def test_adaptive_nlu_only_calls_azure_once(monkeypatch, azure_settings, azure_status):
    monkeypatch.setenv("AZURE_OPENAI_PRIMARY_DEPLOYMENT", "gpt-6-luna")
    calls = []
    raw = "Customers should pay with UPI."

    def post(_url, **kwargs):
        calls.append(kwargs["json"]["model"])
        payload = kwargs["json"]
        assert payload["reasoning_effort"] == "none"
        schema = payload["response_format"]["json_schema"]
        assert schema["strict"] and not schema["schema"]["additionalProperties"]
        assert raw in payload["messages"][1]["content"]
        assert kwargs["timeout"].connect == 5.0 and kwargs["timeout"].read == 25.0
        if azure_status != 200:
            return httpx.Response(azure_status, json={"error": {"message": "Azure unavailable"}})
        response = {"slot_updates": [{"slot_id": "payment_preferences", "value": ["UPI"], "evidence": "UPI"}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(response)}}]})

    monkeypatch.setattr("briefready.model_provider.genai.Client", lambda **kwargs: pytest.fail("Gemini was used"))
    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    if azure_status != 200:
        with pytest.raises(ModelUnavailableError):
            interpret_primary(raw, project_id=uuid4())
    else:
        assert interpret_primary(raw, project_id=uuid4()).slot_updates[0].evidence == "UPI"
    assert calls == ["gpt-6-luna"]


def test_primary_compilation_uses_azure_reasoning_deployment(azure_settings):
    from briefready.primary_nlu import primary_provider

    provider = primary_provider(compilation=True)
    assert provider.name == "Azure OpenAI"
    assert provider.light_model == provider.reasoning_model == "deep-review"
    assert provider.request_timeout.read == 45.0 and provider.max_attempts == 1


def test_azure_retries_rejected_json_mode_with_local_validation(monkeypatch, azure_settings):
    requests = []

    def post(_url, **kwargs):
        requests.append(kwargs["json"])
        if len(requests) == 1:
            return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"wrong":true}'}}]})

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    with pytest.raises(ModelOutputError):
        model_provider_from_env().generate("Fictional prompt", Probe)
    assert requests[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in requests[1]
    assert "JSON" in requests[1]["messages"][0]["content"]


def test_azure_rejects_malformed_endpoint(monkeypatch, azure_settings):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com/openai/v1?api-version=preview")
    with pytest.raises(ModelConfigurationError, match="AZURE_OPENAI_ENDPOINT"):
        model_provider_from_env()


def test_azure_extracts_and_persists_evidence(monkeypatch, azure_settings):
    from sqlalchemy import select

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr("briefready.api.extraction.engine", lambda: engine)
    owner = issue_owner_token()
    source = "Customers can book an appointment online."
    with Session(engine) as session, session.begin():
        project = create_project(session, owner.digest)
        project_id = project.id
        add_source(session, project_id, source)

    replies = {
        "fast-review": {"items": [{"text": source, "status": "confirmed", "quote": source}]},
        "deep-review": {"verdicts": [{"item_index": 0, "outcome": "supported", "reason": "Explicit.",
                                     "resolved_decision_ids": ["budget", "unknown_id"]}]},
    }

    attempts = []

    def post(_url, **kwargs):
        deployment = kwargs["json"]["model"]
        attempts.append(deployment)
        if len(attempts) == 1:
            invalid = {"items": [{"text": source, "quote": source, "status": "confirmed",
                                  "value": {"private": "private client detail"}}]}
            content = json.dumps(invalid)
        else:
            if len(attempts) == 2:
                instruction = kwargs["json"]["messages"][0]["content"]
                assert "items.0.value: string_type" in instruction
                assert "private client detail" not in instruction
            content = json.dumps(replies.pop(deployment))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    result = extract_project(project_id, ExtractRequest(expected_project_version=1), f"Bearer {owner.plaintext}")
    assert result.version == 2 and not replies
    assert attempts == ["fast-review", "fast-review", "deep-review"]
    with Session(engine) as session:
        requirement = session.get(RequirementRecord, result.requirement_ids[0])
        evidence = session.scalar(select(EvidenceRecord).where(EvidenceRecord.requirement_id == requirement.id))
        assert requirement.status == "confirmed" and evidence.quote == source
        assert requirement.decision_coverage["links"] == {}


def test_azure_does_not_accept_truncated_json(monkeypatch, azure_settings):
    attempts = []

    def post(_url, **kwargs):
        attempts.append(kwargs["json"])
        return httpx.Response(200, json={"choices": [{"finish_reason": "length",
                                                     "message": {"content": '{"ok":true}'}}]})

    monkeypatch.setattr("briefready.model_provider.httpx.post", post)
    with pytest.raises(ModelOutputError, match="truncated the Probe response"):
        model_provider_from_env().generate("Fictional prompt", Probe)
    assert len(attempts) == 2
    assert "previous response was cut off" in attempts[1]["messages"][0]["content"]


@pytest.mark.parametrize("testing", [False, True])
def test_extraction_redacts_upstream_details_even_with_model_debug(monkeypatch, testing):
    monkeypatch.setenv("BRIEFREADY_MODEL_DEBUG", "true" if testing else "false")
    monkeypatch.setattr("briefready.model_provider.time.sleep", lambda _: None)
    provider = GroqProvider(api_key="local-test-key", light_model="test", reasoning_model="test")
    attempts = []

    def request(*_args, **_kwargs):
        attempts.append(1)
        return httpx.Response(429, json={"error": {
            "type": "rate_limit_error", "message": "Rate limit reached for test. Key local-test-key.",
            "failed_generation": "private upstream response content",
        }})

    monkeypatch.setattr("briefready.model_provider.httpx.post", request)
    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", lambda: provider)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr("briefready.api.extraction.engine", lambda: engine)
    token = issue_owner_token()
    with Session(engine) as session, session.begin():
        project = create_project(session, token.digest)
        add_source(session, project.id, "A site for a fictional client.")
        project_id = project.id

    with pytest.raises(HTTPException) as response:
        extract_project(project_id, ExtractRequest(expected_project_version=1), f"Bearer {token.plaintext}")
    assert response.value.status_code == 503 and len(attempts) == 2
    assert response.value.detail == {
        "code": "rate_limited",
        "message": "AI review is temporarily unavailable. Your original request is saved. Try again to continue.",
    }


def test_gemini_keeps_provider_status_and_omits_echoed_prompt(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_MODEL_DEBUG", "true")
    prompt = "Fictional private prompt."

    def generate_content(**_kwargs):
        raise ClientError(403, {"error": {
            "status": "PERMISSION_DENIED", "message": f"Access denied. {prompt}",
        }})

    monkeypatch.setattr("briefready.model_provider.genai.Client",
                        lambda **_kwargs: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    provider = GeminiProvider(api_key="local-test-key", light_model="test", reasoning_model="test")
    with pytest.raises(ModelUnavailableError) as error:
        provider.generate(prompt, Probe)
    assert error.value.diagnostic == "Gemini API HTTP 403 (PERMISSION_DENIED): Access denied. [request omitted]"


def test_non_json_gateway_body_is_not_exposed(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_MODEL_DEBUG", "true")
    monkeypatch.setattr("briefready.model_provider.time.sleep", lambda _: None)
    monkeypatch.setattr("briefready.model_provider.httpx.post",
                        lambda *_args, **_kwargs: httpx.Response(502, text="internal gateway details"))
    provider = GroqProvider(api_key="local-test-key", light_model="test", reasoning_model="test")
    with pytest.raises(ModelUnavailableError) as error:
        provider.generate("Fictional prompt", Probe)
    assert error.value.diagnostic == "Groq API HTTP 502"


def test_gemini_transport_error_uses_the_sdk_exception(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_MODEL_DEBUG", "true")
    monkeypatch.setattr("briefready.model_provider.time.sleep", lambda _: None)

    def generate_content(**_kwargs):
        raise httpx2.ConnectError("getaddrinfo failed")

    monkeypatch.setattr("briefready.model_provider.genai.Client",
                        lambda **_kwargs: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    provider = GeminiProvider(api_key="local-test-key", light_model="test", reasoning_model="test")
    with pytest.raises(ModelUnavailableError) as error:
        provider.generate("Fictional prompt", Probe)
    assert error.value.diagnostic == "Gemini API (ConnectError): getaddrinfo failed"


def test_gemini_optional_answer_timeout_does_not_retry(monkeypatch):
    calls = []

    def generate_content(**kwargs):
        calls.append(kwargs)
        raise httpx2.ReadTimeout("fixture timeout")

    def client(**kwargs):
        assert kwargs["http_options"].timeout == 3000
        assert kwargs["http_options"].retry_options.attempts == 1
        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    monkeypatch.setattr("briefready.model_provider.genai.Client", client)
    provider = GeminiProvider(api_key="local-test-key", light_model="test",
                              reasoning_model="test", request_timeout=3.0)
    with pytest.raises(ModelUnavailableError):
        provider.generate("Fictional answer", Probe)
    assert len(calls) == 1


def test_groq_optional_answer_timeout_does_not_retry(monkeypatch):
    calls = []

    def request(*_args, **kwargs):
        calls.append(kwargs["timeout"])
        raise httpx.ReadTimeout("fixture timeout")

    monkeypatch.setattr("briefready.model_provider.httpx.post", request)
    provider = GroqProvider(api_key="local-test-key", light_model="test",
                            reasoning_model="test", request_timeout=3.0)
    with pytest.raises(ModelUnavailableError):
        provider.generate("Fictional answer", Probe)
    assert calls == [3.0]


def test_provider_projection_reduces_extraction_decoder_constraints():
    shape = output_schema(ExtractionProposal.model_json_schema())
    assert shape["properties"]["items"] == {"type": "array", "items": {"$ref": "#/$defs/ProposedItem"}}
    item = shape["$defs"]["ProposedItem"]
    assert item["required"] == ["text", "status"]
    assert item["properties"]["text"] == {"type": "string"}
    assert item["properties"]["start"]["anyOf"] == [{"type": "integer"}, {"type": "null"}]


def test_gemini_retries_schema_complexity_in_json_mode(monkeypatch):
    calls = []

    def generate_content(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise ClientError(400, {"error": {"message": "The specified schema has too many states for serving."}})
        return SimpleNamespace(usage_metadata=None, parsed=None, text='{"ok":true}')

    monkeypatch.setattr("briefready.model_provider.genai.Client",
                        lambda **_kwargs: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    provider = GeminiProvider(api_key="local-test-key", light_model="test", reasoning_model="test")
    assert provider.generate("Fictional source", Probe).ok
    assert calls[0]["config"].response_json_schema["properties"] == {"ok": {"type": "boolean"}}
    assert calls[1]["config"].response_json_schema is None
    assert calls[1]["config"].response_mime_type == "application/json"
    assert calls[1]["contents"].endswith("Fictional source")


@pytest.mark.parametrize("value", [3, 9])
def test_groq_json_retry_keeps_local_validation(monkeypatch, value):
    class BoundedResult(BaseModel):
        count: int = Field(le=3)

    calls = []

    def request(*_args, **kwargs):
        calls.append(kwargs["json"])
        if len(calls) == 1:
            return httpx.Response(400, json={"error": {
                "code": "json_validate_failed", "failed_generation": "private invalid response",
            }})
        content = '```json\n{"count":' + str(value) + '}\n```'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr("briefready.model_provider.httpx.post", request)
    provider = GroqProvider(api_key="local-test-key", light_model="openai/gpt-oss-20b", reasoning_model="test")
    if value == 3:
        assert provider.generate("Fictional source", BoundedResult).count == 3
    else:
        with pytest.raises(ModelOutputError):
            provider.generate("Fictional source", BoundedResult)
    assert [call["response_format"]["type"] for call in calls] == ["json_schema", "text"]
    native_schema = calls[0]["response_format"]["json_schema"]
    assert native_schema["strict"] and native_schema["schema"]["additionalProperties"] is False
    assert calls[0]["include_reasoning"] is False
    assert "private invalid response" not in str(calls[1]["messages"])


def test_groq_retries_a_successful_response_with_invalid_shape(monkeypatch):
    replies = iter(['{"wrong":true}', '{"ok":true}'])
    calls = []

    def request(*_args, **kwargs):
        calls.append(kwargs["json"])
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

    monkeypatch.setattr("briefready.model_provider.httpx.post", request)
    provider = GroqProvider(api_key="local-test-key", light_model="test", reasoning_model="test")
    assert provider.generate("Fictional source", Probe).ok
    assert [payload["response_format"]["type"] for payload in calls] == ["json_object", "json_object"]
    assert calls[0]["messages"][1] == calls[1]["messages"][1]
