import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import config
from discussion import FOCUS_SCHEMA
import model_client
from model_client import (LengthError, ResearchError, UnusableReply, chat, chat_json, model_status, read_http_reply,
                          run_cli, strip_thinking)


def ollama(content="Answer"):
    return io.StringIO(json.dumps({"message": {"content": content}, "done": True, "done_reason": "stop"}))


def http_error(code, body=b"", headers=None):
    return HTTPError("http://model", code, "Error", headers or {}, io.BytesIO(body))


class ModelClientTests(unittest.TestCase):
    def setUp(self):
        model_client.cli_verified.clear()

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
            payload = json.loads(request.data)
            self.assertEqual(payload["options"]["num_predict"], 128)
            self.assertIs(payload["think"], False)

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
            self.assertEqual(payload["system"], "system\n\nKeep the final answer within 128 tokens.")
            # Thinking counts toward max_tokens, and this API version rejects temperature.
            self.assertEqual(payload["max_tokens"], 128 + config.THINKING_TOKENS)
            self.assertNotIn("temperature", payload)
            self.assertEqual(payload["output_config"]["format"]["schema"], FOCUS_SCHEMA)
            open_url.return_value = io.StringIO('{"content": [], "stop_reason": "max_tokens"}')
            with self.assertRaises(LengthError):
                chat("system", "prompt", 128, 0.1)
            for reason in ("refusal", "schema_enforcement_failed"):
                reply = json.dumps({"content": [], "stop_reason": reason})
                open_url.side_effect = lambda *args, **options: io.StringIO(reply)
                self.assertIsNone(chat_json("system", "prompt", 128, FOCUS_SCHEMA))
                with self.assertRaises(UnusableReply):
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
             patch("model_client.run_cli", side_effect=run) as process:
            self.assertEqual(chat_json("system", "Unicode é", 128, FOCUS_SCHEMA)["question"], "Why?")
            self.assertNotIn("--model", process.call_args.args[0])
            process.side_effect = None
            process.return_value = subprocess.CompletedProcess(["codex"], 0, b"Logged in using an API key", b"")
            self.assertIn("sign in with your ChatGPT account", model_status()["problem"])

    def test_cli_timeout_ends_the_whole_process_tree(self):
        # The launcher's child keeps the output pipes open, as with a Windows .cmd file.
        child = "import time; time.sleep(8)"
        launcher = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            run_cli([sys.executable, "-c", launcher], env=dict(os.environ), timeout=1)
        self.assertLess(time.monotonic() - started, 6)
        echo = run_cli([sys.executable, "-c", "print(input())"], env=dict(os.environ), timeout=20, input=b"hello")
        self.assertEqual((echo.returncode, echo.stdout.strip()), (0, b"hello"))

    def test_reasoning_is_removed_without_losing_the_answer(self):
        fenced = "Write:\n```\n</think>\n```\nDone."
        for reply, answer in [("Plan the guide.</think>## Overview", "## Overview"), (fenced, fenced),
                              ("Use `</think>` to close.", "Use `</think>` to close."), ("<think>a</think>b", "b")]:
            self.assertEqual(strip_thinking(reply), answer)

    def test_error_in_a_successful_reply_hides_the_key(self):
        with self.assertRaises(ResearchError) as caught:
            read_http_reply({"error": "Bad key sk-secret"}, "runpod", 10, {"Authorization": "Bearer sk-secret"})
        self.assertNotIn("sk-secret", str(caught.exception))

    def test_claude_code_uses_saved_subscription_and_confines_file_access(self):
        login = {"loggedIn": True, "authMethod": "claude.ai", "email": "person@example.com"}
        reply = {"subtype": "success", "is_error": False, "stop_reason": "end_turn", "result": "Answer"}
        code = 0

        def run(command, **options):
            for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "RUNPOD_API_KEY"):
                self.assertNotIn(name, options["env"])
            if command[1:] == ["auth", "status"]:
                return subprocess.CompletedProcess(command, 0, json.dumps(login).encode(), b"")
            self.assertEqual(options["input"], "Research input:\nUnicode é".encode())
            self.assertIn("--restricted", command)
            self.assertEqual(command[command.index("--tools") + 1], "")
            path = Path(command[command.index("--system-prompt-file") + 1])
            self.assertTrue(path.read_text(encoding="utf-8").startswith("system\n"))
            return subprocess.CompletedProcess(command, code, json.dumps(reply).encode(), b"")

        keys = {"ANTHROPIC_API_KEY": "test-key", "ANTHROPIC_AUTH_TOKEN": "test-key",
                "CLAUDE_CODE_USE_BEDROCK": "1", "RUNPOD_API_KEY": "test-key"}
        with patch.multiple(config, MODEL_PROVIDER="claude-code", MODEL=""), \
             patch.dict(os.environ, keys), \
             patch("model_client.shutil.which", return_value="claude"), \
             patch("model_client.run_cli", side_effect=run) as process:
            status = model_status()
            self.assertEqual((status["problem"], status["model"]), ("", "default model"))
            self.assertNotIn("person@example.com", json.dumps(status))
            self.assertEqual(chat("system", "Unicode é", 128, 0.1), "Answer")
            self.assertNotIn("--model", process.call_args.args[0])

            reply["structured_output"] = {"question": "Why?", "query": "reason"}
            self.assertEqual(chat_json("system", "Unicode é", 128, FOCUS_SCHEMA)["query"], "reason")
            command = process.call_args.args[0]
            self.assertEqual(json.loads(command[command.index("--json-schema") + 1]), FOCUS_SCHEMA)

            code = 1
            reply = {"subtype": "error_max_structured_output_retries", "is_error": True}
            self.assertIsNone(chat_json("system", "Unicode é", 128, FOCUS_SCHEMA))
            reply = {"subtype": "success", "is_error": True, "result": "Usage limit reached"}
            with self.assertRaisesRegex(ResearchError, "Usage limit reached"):
                chat_json("system", "Unicode é", 128, FOCUS_SCHEMA)

            login = {"loggedIn": True, "authMethod": "api_key"}
            self.assertIn("sign in with your Claude subscription", model_status()["problem"])

    def test_cli_status_is_cached_only_while_it_succeeds(self):
        good = subprocess.CompletedProcess([], 0, b"Logged in using ChatGPT", b"")
        bad = subprocess.CompletedProcess([], 1, b"Not logged in", b"")
        with patch.multiple(config, MODEL_PROVIDER="codex", MODEL=""), \
             patch("model_client.shutil.which", return_value="codex"), \
             patch("model_client.time.monotonic", return_value=1000) as clock, \
             patch("model_client.run_cli", return_value=bad) as process:
            self.assertTrue(model_status()["problem"])
            process.return_value = good
            self.assertEqual([model_status()["problem"] for _ in range(3)], ["", "", ""])
            self.assertEqual(process.call_count, 2)
            process.return_value = bad
            clock.return_value += model_client.CLI_STATUS_SECONDS
            self.assertTrue(model_status()["problem"])
            process.return_value = good
            self.assertEqual(model_status()["problem"], "")
            process.return_value = bad
            with self.assertRaises(ResearchError):
                chat("system", "prompt", 128, 0.1)
            self.assertTrue(model_status()["problem"])


