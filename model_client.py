"""Synchronous model calls for the research pipeline."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import config

PROVIDERS = {"ollama": "Ollama", "runpod": "RunPod", "codex": "Codex", "claude": "Claude API",
             "claude-code": "Claude subscription"}
CLI_PROVIDERS = {"codex", "claude-code"}
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504, 524, 529}
STATUS_TIMEOUT = 5
CLI_STATUS_SECONDS = 300
cli_verified = {}


class ResearchError(Exception):
    pass


class UnusableReply(ResearchError):
    """The model answered, but without anything the caller can use."""


class LengthError(UnusableReply):
    """Generation stopped at its token limit."""


def size(text):
    # Conservative estimate for byte-level tokenizers, including non-English text.
    return len(text.encode("utf-8"))


def available(system, limit):
    return config.CONTEXT - config.TEMPLATE_RESERVE - limit - size(system)


def model_name():
    return config.MODEL or ("default model" if config.MODEL_PROVIDER in CLI_PROVIDERS else "")


def read_key(name, purpose):
    key = os.getenv(name, "").strip()
    if not key:
        raise ResearchError(f"Set {name} {purpose}.")
    # http.client quotes a header it rejects in its error, which would reveal the key.
    if not re.fullmatch(r"[!-~]+", key):
        raise ResearchError(f"{name} contains spaces or unsupported characters. Copy the key again.")
    return key


def http_settings():
    provider = config.MODEL_PROVIDER
    if provider not in PROVIDERS:
        raise ResearchError("Set RESEARCH_PROVIDER to ollama, runpod, codex, claude, or claude-code.")
    if not config.MODEL:
        raise ResearchError(f"Set RESEARCH_MODEL to the model ID for {PROVIDERS[provider]}.")
    if provider == "ollama":
        if not re.match(r"https?://[^/\s]", config.OLLAMA_URL):
            raise ResearchError("Set RESEARCH_OLLAMA_URL to an address such as http://127.0.0.1:11434.")
        return config.OLLAMA_URL, {}
    if provider == "runpod":
        if not re.fullmatch(r"[A-Za-z0-9_-]+", config.RUNPOD_ENDPOINT_ID):
            raise ResearchError("Set RESEARCH_RUNPOD_ENDPOINT_ID to your RunPod Serverless endpoint ID.")
        key = read_key("RUNPOD_API_KEY", "for your RunPod endpoint")
        return f"https://api.runpod.ai/v2/{config.RUNPOD_ENDPOINT_ID}", {"Authorization": f"Bearer {key}"}
    key = read_key("ANTHROPIC_API_KEY", "to your Claude Console API key")
    return "https://api.anthropic.com/v1", {"x-api-key": key, "anthropic-version": "2026-10-21"}


def request_json(url, headers, payload=None, *, timeout):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data, {"Content-Type": "application/json"} if data else {})
    for key, value in headers.items():
        request.add_unredirected_header(key, value)
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def error_message(body):
    """Return the readable part of an error body, whichever provider shape it has."""
    try:
        data = json.loads(body)
    except ValueError:
        return "" if body.lstrip().startswith("<") else body.strip()
    error = data.get("error", data) if isinstance(data, dict) else data
    message = error.get("message") if isinstance(error, dict) else error
    return message.strip() if isinstance(message, str) else body.strip()


def redact(text, headers):
    for value in (headers.get("Authorization", "").removeprefix("Bearer "), headers.get("x-api-key")):
        if value:
            text = text.replace(value, "[redacted]")
    return text[:1024]


def http_error(exc, headers):
    """Describe a failed request without echoing its credentials."""
    try:
        with exc:
            detail = error_message(exc.read(65536).decode(errors="replace"))
    except (OSError, HTTPException):
        detail = ""
    return f"HTTP {exc.code}. {redact(detail, headers)}".strip()


def retry_wait(exc, attempt):
    """Return the seconds to wait before retrying an HTTP error, or None when a retry cannot help."""
    headers = exc.headers or {}
    if exc.code not in TRANSIENT_HTTP or headers.get("x-should-retry") == "false":
        return None
    wait = headers.get("Retry-After") or ""
    wait = int(wait) if wait.isdecimal() and len(wait) < 9 else 2 ** attempt
    return wait if wait <= config.RETRY_MAX_WAIT else None


def strip_thinking(answer):
    """Drop reasoning that a server left at the start of the answer."""
    answer = answer.strip()
    opened = answer.startswith("<think>")
    for tag in re.finditer(r"(?<!`)</think>(?!`)", answer):
        before = answer[:tag.start()]
        # Some chat templates supply the opening tag themselves, so only the closing one is returned.
        if opened or ("<think>" not in before and before.count("```") % 2 == 0):
            return answer[tag.end():].strip()
    return "" if opened else answer


def read_http_reply(result, provider, limit, headers):
    if result.get("error") or result.get("object") == "error":
        detail = redact(error_message(json.dumps(result)), headers)
        raise ResearchError(f"{PROVIDERS[provider]} reported an error. {detail}")
    if provider == "ollama":
        if result.get("done") is not True:
            raise ValueError("Incomplete response")
        stop = result.get("done_reason")
        answer = result["message"]["content"]
        complete = {None, "stop"}
    elif provider == "runpod":
        choice = result["choices"][0]
        stop, answer = choice["finish_reason"], choice["message"].get("content")
        complete = {"stop"}
    else:
        stop = result["stop_reason"]
        answer = "".join(block["text"] for block in result["content"] if block["type"] == "text")
        complete = {"end_turn", "stop_sequence"}
    if stop in {"length", "max_tokens", "model_context_window_exceeded"}:
        raise LengthError(f"Generation hit a limit at {limit} requested output tokens. Check the stage limit and model context.")
    if stop in {"refusal", "content_filter"}:
        raise UnusableReply(f"{PROVIDERS[provider]} declined this request. Rephrase the topic or choose another model.")
    if stop == "schema_enforcement_failed":
        raise UnusableReply(f"{PROVIDERS[provider]} could not match the requested format.")
    if stop not in complete:
        raise ResearchError(f"{PROVIDERS[provider]} stopped generation with reason {stop!r}.")
    return strip_thinking(answer) if isinstance(answer, str) else ""


def http_chat(system, content, limit, temperature, schema):
    provider = config.MODEL_PROVIDER
    label = PROVIDERS.get(provider, provider)
    url, headers = http_settings()
    user = {"role": "user", "content": content}
    messages = [{"role": "system", "content": system}, user]
    if provider == "ollama":
        route = "/api/chat"
        # Thinking would use up the stage limit before the answer starts.
        payload = {"model": config.MODEL, "messages": messages, "stream": False, "think": False,
                   "options": {"num_ctx": config.CONTEXT, "num_predict": limit, "temperature": temperature}}
        if schema:
            payload["format"] = schema
    elif provider == "runpod":
        route = "/openai/v1/chat/completions"
        if schema:
            messages[0]["content"] += "\nReturn only JSON matching this schema: " + json.dumps(schema)
        payload = {"model": config.MODEL, "messages": messages, "stream": False,
                   "max_tokens": limit, "temperature": temperature}
    else:
        route = "/messages"
        # This API version rejects temperature. The model is told the limit because max_tokens also covers thinking.
        payload = {"model": config.MODEL, "messages": [user], "max_tokens": limit + config.THINKING_TOKENS,
                   "system": f"{system}\n\nKeep the final answer within {limit} tokens."}
        if schema:
            payload["output_config"] = {"format": {"type": "json_schema", "schema": schema}}

    for attempt in range(config.RETRIES + 1):
        wait = 2 ** attempt
        unusable = False
        try:
            answer = read_http_reply(request_json(url + route, headers, payload, timeout=config.TIMEOUT),
                                     provider, payload.get("max_tokens", limit), headers)
            if answer:
                return answer
            reason, unusable = "The model returned an empty reply.", True
        except HTTPError as exc:
            reason = http_error(exc, headers)
            wait = retry_wait(exc, attempt)
            if wait is None:
                raise ResearchError(f"{label} rejected the request for {config.MODEL}. {reason}") from exc
        except TimeoutError as exc:
            # The server accepted the request, so repeating it would only queue the same slow work again.
            raise ResearchError(f"{label} did not finish a reply within {config.TIMEOUT} seconds.") from exc
        except (OSError, HTTPException) as exc:
            reason = str(exc)
        except (ValueError, AttributeError, KeyError, IndexError, TypeError) as exc:
            raise ResearchError(f"{label} at {url} sent a reply this program cannot read. "
                                "Check the address and the model.") from exc
        if attempt < config.RETRIES:
            time.sleep(wait)
    failure = UnusableReply if unusable else ResearchError
    raise failure(f"Check {label} at {url} and model {config.MODEL}. {reason}")


def cli_env():
    """Return the environment without credentials that would replace a CLI's saved account."""
    names = {"CODEX_API_KEY", "OPENAI_API_KEY", "RUNPOD_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}
    prefixes = ("ANTHROPIC_", "CLAUDE_CODE_USE_")
    return {key: value for key, value in os.environ.items()
            if key.upper() not in names and not key.upper().startswith(prefixes)}


def run_cli(command, *, env, timeout, cwd=None, input=b""):
    """Run a CLI like subprocess.run, but end every process it started if it times out or is interrupted."""
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=env, cwd=cwd, start_new_session=os.name != "nt") as process:
        try:
            output, errors = process.communicate(input, timeout)
        except BaseException:
            # Killing only a .cmd launcher leaves its child holding the pipes, and the wait for them never ends.
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.kill()
            raise
    return subprocess.CompletedProcess(command, process.returncode, output, errors)


