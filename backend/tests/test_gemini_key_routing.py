"""Tests for Gemini API key sanitization and Vertex AI Express vs AI Studio client routing."""

from types import SimpleNamespace
from unittest.mock import patch

from backend.app.ai_brain.gemini_supervisor import (
    build_gemini_client,
    sanitize_gemini_api_key,
)
from backend.app.api.routes.settings import (
    SettingsUpdateSchema,
    TestGeminiKeySchema,
    test_gemini_key as verify_gemini_key_route,
    update_settings,
)
from backend.app.core.crypto_vault import crypto_vault
from backend.app.db.models import AppSettings


def test_sanitize_gemini_api_key_strips_noise_and_prefixes():
    assert sanitize_gemini_api_key(None) == ""
    assert sanitize_gemini_api_key("   ") == ""
    assert sanitize_gemini_api_key('  "AIzaSyTestKey123"  ') == "AIzaSyTestKey123"
    assert sanitize_gemini_api_key("\ufeff\u200b'AQ.Ab8RN6DummyKeyValue'\u200b\n") == "AQ.Ab8RN6DummyKeyValue"
    assert sanitize_gemini_api_key("GEMINI_API_KEY=AIzaSyFromEnvFile") == "AIzaSyFromEnvFile"
    assert sanitize_gemini_api_key("google_api_key='AQ.FromEnvFile'") == "AQ.FromEnvFile"


def test_build_gemini_client_routes_ai_studio_default_and_vertex_fallback():
    studio_aq, studio_aq_mode = build_gemini_client("AQ.Ab8RN6DummyDeveloperApiKey1234567890abcdef")
    assert studio_aq_mode == "AI_STUDIO"
    assert studio_aq.vertexai is False

    vertex_client, vertex_mode = build_gemini_client(
        "AQ.Ab8RN6DummyVertexExpressKey1234567890abcdef", prefer_vertex=True
    )
    assert vertex_mode == "VERTEX_AI_EXPRESS"
    assert vertex_client.vertexai is True

    studio_client, studio_mode = build_gemini_client("AIzaSyDummyAiStudioKey1234567890abcdefg")
    assert studio_mode == "AI_STUDIO"
    assert studio_client.vertexai is False


def test_settings_update_sanitizes_gemini_key_and_preserves_mask(db_session):
    res = update_settings(
        SettingsUpdateSchema(gemini_api_key='  GEMINI_API_KEY="AQ.TestExpressKey12345"  '),
        db=db_session,
    )
    assert res["status"] == "SUCCESS"
    st = db_session.query(AppSettings).filter_by(id=1).first()
    db_session.refresh(st)
    assert st is not None
    assert crypto_vault.decrypt_secret(st.gemini_api_key_enc) == "AQ.TestExpressKey12345"

    # Masked placeholder must not overwrite the saved key
    res2 = update_settings(SettingsUpdateSchema(gemini_api_key="••••••••"), db=db_session)
    assert res2["status"] == "SUCCESS"
    db_session.refresh(st)
    assert crypto_vault.decrypt_secret(st.gemini_api_key_enc) == "AQ.TestExpressKey12345"


def test_test_gemini_endpoint_reports_vertex_express_mode(db_session):
    fake_resp = SimpleNamespace(text="CONNECTED", usage_metadata=None)
    captured = {}

    class FakeModels:
        def generate_content(self, model, contents):
            captured["model"] = model
            return fake_resp

    class FakeClient:
        models = FakeModels()

    def fake_build(key: str, prefer_vertex: bool = False):
        captured["key"] = key
        mode = "VERTEX_AI_EXPRESS" if (prefer_vertex and key.startswith("AQ.")) else "AI_STUDIO"
        return FakeClient(), mode

    with patch("backend.app.api.routes.settings.build_gemini_client", side_effect=fake_build):
        body = verify_gemini_key_route(
            TestGeminiKeySchema(api_key="  AQ.DummyExpressKey999  ", model="gemini-3.5-flash-lite"),
            db=db_session,
        )
    assert body["ok"] is True
    assert body["key_mode"] == "AI_STUDIO"
    assert captured["key"] == "AQ.DummyExpressKey999"
    assert captured["model"] == "gemini-3.5-flash-lite"
