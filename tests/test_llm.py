import json
from io import BytesIO
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from monitor.llm import (
    _MAX_CHAT_CONTEXT_CHARS,
    _compact_chat_context,
    _post_json,
    answer_chat,
    analyze_alert,
    validate_provider_config,
)


class ProviderConfigTests(unittest.TestCase):
    def test_none_provider_does_not_require_a_model_or_endpoint(self):
        self.assertEqual(validate_provider_config("none", "", "", ""), "")

    def test_requires_credentials_for_cloud_providers(self):
        with self.assertRaisesRegex(ValueError, "LLM_API_KEY"):
            validate_provider_config("openai", "", "model-name", "")
        with self.assertRaisesRegex(ValueError, "LLM_API_KEY"):
            validate_provider_config("gemini", "", "model-name", "")

    def test_requires_base_url_for_local_providers(self):
        with self.assertRaisesRegex(ValueError, "LLM_PROVIDER"):
            validate_provider_config("ollama", "http://ollama.local", "model", "")
        with self.assertRaisesRegex(ValueError, "LLM_BASE_URL"):
            validate_provider_config("openai-compatible", "", "model-name", "")

    def test_rejects_credentials_embedded_in_base_url(self):
        with self.assertRaisesRegex(ValueError, "must not contain credentials"):
            validate_provider_config(
                "openai-compatible",
                "http://user:password@localhost:1234/v1",
                "model-name",
                "",
            )

    def test_uses_official_openai_base_url(self):
        self.assertEqual(
            validate_provider_config("openai", "", "model-name", "secret"),
            "https://api.openai.com/v1",
        )


class ProviderRequestTests(unittest.TestCase):
    @patch("monitor.llm._post_json")
    def test_chat_uses_ollama_with_prometheus_context_and_history(self, post_json):
        post_json.return_value = {"message": {"content": "Check the pod logs."}}

        result = answer_chat(
            [
                {"role": "user", "content": "What is wrong?"},
                {"role": "assistant", "content": "A pod is restarting."},
                {"role": "user", "content": "Which one?"},
            ],
            {"queries": {"crash_loop_or_image_errors": []}},
            "http://ollama.local:11434/",
            "deepseek-r1:1.5b",
        )

        self.assertEqual(result, "Check the pod logs.")
        args = post_json.call_args.args
        self.assertEqual(args[0], "http://ollama.local:11434/api/chat")
        self.assertEqual(args[1]["model"], "deepseek-r1:1.5b")
        self.assertEqual(args[1]["messages"][1]["content"], "What is wrong?")
        self.assertIn("Current cluster observations", args[1]["messages"][-1]["content"])
        self.assertIn("cannot run commands", args[1]["messages"][0]["content"])
        self.assertEqual(args[1]["options"]["num_ctx"], 4096)
        self.assertEqual(args[1]["options"]["num_predict"], 300)

    @patch("monitor.llm._post_json")
    def test_chat_compacts_large_context_and_limits_history(self, post_json):
        post_json.return_value = {"message": {"content": "Check the pod logs."}}
        context = {
            "kubernetes": {
                "pods": [
                    {"name": "pod-%d" % index, "message": "x" * 1000}
                    for index in range(30)
                ]
            }
        }
        messages = [
            {"role": "user", "content": "older question " * 40},
            {"role": "assistant", "content": "older answer " * 40},
            {"role": "user", "content": "recent question " * 40},
            {"role": "assistant", "content": "recent answer " * 40},
            {"role": "user", "content": "Which pod needs attention?"},
        ]

        answer_chat(messages, context, "http://ollama.local:11434", "model")

        request_messages = post_json.call_args.args[1]["messages"]
        self.assertEqual(len(request_messages), 4)
        self.assertLessEqual(len(request_messages[1]["content"]), 300)
        self.assertLessEqual(len(request_messages[2]["content"]), 300)
        user_prompt = request_messages[-1]["content"]
        observations = user_prompt.split("Current cluster observations (JSON):\n", 1)[1]
        self.assertLessEqual(len(observations), _MAX_CHAT_CONTEXT_CHARS)
        self.assertIn('"_context_truncated":true', observations)
        self.assertIn('"name":"pod-0"', observations)

    @patch(
        "monitor.llm.urlopen",
        side_effect=HTTPError(
            "http://ollama.local:11434/api/chat",
            400,
            "Bad Request",
            {},
            BytesIO(json.dumps({"error": "prompt exceeds context window"}).encode()),
        ),
    )
    def test_post_json_preserves_bounded_provider_error_detail(self, urlopen):
        with self.assertRaisesRegex(
            RuntimeError, "HTTP 400: prompt exceeds context window"
        ):
            _post_json("http://ollama.local:11434/api/chat", {}, {}, 1)

    def test_chat_rejects_credentials_in_ollama_url(self):
        with self.assertRaisesRegex(ValueError, "must not contain credentials"):
            answer_chat(
                [{"role": "user", "content": "What failed?"}],
                {},
                "http://user:password@ollama.local",
                "model",
            )

    @patch("monitor.llm._post_json")
    def test_uses_openai_compatible_chat_api_and_bearer_key(self, post_json):
        post_json.return_value = {
            "choices": [{"message": {"content": "Investigate the pod."}}]
        }

        result = analyze_alert(
            {"alerts": []},
            "openai-compatible",
            "http://localhost:1234/v1",
            "local-model",
            "local-secret",
        )

        self.assertEqual(result, "Investigate the pod.")
        args, _ = post_json.call_args
        self.assertEqual(args[0], "http://localhost:1234/v1/chat/completions")
        self.assertEqual(args[2]["Authorization"], "Bearer local-secret")
        self.assertEqual(args[1]["model"], "local-model")

    @patch("monitor.llm._post_json")
    def test_uses_gemini_key_header_not_query_string(self, post_json):
        post_json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "Check the service."}]}}]
        }

        result = analyze_alert(
            {"alerts": []},
            "gemini",
            "",
            "gemini-model",
            "gemini-secret",
        )

        self.assertEqual(result, "Check the service.")
        args = post_json.call_args.args
        self.assertEqual(
            args[0],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-model:generateContent",
        )
        self.assertEqual(args[2]["x-goog-api-key"], "gemini-secret")
        self.assertNotIn("gemini-secret", args[0])


if __name__ == "__main__":
    unittest.main()
