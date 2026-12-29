import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import config
from discussion import FOCUS_SCHEMA
from model_client import LengthError, ResearchError, chat, chat_json, model_status


class ModelClientTests(unittest.TestCase):
    def test_ollama_uses_existing_chat_api_and_tag_alias(self):
        with patch.multiple(config, MODEL_PROVIDER="ollama", MODEL="local-model",
                            OLLAMA_URL="http://127.0.0.1:11435"), \
             patch("model_client.urlopen") as open_url:
            open_url.return_value = io.StringIO('{"models": [{"name": "local-model:latest"}]}')
            self.assertEqual(model_status()["problem"], "")
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:11435/api/tags")
            open_url.return_value = io.StringIO('{"message": {"content": "response"}, "done": true}')
            self.assertEqual(chat("system", "prompt", 128, 0.1), "response")
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:11435/api/chat")
            self.assertEqual(json.loads(request.data)["options"]["num_predict"], 128)

    def test_runpod_checks_endpoint_health_and_reads_structured_chat(self):
        with patch.multiple(config, MODEL_PROVIDER="runpod", MODEL="deployed/model", RUNPOD_ENDPOINT_ID="pod123"), \
             patch.dict(os.environ, {"RUNPOD_API_KEY": "test-key"}), \
             patch("model_client.urlopen") as open_url:
            open_url.return_value = io.StringIO('{"workers": {"idle": 0}}')
            status = model_status()
            self.assertEqual(status["problem"], "")
            self.assertNotIn("test-key", json.dumps(status))
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.runpod.ai/v2/pod123/health")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-key")

            reply = '```json\n{"question":"Why?","query":"reason"}\n```'
            open_url.return_value = io.StringIO(json.dumps({
                "choices": [{"finish_reason": "stop", "message": {"content": reply}}]
            }))
            self.assertEqual(chat_json("system", "prompt", 128, FOCUS_SCHEMA)["question"], "Why?")
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.runpod.ai/v2/pod123/openai/v1/chat/completions")
            payload = json.loads(request.data)
            self.assertEqual((payload["model"], payload["max_tokens"]), ("deployed/model", 128))
            self.assertIn("Return only JSON matching this schema", payload["messages"][0]["content"])

    def test_claude_sends_console_key_and_schema_and_rejects_truncation(self):
        with patch.multiple(config, MODEL_PROVIDER="claude", MODEL="claude-model"), \
             patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}), \
             patch("model_client.urlopen") as open_url:
            open_url.return_value = io.StringIO(json.dumps({
                "content": [{"type": "text", "text": '{"question":"Why?","query":"reason"}'}],
                "stop_reason": "end_turn",
            }))
            self.assertEqual(chat_json("system", "prompt", 128, FOCUS_SCHEMA)["query"], "reason")
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.anthropic.com/v1/messages")
            self.assertEqual(request.get_header("X-api-key"), "test-key")
            payload = json.loads(request.data)
            self.assertEqual(payload["system"], "system")
            self.assertEqual(payload["output_config"]["format"]["schema"], FOCUS_SCHEMA)
            open_url.return_value = io.StringIO('{"content": [], "stop_reason": "max_tokens"}')
            with self.assertRaises(LengthError):
                chat("system", "prompt", 128, 0.1)

            open_url.side_effect = HTTPError(request.full_url, 401, "Unauthorized", {},
                                            io.BytesIO(b"Invalid API key test-key"))
            with self.assertRaisesRegex(ResearchError, r"401.*\[redacted\]"):
                chat("system", "prompt", 128, 0.1)

    def test_codex_uses_saved_chatgpt_login_and_passes_prompt_via_stdin(self):
        def run(command, **options):
            if command[1:] == ["login", "status"]:
                return subprocess.CompletedProcess(command, 0, b"Logged in using ChatGPT", b"")
            self.assertIn("Research input:\nUnicode é".encode(), options["input"])
            self.assertNotIn("OPENAI_API_KEY", options["env"])
            self.assertIn("read-only", command)
            self.assertIn("shell_tool", command)
            self.assertIn("--output-schema", command)
            path = Path(command[command.index("--output-last-message") + 1])
            path.write_text('{"question":"Why?","query":"reason"}', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with patch.multiple(config, MODEL_PROVIDER="codex", MODEL=""), \
             patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), \
             patch("model_client.shutil.which", return_value="codex"), \
             patch("model_client.subprocess.run", side_effect=run) as process:
            self.assertEqual(chat_json("system", "Unicode é", 128, FOCUS_SCHEMA)["question"], "Why?")
            self.assertNotIn("--model", process.call_args.args[0])
            process.side_effect = None
            process.return_value = subprocess.CompletedProcess(["codex"], 0, b"Logged in using an API key", b"")
            self.assertIn("sign in with your ChatGPT account", model_status()["problem"])
