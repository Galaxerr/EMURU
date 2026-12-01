"""Provider-specific regressions with synthetic Hermes configuration."""

from provider_profile_case import ProfileCase


class OpenAIProfileTests(ProfileCase):
    def test_openai_switch_uses_raw_strings_and_restores_route_after_provider_change(
        self,
    ):
        self.run_profile("--apply")
        self.assertEqual(self.state["model.provider"], "custom:emuru")
        self.assertEqual(self.state["model.default"], "emuru")
        self.assertEqual(self.state["model.api_mode"], "chat_completions")
        self.assert_vault_only()
