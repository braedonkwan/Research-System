"""Check a guide's citations against the retrieved text and list its sources."""
import re
import unicodedata
from difflib import SequenceMatcher

import config
import prompts
from model_client import available, chat_json, size
from sources import rank

MARKER = r"\[S\d+\]"
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object",
        "properties": {"claim": {"type": "integer"}, "supported": {"type": "boolean"},
                       "quote": {"type": "string"}},
        "required": ["claim", "supported", "quote"],
        "additionalProperties": False,
    }}},
    "required": ["verdicts"],
    "additionalProperties": False,
}


# A sentence ends at punctuation, optionally followed by its own markers.
SENTENCE_END = rf"[.!?](?:\s*{MARKER})*\s+(?![a-z\[])"
LIST_PREFIX = r"^\s*(?:[-*+>]|\d+[.)])\s+"


def normalize(body):
    """Rewrite grouped markers such as [S1, S2] as [S1][S2]."""
    return re.sub(r"\[\s*S\d+(?:\s*[,;]\s*S\d+)+\s*\]",
                  lambda match: "".join(f"[{item}]" for item in re.findall(r"S\d+", match.group())), body)


def find_claims(body):
    """Locate each run of markers and the sentence it follows."""
    claims = []
    for match in re.finditer(rf"[ \t]*{MARKER}(?:[ \t]*{MARKER})*", body):
        line = body[body.rfind("\n", 0, match.start()) + 1:match.start()]
        starts = [end.end() for end in re.finditer(SENTENCE_END, line)]
        text = re.sub(rf"\s*{MARKER}", "", line[starts[-1] if starts else 0:])
        text = re.sub(LIST_PREFIX, "", text).strip()
        ids = list(dict.fromkeys(int(number) for number in re.findall(r"\d+", match.group())))
        claims.append({"span": match.span(), "text": text, "ids": ids})
    return claims


def find_uncited(body):
    """Locate prose sentences without a marker, and where a citation would go."""
    claims = []
    offset = 0
    fenced = False
    for line in body.splitlines(keepends=True):
        begin, offset = offset, offset + len(line)
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced or re.match(r"\s*(?:#|\||\$\$)", line):
            continue
        prefix = re.match(LIST_PREFIX, line)
        start = prefix.end() if prefix else 0
        for end in [match.end() for match in re.finditer(SENTENCE_END, line)] + [len(line)]:
            sentence = line[start:end].rstrip()
            closing = re.search(r"\.[\"'”’)*_]*$", sentence)
            # Questions, lead-ins and fragments are not statements that a source can confirm.
            if closing and len(words(sentence)) >= 6 and not re.search(MARKER, sentence):
                position = begin + start + closing.start()
                claims.append({"span": (position, position), "text": sentence.strip(), "ids": []})
            start = max(start, end)
    return claims


def words(text):
    return re.findall(r"\w+", text.lower())


def numbers(text):
    found = re.findall(r"(?<![\w.])\d[\d,]*(?:\.\d+)?", unicodedata.normalize("NFKC", text))
    return {number.replace(",", "") for number in found}


def find_quote(quote, passages):
    """Return the passage the quote really occurs in, allowing small copying slips."""
    wanted = words(quote)
    if len(wanted) < 4:
        return None
    for passage in passages:
        blocks = SequenceMatcher(None, wanted, words(passage), autojunk=False).get_matching_blocks()
        # Count only runs of three or more words, so scattered common words do not match.
        if sum(block.size for block in blocks if block.size >= 3) >= 0.8 * len(wanted):
            return passage
    return None


