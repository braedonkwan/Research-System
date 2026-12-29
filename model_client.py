"""Synchronous model calls for the research pipeline."""
import json
import os
from pathlib import Path
import re
import shutil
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


class ResearchError(Exception):
    pass


class LengthError(ResearchError):
    """Generation stopped at its token limit."""


def size(text):
    # Conservative estimate for byte-level tokenizers, including non-English text.
    return len(text.encode("utf-8"))


def available(system, limit):
    return config.CONTEXT - config.TEMPLATE_RESERVE - limit - size(system)


def model_name():
    return config.MODEL or ("default model" if config.MODEL_PROVIDER in CLI_PROVIDERS else "")


def http_settings():
    provider = config.MODEL_PROVIDER
    if provider not in PROVIDERS:
        raise ResearchError("Set RESEARCH_PROVIDER to ollama, runpod, codex, claude, or claude-code.")
    if not config.MODEL:
        raise ResearchError(f"Set RESEARCH_MODEL to the model ID for {PROVIDERS[provider]}.")
    if provider == "ollama":
        return config.OLLAMA_URL, {}
    if provider == "runpod":
        if not re.fullmatch(r"[A-Za-z0-9_-]+", config.RUNPOD_ENDPOINT_ID):
            raise ResearchError("Set RESEARCH_RUNPOD_ENDPOINT_ID to your RunPod Serverless endpoint ID.")
        key = os.getenv("RUNPOD_API_KEY", "").strip()
        if not key:
            raise ResearchError("Set RUNPOD_API_KEY for your RunPod endpoint.")
        return f"https://api.runpod.ai/v2/{config.RUNPOD_ENDPOINT_ID}", {"Authorization": f"Bearer {key}"}
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise ResearchError("Set ANTHROPIC_API_KEY to your Claude Console API key.")
    return "https://api.anthropic.com/v1", {"x-api-key": key, "anthropic-version": "2026-10-21"}


def request_json(url, headers, payload=None, *, timeout):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data, {"Content-Type": "application/json"} if data else {})
    for key, value in headers.items():
        request.add_unredirected_header(key, value)
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def read_http_reply(result, provider, limit):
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
    if stop not in complete:
        raise ResearchError(f"{PROVIDERS[provider]} stopped generation with reason {stop!r}.")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("Empty response")
    return answer.strip()


def http_chat(system, content, limit, temperature, schema):
    provider = config.MODEL_PROVIDER
    label = PROVIDERS.get(provider, provider)
    url, headers = http_settings()
    user = {"role": "user", "content": content}
    messages = [{"role": "system", "content": system}, user]
    if provider == "ollama":
        route = "/api/chat"
        payload = {"model": config.MODEL, "messages": messages, "stream": False,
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
        payload = {"model": config.MODEL, "system": system, "messages": [user], "max_tokens": limit}
        if schema:
            payload["output_config"] = {"format": {"type": "json_schema", "schema": schema}}

    for attempt in range(config.RETRIES + 1):
        try:
            result = request_json(url + route, headers, payload, timeout=config.TIMEOUT)
            return read_http_reply(result, provider, limit)
        except HTTPError as exc:
            with exc:
                detail = exc.read(1024).decode(errors="replace")
            for header in ("Authorization", "x-api-key"):
                if header in headers:
                    detail = detail.replace(headers[header].removeprefix("Bearer "), "[redacted]")
            reason = f"HTTP {exc.code}. {detail}".strip()
            if exc.code not in TRANSIENT_HTTP:
                raise ResearchError(f"{label} rejected the request for {config.MODEL}. {reason}") from exc
        except (OSError, HTTPException, ValueError, AttributeError, KeyError, IndexError, TypeError) as exc:
            reason = str(exc)
        if attempt < config.RETRIES:
            time.sleep(2 ** attempt)
    raise ResearchError(f"Check {label} at {url} and model {config.MODEL}. {reason}")


def cli_env():
    """Return the environment without credentials that would replace a CLI's saved account."""
    names = {"CODEX_API_KEY", "OPENAI_API_KEY", "RUNPOD_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}
    prefixes = ("ANTHROPIC_", "CLAUDE_CODE_USE_")
    return {key: value for key, value in os.environ.items()
            if key.upper() not in names and not key.upper().startswith(prefixes)}


def codex_session():
    executable = shutil.which("codex")
    if not executable:
        raise ResearchError("Install the Codex CLI, add it to PATH, and run codex login with ChatGPT.")
    env = cli_env()
    try:
        login = subprocess.run([executable, "login", "status"], env=env, capture_output=True,
                               timeout=STATUS_TIMEOUT)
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
            result = subprocess.run([*command, "-"], input=prompt.encode(), cwd=directory, env=env,
                                    capture_output=True, timeout=config.TIMEOUT)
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
                if isinstance(event, dict) and event.get("type") == "error":
                    detail = str(event.get("message", ""))[:1024]
            raise ResearchError(f"Codex generation failed. {detail or 'Check your CLI version, sign-in and usage limits.'}")
        answer = output.read_text(encoding="utf-8").strip() if output.exists() else ""
        if not answer:
            raise ResearchError("Codex returned an empty response.")
        return answer


def claude_code_session():
    executable = shutil.which("claude")
    if not executable:
        raise ResearchError("Install Claude Code, add claude to PATH, and run claude auth login.")
    env = cli_env()
    try:
        login = subprocess.run([executable, "auth", "status"], env=env, capture_output=True,
                               timeout=STATUS_TIMEOUT)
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
            process = subprocess.run(command, input=f"Research input:\n{content}".encode(), cwd=directory,
                                     env=env, capture_output=True, timeout=config.TIMEOUT)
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
        raise ResearchError("Claude Code returned an empty response.")
    return answer


def chat(system, content, limit, temperature, schema=None):
    if size(content) > available(system, limit):
        raise ResearchError("Prompt exceeds the configured context. Shorten the topic or increase CONTEXT.")
    if config.MODEL_PROVIDER == "codex":
        return codex_chat(system, content, limit, schema)
    if config.MODEL_PROVIDER == "claude-code":
        return claude_code_chat(system, content, limit, schema)
    return http_chat(system, content, limit, temperature, schema)


def model_status():
    provider = config.MODEL_PROVIDER
    label = PROVIDERS.get(provider, provider)
    status = {"provider": provider, "label": label, "model": model_name(), "url": "", "problem": ""}
    try:
        if provider == "codex":
            codex_session()
            return status
        if provider == "claude-code":
            claude_code_session()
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


def chat_json(system, content, limit, schema):
    """Return a JSON object, or None when the model cannot produce a usable one.

    Callers must have a fallback. Connection failures still raise.
    """
    try:
        reply = chat(system, content, limit, config.SUMMARY_TEMPERATURE, schema)
        fenced = re.fullmatch(r"```(?:json)?[ \t]*\n(.*?)\n```", reply, re.IGNORECASE | re.DOTALL)
        result = json.loads(fenced[1] if fenced else reply)
    except (LengthError, json.JSONDecodeError):
        return None
    return result if isinstance(result, dict) else None