def codex_session():
    executable = shutil.which("codex")
    if not executable:
        raise ResearchError("Install the Codex CLI, add it to PATH, and run codex login with ChatGPT.")
    env = cli_env()
    try:
        login = run_cli([executable, "login", "status"], env=env, timeout=STATUS_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResearchError("Could not check Codex sign-in. Run codex login status in your terminal.") from exc
    if login.returncode or b"Logged in using ChatGPT" not in login.stdout + login.stderr:
        raise ResearchError("Run codex login and sign in with your ChatGPT account to use this provider.")
    return executable, env


def codex_chat(system, content, limit, schema):
    executable, env = codex_session()
    prompt = f"{system}\n\nKeep the final answer within {limit} tokens.\n\nResearch input:\n{content}"
    with tempfile.TemporaryDirectory(prefix="research-codex-") as directory:
        output = Path(directory) / "answer.txt"
        command = [executable, "--ask-for-approval", "never", "exec", "--sandbox", "read-only",
                   "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                   "--web-search", "disabled", "--no-subagents", "--no-read-memories",
                   "--disable", "shell_tool", "--disable", "plugins", "--disable", "hooks",
                   "--json", "--output-last-message", str(output)]
        if config.MODEL:
            command.extend(["--model", config.MODEL])
        if schema:
            schema_path = Path(directory) / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            command.extend(["--output-schema", str(schema_path)])
        try:
            result = run_cli([*command, "-"], input=prompt.encode(), cwd=directory, env=env,
                             timeout=config.TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise ResearchError("Codex timed out while generating a response.") from exc
        except OSError as exc:
            raise ResearchError(f"Could not start Codex. {exc}") from exc
        if result.returncode:
            detail = ""
            for line in result.stdout.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") in {"error", "turn.failed"}:
                    detail = error_message(json.dumps(event))[:1024]
            raise ResearchError(f"Codex generation failed. {detail or 'Check your CLI version, sign-in and usage limits.'}")
        answer = output.read_text(encoding="utf-8").strip() if output.exists() else ""
        if not answer:
            raise UnusableReply("Codex returned an empty response.")
        return answer


def claude_code_session():
    executable = shutil.which("claude")
    if not executable:
        raise ResearchError("Install Claude Code, add claude to PATH, and run claude auth login.")
    env = cli_env()
    try:
        login = run_cli([executable, "auth", "status"], env=env, timeout=STATUS_TIMEOUT)
        account = json.loads(login.stdout)
        subscribed = account["loggedIn"] is True and account["authMethod"] == "claude.ai"
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        raise ResearchError("Could not check Claude sign-in. Run claude auth status in your terminal.") from exc
    if not subscribed:
        raise ResearchError("Run claude auth login and sign in with your Claude subscription to use this provider.")
    return executable, env


def claude_code_chat(system, content, limit, schema):
    executable, env = claude_code_session()
    with tempfile.TemporaryDirectory(prefix="research-claude-") as directory:
        # A file keeps line breaks intact when claude is a Windows .cmd launcher.
        system_path = Path(directory) / "system.txt"
        system_path.write_text(f"{system}\n\nKeep the final answer within {limit} tokens.", encoding="utf-8")
        # Claude Code attaches files named as @path in a prompt, even with no tools. Restricted mode
        # confines that to this directory, so retrieved source text cannot pull in local files.
        command = [executable, "--print", "--output-format", "json", "--restricted", "--safe-mode",
                   "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
                   "--tools", "", "--system-prompt-file", str(system_path)]
        if config.MODEL:
            command.extend(["--model", config.MODEL])
        if schema:
            command.extend(["--json-schema", json.dumps(schema)])
        try:
            process = run_cli(command, input=f"Research input:\n{content}".encode(), cwd=directory,
                              env=env, timeout=config.TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise ResearchError("Claude Code timed out while generating a response.") from exc
        except OSError as exc:
            raise ResearchError(f"Could not start Claude Code. {exc}") from exc
    try:
        result = json.loads(process.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        detail = process.stderr.decode(errors="replace").strip()[:1024]
        raise ResearchError(f"Claude Code generation failed. {detail or 'Check your CLI version and sign-in.'}")
    if schema and result.get("subtype") == "error_max_structured_output_retries":
        return ""  # chat_json treats this as an unusable reply, so its caller falls back.
    answer = result.get("result")
    answer = answer.strip() if isinstance(answer, str) else ""
    # API failures keep the subtype "success", so check the flag and the exit code.
    if process.returncode or result.get("is_error"):
        detail = answer[:1024] or "Check your CLI version, sign-in and usage limits."
        raise ResearchError(f"Claude Code generation failed. {detail}")
    if result.get("stop_reason") == "max_tokens":
        raise LengthError("Claude Code hit its output limit before finishing the response.")
    if schema and isinstance(result.get("structured_output"), dict):
        return json.dumps(result["structured_output"])
    if not answer:
        raise UnusableReply("Claude Code returned an empty response.")
    return answer


def chat(system, content, limit, temperature, schema=None):
    if config.PROBLEM:
        raise ResearchError(config.PROBLEM)
    if size(content) > available(system, limit):
        raise ResearchError("Prompt exceeds the configured context. Shorten the topic or raise RESEARCH_CONTEXT.")
    if config.MODEL_PROVIDER not in CLI_PROVIDERS:
        return http_chat(system, content, limit, temperature, schema)
    run = codex_chat if config.MODEL_PROVIDER == "codex" else claude_code_chat
    try:
        return run(system, content, limit, schema)
    except ResearchError:
        cli_verified.clear()  # The sign-in may have ended, so the next status check must look again.
        raise


def check_cli(provider):
    """Check a CLI sign-in, remembering only success so that a fixed problem clears at once."""
    if time.monotonic() < cli_verified.get(provider, 0):
        return
    cli_verified.pop(provider, None)
    codex_session() if provider == "codex" else claude_code_session()
    cli_verified[provider] = time.monotonic() + CLI_STATUS_SECONDS


def model_status():
    provider = config.MODEL_PROVIDER
    label = PROVIDERS.get(provider, provider)
    status = {"provider": provider, "label": label, "model": model_name(), "url": "", "problem": ""}
    try:
        if config.PROBLEM:
            raise ResearchError(config.PROBLEM)
        if provider in CLI_PROVIDERS:
            check_cli(provider)
            return status
        url, headers = http_settings()
        status["url"] = url
        if provider == "claude":
            result = request_json(url + "/models/" + quote(config.MODEL, safe=""), headers, timeout=STATUS_TIMEOUT)
            if not result.get("id"):
                raise ValueError("Missing model ID")
        elif provider == "runpod":
            # Checking endpoint health keeps the browser from submitting inference jobs while idle.
            result = request_json(url + "/health", headers, timeout=STATUS_TIMEOUT)
            if not isinstance(result.get("workers"), dict):
                raise ValueError("Missing RunPod worker status")
        else:
            result = request_json(url + "/api/tags", headers, timeout=STATUS_TIMEOUT)
            names = [item["name"] for item in result["models"]]
            if config.MODEL not in names and config.MODEL + ":latest" not in names:
                status["problem"] = f"{config.MODEL} is not installed on the Ollama server at {url}."
    except ResearchError as exc:
        status["problem"] = str(exc)
    except HTTPError as exc:
        exc.close()
        status["problem"] = f"{label} could not verify access to {config.MODEL} (HTTP {exc.code})."
    except (OSError, HTTPException, ValueError, AttributeError, KeyError, TypeError):
        status["problem"] = f"{label} is not answering at {status['url']}."
    return status


def find_object(reply, keys):
    """Return the first JSON object in the reply that has any of the keys, or None."""
    decoder = json.JSONDecoder()
    start = reply.find("{")
    while start >= 0:
        try:
            value, end = decoder.raw_decode(reply, start)
        except ValueError:
            end = start + 1
        else:
            if value.keys() & keys:
                return value
        start = reply.find("{", end)
    return None


def chat_json(system, content, limit, schema):
    """Return a JSON object, or None when the model cannot produce a usable one.

    Callers must have a fallback. Connection failures still raise.
    """
    try:
        # Models without enforced schemas often wrap the object in prose or a code fence.
        return find_object(chat(system, content, limit, config.SUMMARY_TEMPERATURE, schema),
                           schema["properties"].keys())
    except (UnusableReply, RecursionError):
        return None