def supported(source, claims):
    """Map each claim the source supports to its quote and the passage containing it."""
    print(f"  Checking {len(claims)} statement(s) against {source['title']}", flush=True)
    confirmed = {}
    room = available(prompts.VERIFY, config.VERIFY_TOKENS)
    for start in range(0, len(claims), config.CLAIMS_PER_CHECK):
        batch = claims[start:start + config.CLAIMS_PER_CHECK]
        listing = "\n\nClaims:\n" + "\n".join(f"{number}. {text}" for number, text in enumerate(batch, 1))
        header = f"Source: {source['title']}\n"
        remaining = room - size(listing) - size(header)
        excerpts = []
        for index in rank(" ".join(batch), source["passages"]):
            passage = source["passages"][index]
            if size(passage) + 2 <= remaining:
                excerpts.append(passage)
                remaining -= size(passage) + 2
        if not excerpts:
            continue
        answer = chat_json(prompts.VERIFY, header + "\n\n".join(excerpts) + listing,
                           config.VERIFY_TOKENS, VERDICT_SCHEMA) or {}
        verdicts = answer.get("verdicts")
        for verdict in verdicts if isinstance(verdicts, list) else []:
            if not isinstance(verdict, dict) or verdict.get("supported") is not True:
                continue
            number, quote = verdict.get("claim"), verdict.get("quote")
            if not isinstance(number, int) or not 1 <= number <= len(batch) or not isinstance(quote, str):
                continue
            claim = batch[number - 1]
            passage = find_quote(quote, excerpts)
            # A real quote does not excuse a figure the source never gives.
            if passage and numbers(claim) <= numbers(passage):
                confirmed[claim] = {"quote": quote.strip(), "passage": passage}
    return confirmed


def confirm(claims, sources):
    """Map (claim text, source id) to evidence, for cited sources and then for likelier ones."""
    evidence = {}

    def check(pairs):
        for source in sources:
            texts = list(dict.fromkeys(text for text, number in pairs if number == source["id"] and text))
            if texts:
                found = supported(source, texts)
                evidence.update({(text, source["id"]): match for text, match in found.items()})

    check([(claim["text"], number) for claim in claims for number in claim["ids"]])
    # Statements without a confirmed source may match another passage already retrieved.
    passages = [(source["id"], passage) for source in sources for passage in source["passages"]]
    retries = []
    for claim in claims:
        if any((claim["text"], number) in evidence for number in claim["ids"]):
            continue
        for index in rank(claim["text"], [passage for _, passage in passages]):
            if passages[index][0] not in claim["ids"]:
                claim["ids"].append(passages[index][0])
                retries.append((claim["text"], passages[index][0]))
                break
    check(retries)
    return evidence


def finish(body, sources):
    """Keep only confirmed citations, then append sources and claims to check.

    Returns the text, one entry per citation in reading order, and the totals.
    """
    body = normalize(body)
    cited = find_claims(body)
    marked = {claim["text"] for claim in cited}
    claims = sorted(cited + find_uncited(body), key=lambda claim: claim["span"])
    known = {source["id"]: source for source in sources}
    evidence = confirm(claims, sources)
    order = []
    citations = []
    doubtful = []
    pieces = []
    position = 0
    for claim in claims:
        links = ""
        for number in claim["ids"]:
            match = evidence.get((claim["text"], number))
            if match:
                if number not in order:
                    order.append(number)
                citations.append({"number": order.index(number) + 1, "source": number, **match})
                links += f"[[{citations[-1]['number']}]]({known[number]['url']})"
        start, end = claim["span"]
        pieces += [body[position:start], " " + links if links else ""]
        position = end
        if not links and claim["text"] in marked and claim["text"] and claim["text"] not in doubtful:
            doubtful.append(claim["text"])
    body = "".join(pieces) + body[position:]
    texts = {claim["text"] for claim in claims if claim["text"]}
    check = {"statements": len(texts), "confirmed": len({text for text, _ in evidence})}
    if doubtful:
        body += ("\n\n## Claims to check\n\nThe text retrieved for these statements did not confirm them. "
                 "They may still be correct.\n\n" + "\n".join(f"- {text}" for text in doubtful))
    body += "\n\n## Sources\n\n"
    if order:
        for position, number in enumerate(order, 1):
            title = re.sub(r"([\[\]\\*_`<>])", r"\\\1", known[number]["title"])
            url = known[number]["url"]
            if url.startswith("#pdf-"):
                # PDF citations jump to a local reference without exposing a filesystem path.
                reference = f'<a id="{url[1:]}"></a>{title}'
            else:
                reference = f"[{title}]({url})"
            body += f"{position}. {reference}. {known[number]['kind']}.\n"
        body += (f"\n{check['confirmed']} of {check['statements']} statements were matched to a passage in a "
                 "source and carry its number. The rest come from the model's own knowledge or were not confirmed.")
    else:
        body += "No statement here was confirmed against a source. This guide rests on the model's own knowledge."
    return body, citations, check
