"""Bounded context management for discussion memory and final synthesis."""
import config
import prompts
from model_client import ResearchError, available, chat, size


def chunks(text, budget):
    data = text.encode()
    start = 0
    while len(data) - start > budget:
        prefix = data[start:start + budget].decode(errors="ignore")
        for sep in ("\n\n", "\n", ". ", " "):
            cut = prefix.rfind(sep)
            if cut >= len(prefix) // 2:
                prefix = prefix[:cut + len(sep)]
                break
        yield prefix
        start += size(prefix)
    if start < len(data):
        yield data[start:].decode()


def condense(topic, text, budget):
    if budget < 512:
        raise ResearchError("Insufficient space for notes. Shorten the topic or increase CONTEXT.")
    header = f"Topic: {topic}\nSource material:\n"
    capacity = available(prompts.NOTES, config.NOTES_TOKENS) - size(header) - 128
    if capacity < 1024:
        raise ResearchError("Insufficient context for compression.")
    while size(text) > budget:
        parts = []
        for part in chunks(text, capacity):
            if size(part) < 512:
                parts.append(part)
                continue
            target = min(budget, size(part) // 2, config.NOTES_TOKENS * 3)
            instruction = f"\nAim for at most {max(20, target // 7)} words."
            notes = chat(prompts.NOTES + instruction, header + part,
                         config.NOTES_TOKENS, config.SUMMARY_TEMPERATURE)
            parts.append(notes)
        reduced = "\n\n".join(parts)
        if size(reduced) >= size(text):
            raise ResearchError("Notes failed to shrink. Increase CONTEXT or use a more concise model.")
        text = reduced
    return text


def summarize(topic, transcript):
    """Return the guide body, without a title and with its citations unchecked."""
    header = f"Topic: {topic}\nSource material:\n"
    budget = available(prompts.SUMMARY, config.SUMMARY_TOKENS) - size(header)
    source = condense(topic, "\n\n".join(transcript), budget)
    body = chat(prompts.SUMMARY, header + source, config.SUMMARY_TOKENS,
                config.SUMMARY_TEMPERATURE)
    if body.startswith("# "):
        body = body.partition("\n")[2].strip()
    if not body:
        raise ResearchError("The model supplied no summary body.")
    return body