class ReplyTests(unittest.TestCase):
    """Behaviour shared by the HTTP providers, seen through Ollama."""

    def setUp(self):
        def start(patcher):
            self.addCleanup(patcher.stop)
            return patcher.start()

        start(patch.multiple(config, MODEL_PROVIDER="ollama", MODEL="m", OLLAMA_URL="http://model"))
        self.open_url = start(patch("model_client.urlopen"))
        self.sleep = start(patch("model_client.time.sleep"))

    def ask(self, *replies):
        self.open_url.reset_mock()
        self.sleep.reset_mock()
        self.open_url.side_effect = replies
        return chat("system", "prompt", 128, 0.1)

    def waits(self):
        return [call.args[0] for call in self.sleep.call_args_list]

    def test_retries_honour_the_wait_the_server_asks_for(self):
        self.assertEqual(self.ask(http_error(429, headers={"Retry-After": "40"}), http_error(503), ollama()), "Answer")
        self.assertEqual(self.waits(), [40, 2])
        self.assertEqual(self.ask(URLError("refused"), ollama()), "Answer")
        for headers in ({"Retry-After": "86400"}, {"x-should-retry": "false"}):
            with self.assertRaisesRegex(ResearchError, "429"):
                self.ask(http_error(429, headers=headers))
            self.assertEqual(self.waits(), [])

    def test_failures_that_would_repeat_are_not_retried(self):
        for reply, message in ((TimeoutError("timed out"), "did not finish a reply"),
                               (io.StringIO('{"unexpected": 1}'), "cannot read"),
                               (io.StringIO("<html>"), "cannot read"),
                               (io.StringIO("[]"), "cannot read"),
                               (io.StringIO('{"error": {"message": "Worker failed"}}'), "Worker failed$")):
            with self.assertRaisesRegex(ResearchError, message):
                self.ask(reply)
            self.assertEqual(self.open_url.call_count, 1)

    def test_empty_replies_are_retried_then_unusable(self):
        self.assertEqual(self.ask(ollama(" "), ollama()), "Answer")
        with self.assertRaises(UnusableReply):
            self.ask(ollama(""), ollama(""), ollama(""))
        self.open_url.side_effect = [ollama(""), ollama(""), ollama("")]
        self.assertIsNone(chat_json("system", "prompt", 128, FOCUS_SCHEMA))

    def test_error_bodies_are_readable(self):
        for body, expected in ((b'{"error": "model not found"}', "HTTP 404. model not found"),
                               (b'{"type": "error", "error": {"type": "x", "message": "No model"}}', "HTTP 404. No model"),
                               (b'{"object": "error", "message": "Bad"}', "HTTP 404. Bad"),
                               (b"plain text", "HTTP 404. plain text"),
                               (b"<html>Bad gateway</html>", "HTTP 404.")):
            with self.assertRaises(ResearchError) as caught:
                self.ask(http_error(404, body))
            self.assertTrue(str(caught.exception).endswith(expected), caught.exception)

    def test_leading_reasoning_is_removed(self):
        for content in ("<think>\nHmm\n</think>\n\nAnswer", "Hmm\n</think>\n\nAnswer", "<think></think>Answer"):
            self.assertEqual(self.ask(ollama(content)), "Answer")
        kept = "Models write `<think>` and `</think>` tags.\n\nAnswer"
        self.assertEqual(self.ask(ollama(kept)), kept)
        with self.assertRaises(UnusableReply):
            self.ask(*(ollama("<think>never closed") for _ in range(3)))

    def test_json_is_found_inside_prose(self):
        focus = '{"question": "Why {x}?", "query": "reason"}'
        for content in (focus, f"Here you go:\n{focus}\nDone.", f"```json\n{focus}\n```\nDone.",
                        f"Given {{x}} and {{\"a\": 1}}:\n{focus}", f"<think>{{}}</think>{focus}"):
            self.open_url.side_effect = [ollama(content)]
            self.assertEqual(chat_json("system", "prompt", 128, FOCUS_SCHEMA),
                             {"question": "Why {x}?", "query": "reason"})
        for content in ("No JSON", "[1]", '{"other": 1}', '{"question": "cut', '{"a":' * 50000):
            self.open_url.side_effect = [ollama(content)]
            self.assertIsNone(chat_json("system", "prompt", 128, FOCUS_SCHEMA))

    def test_unusable_keys_are_reported_without_being_shown(self):
        with patch.multiple(config, MODEL_PROVIDER="claude"), \
             patch.dict(os.environ, {"ANTHROPIC_API_KEY": "secret\nkey"}):
            with self.assertRaises(ResearchError) as caught:
                self.ask(ollama())
            for message in (str(caught.exception), model_status()["problem"]):
                self.assertIn("ANTHROPIC_API_KEY", message)
                self.assertNotIn("secret", message)
        self.open_url.assert_not_called()


