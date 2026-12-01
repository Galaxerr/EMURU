"""Provider-specific regressions with synthetic Hermes configuration."""

import pytest
from provider_profile_case import ProfileCase

from emuru.models.providers import provider_settings


class GeminiProfileTests(ProfileCase):
    def test_switch_back_to_gemini_clears_openai_route_and_keeps_permissions(self):
        self.run_profile("--apply")
        self.select("gemini", "gemini-3.8-flash")
        self.run_profile("--apply")
        self.assertEqual(self.state["model.provider"], "custom:emuru")
        self.assertEqual(self.state["model.default"], "emuru")
        self.assertEqual(self.state["model.api_mode"], "chat_completions")
        self.assert_vault_only()


@pytest.mark.parametrize(
    ("provider", "model", "other", "message"),
    [
        ("gemini", "gemini-3.8-flash", "gpt-6-astra", "Gemini"),
        ("openai-api", "gpt-6-astra", "gemini-3.8-flash", "OpenAI"),
    ],
)
def test_provider_rejects_cross_provider_model_and_endpoint(
    provider, model, other, message
):
    with pytest.raises(ValueError, match=message):
        provider_settings({"provider": provider, "model": other})
    with pytest.raises(ValueError, match="only configurable for Ollama"):
        provider_settings(
            {"provider": provider, "model": model, "base_url": "http://localhost:11434"}
        )
