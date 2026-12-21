"""Small synchronous Ollama chat client."""
import json
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import config


class ResearchError(Exception):
    pass


def size(text):
    # Conservative estimate for byte-level tokenizers, including non-English text.
    return len(text.encode("utf-8"))


def available(system, limit):
    return config.CONTEXT - config.TEMPLATE_RESERVE - limit - size(system)


def chat(system, content, limit, temperature):
    if size(content) > available(system, limit):
        raise ResearchError("Prompt exceeds the configured context. Shorten the topic or increase CONTEXT.")
    payload = {
        "model": config.MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "stream": False,
        "options": {"num_ctx": config.CONTEXT, "num_predict": limit, "temperature": temperature},
    }
    request = Request(config.OLLAMA_URL + "/api/chat", json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
    for attempt in range(config.RETRIES + 1):
        try:
            with urlopen(request, timeout=config.TIMEOUT) as response:
                result = json.load(response)
            if not isinstance(result, dict) or not isinstance(result.get("message"), dict):
                raise ValueError("Missing response message")
            answer = result["message"].get("content")
            if not isinstance(answer, str) or not answer.strip() or result.get("done") is not True:
                raise ValueError("Empty or incomplete response")
            if result.get("done_reason") == "length":
                raise ResearchError(f"Generation hit the {limit}-token limit. Increase the stage limit in config.py.")
            return answer.strip()
        except HTTPError as exc:
            detail = exc.read(1024).decode(errors="replace")
            if exc.code == 404:
                raise ResearchError(f"Check the Ollama URL and installed model {config.MODEL}. {detail}") from exc
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise ResearchError(f"Ollama HTTP {exc.code}: {detail}") from exc
            reason = f"HTTP {exc.code}: {detail}"
        except (OSError, URLError, HTTPException, ValueError) as exc:
            reason = str(exc)
        if attempt < config.RETRIES:
            time.sleep(2 ** attempt)
    raise ResearchError(f"Check Ollama at {config.OLLAMA_URL} and model {config.MODEL}. {reason}")
