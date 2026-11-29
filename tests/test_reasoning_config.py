import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hamyar_bot.ai.gateway as gateway


class ReasoningConfigTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "OPENAI_MODEL": "gpt-6.1-sol", "OPENAI_DEEP_MODEL": "gpt-6.1-sol",
            "OPENAI_LIGHT_MODEL": "gpt-6-luna",
            "OPENAI_DEEP_REASONING_EFFORT": "medium", "OPENAI_LIGHT_REASONING_EFFORT": "none",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.kwargs = dict(model="gpt-6.1-sol", api_key="test-only", base_url=None,
                           instructions="test", content="test", max_output_tokens=100,
                           operation="analysis", chat_id=0)

    def test_deep_and_light_efforts_and_pricing(self):
        self.assertEqual(gateway._openai_reasoning_effort("gpt-6.1-sol"), "medium")
        self.assertEqual(gateway._openai_reasoning_effort("gpt-6-luna"), "none")
        self.assertEqual(gateway._openai_prices("gpt-6.1-sol"), (2.0, 0.1, 10.0))
        with patch.dict(os.environ, {"OPENAI_DEEP_REASONING_EFFORT": "none"}):
            with self.assertRaises(ValueError):
                gateway._openai_reasoning_effort("gpt-6.1-sol")

    def test_zai_53_forced_thinking_uses_configured_effort(self):
        with patch.dict(os.environ, {"ZAI_DEEP_REASONING_EFFORT": "low"}):
            self.assertEqual(gateway._zai_generation_options("glm-5.3-flash"), {
                "thinking": {"type": "enabled", "clear_thinking": False},
                "reasoning_effort": "low",
            })
        self.assertEqual(
            gateway._zai_generation_options("glm-4.7-flash"),
            {"thinking": {"type": "disabled"}},
        )

    def test_openrouter_config_uses_dedicated_key_and_model(self):
        with patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "test-key",
            "OPENROUTER_MODEL": "vendor/test-model",
            "OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1",
        }):
            self.assertEqual(
                gateway._provider_config("openrouter", "light"),
                ("test-key", "vendor/test-model", "https://openrouter.ai/api/v1"),
            )

    def test_per_request_openrouter_effort_overrides_environment(self):
        with patch.dict(os.environ, {"OPENROUTER_REASONING_EFFORT": "low"}):
            self.assertEqual(
                gateway._openrouter_generation_options("z-ai/glm-5.3-flash", "medium"),
                {"reasoning": {"effort": "medium"}},
            )
            self.assertEqual(
                gateway._openrouter_generation_options("z-ai/glm-5.3-flash", "high"),
                {"reasoning": {"effort": "high"}},
            )

    def test_per_request_openai_effort_overrides_environment(self):
        with patch.dict(os.environ, {"OPENAI_DEEP_REASONING_EFFORT": "high"}):
            self.assertEqual(
                gateway._openai_reasoning_effort("gpt-6.1-sol", "medium"), "medium"
            )

    def test_sync_request_sends_medium(self):
        client = Mock()
        client.responses.create.return_value = SimpleNamespace(output_text="OK")
        manager = Mock()
        manager.__enter__ = Mock(return_value=client)
        manager.__exit__ = Mock(return_value=False)
        with patch("openai.OpenAI", return_value=manager), patch.object(
            gateway, "_reserve_openai_budget", return_value=0
        ), patch.object(gateway, "_release_openai_budget"), patch.object(gateway, "_safe_record_usage"):
            result = gateway._call_provider_sync("openai", **self.kwargs)
        self.assertEqual(result.text, "OK")
        self.assertEqual(client.responses.create.call_args.kwargs["reasoning"], {"effort": "medium"})

    async def test_async_request_sends_medium(self):
        client = SimpleNamespace(responses=SimpleNamespace(
            create=AsyncMock(return_value=SimpleNamespace(output_text="OK"))), close=AsyncMock())
        with patch("openai.AsyncOpenAI", return_value=client), patch.object(
            gateway, "_reserve_openai_budget", return_value=0
        ), patch.object(gateway, "_release_openai_budget"), patch.object(gateway, "_safe_record_usage"):
            result = await gateway._call_provider_async("openai", **self.kwargs)
        self.assertEqual(result.text, "OK")
        self.assertEqual(client.responses.create.call_args.kwargs["reasoning"], {"effort": "medium"})
        client.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