class SettingsTests(unittest.TestCase):
    def read(self, **values):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("RESEARCH_")}
        code = ("import config, json, model_client; "
                "print(json.dumps([config.CONTEXT, config.OLLAMA_URL, config.PROBLEM]))")
        result = subprocess.run([sys.executable, "-c", code], env={**environment, **values}, capture_output=True,
                                check=True, cwd=Path(config.__file__).parent)
        return json.loads(result.stdout)

    def test_environment_settings_are_validated_without_breaking_import(self):
        self.assertEqual(self.read(), [16384, "http://127.0.0.1:11434", ""])
        self.assertEqual(self.read(RESEARCH_CONTEXT=" 32768 ", RESEARCH_OLLAMA_URL="gpu-box:11434/"),
                         [32768, "http://gpu-box:11434", ""])
        for value in ("32k", "-1", "4096", "9" * 5000):
            context, _, problem = self.read(RESEARCH_CONTEXT=value)
            self.assertEqual(context, 16384)
            self.assertIn("RESEARCH_CONTEXT", problem)

    def test_a_bad_setting_stops_calls_and_shows_in_the_status(self):
        with patch.multiple(config, PROBLEM="Set RESEARCH_CONTEXT"), patch("model_client.urlopen") as open_url:
            self.assertEqual(model_status()["problem"], "Set RESEARCH_CONTEXT")
            with self.assertRaisesRegex(ResearchError, "RESEARCH_CONTEXT"):
                chat_json("system", "prompt", 128, FOCUS_SCHEMA)
        with patch.multiple(config, MODEL_PROVIDER="ollama", MODEL="m", OLLAMA_URL="ftp://model"):
            self.assertIn("RESEARCH_OLLAMA_URL", model_status()["problem"])
        open_url.assert_not_called()
