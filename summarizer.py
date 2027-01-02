"""Bounded context management for discussion memory and final synthesis."""
import re

import config
import prompts
from model_client import ResearchError, available, chat, size

SOURCE_HEADING = r"(?i)\s*(?:#+|\*\*)\s*(?:Sources|References|Bibliography|Works cited|Citations)[\s:*#]*"
# A list item, unless it cites a source for something it says, or a bare marker, number or link.
SOURCE_ENTRY = r"\s*(?:(?:[-*+]|\d+[.)])\s+(?:\[S?\d+\])?(?!.*\[S\d)|\[S?\d+\]|\[[^\]]*\]\(|<?https?:)"


def print_progress(message):
    print(message, flush=True)


def code_lines(text):
    """Yield each line with "open", "in" or "close" if it belongs to a fenced code block, else ""."""
    mark = ""
    for line in text.splitlines(keepends=True):
        if mark:
            closed = re.fullmatch(rf"[\s>]*{mark[0]}{{{len(mark)},}}\s*", line)
            yield line, "close" if closed else "in"
            mark = "" if closed else mark
            continue
        # A fence can open inside a quote or list item. Backticks later in the line make it inline code.
        fence = re.match(r"[\s>]*(?:(?:[-*+]|\d{1,2}[.)])\s+)*(`{3,}(?=[^`]*$)|~{3,})", line)
        mark = fence[1] if fence else ""
        yield line, "open" if fence else ""


def drop_source_list(body):
    """Remove a closing list of sources, which would repeat the checked list the program adds."""
    lines = list(code_lines(body))
    for index, (line, code) in enumerate(lines):
        if not code and re.fullmatch(SOURCE_HEADING, line):
            rest = [text for text, _ in lines[index + 1:] if text.strip()]
            if all(re.match(SOURCE_ENTRY, text) for text in rest):
                return "".join(text for text, _ in lines[:index])
    return body


def chunks(text, budget):
    data = text.encode()
    start = 0
    while len(data) - start > budget:
        prefix = data[start:start + budget].decode(errors="ignore")
        for sep in ("\n\n", "\n", ". ", "。", " "):
            cut = prefix.rfind(sep)
            if cut >= len(prefix) // 2:
                prefix = prefix[:cut + len(sep)]
                break
        yield prefix
        start += size(prefix)
    if start < len(data):
        yield data[start:].decode()


def condense(topic, text, budget, progress=print_progress):
    """Fold text into notes that fit the budget, calling progress before every model call."""
    if budget < 512:
        raise ResearchError("Insufficient space for notes. Shorten the topic or raise RESEARCH_CONTEXT.")
    header = f"Topic: {topic}\nSource material:\n"
    capacity = available(prompts.NOTES, config.NOTES_TOKENS) - size(header) - 128
    if capacity < 1024:
        raise ResearchError("Insufficient context for compression. Raise RESEARCH_CONTEXT.")
    while size(text) > budget:
        parts = []
        pieces = list(chunks(text, capacity))
        for number, part in enumerate(pieces, 1):
            if size(part) < 512:
                parts.append(part)
                continue
            target = min(budget, size(part) // 2, config.NOTES_TOKENS * 3)
            instruction = f"\nAim for at most {max(20, target // 7)} words."
            progress("Condensing earlier material" + (f", part {number} of {len(pieces)}" if len(pieces) > 1 else ""))
            notes = chat(prompts.NOTES + instruction, header + part,
                         config.NOTES_TOKENS, config.SUMMARY_TEMPERATURE)
            # One part that failed to shrink need not end the run while the others make room.
            parts.append(min(part, notes, key=size))
        reduced = "\n\n".join(parts)
        if size(reduced) >= size(text):
            raise ResearchError("Notes failed to shrink. Raise RESEARCH_CONTEXT or use a more concise model.")
        text = reduced
    return text


def guide_text(reply):
    """Drop an enclosing code fence, a title and a closing list of sources."""
    body = reply.strip()
    fenced = re.match(r"```(?:markdown|md)[ \t]*\n", body, re.I)
    if fenced:
        body = body[fenced.end():]
        if len(re.findall(r"(?m)^[ \t]*```", body)) % 2:
            body = re.sub(r"\n[ \t]*```\s*$", "", body)
    elif re.fullmatch(r"```[ \t]*\n(?:(?!```).*\n)+```", body):
        body = body[3:-3]
    body = body.strip()
    if re.match(r"#[ \t]", body):
        body = body.partition("\n")[2]
    return drop_source_list(body).strip()


def summarize(topic, transcript, progress=print_progress):
    """Return the guide body, without a title and with its citations unchecked."""
    header = f"Topic: {topic}\nSource material:\n"
    budget = available(prompts.SUMMARY, config.SUMMARY_TOKENS) - size(header)
    source = condense(topic, "\n\n".join(transcript), budget, progress)
    progress("Writing the guide")
    body = guide_text(chat(prompts.SUMMARY, header + source, config.SUMMARY_TOKENS,
                           config.SUMMARY_TEMPERATURE))
    if not body:
        raise ResearchError("The model supplied no summary body.")
    return body
