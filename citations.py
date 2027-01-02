"""Check a guide's citations against the retrieved text and list its sources."""
import re
import unicodedata
from difflib import SequenceMatcher

import config
import prompts
from model_client import available, chat_json, size
from sources import rank
from summarizer import code_lines, print_progress

MARKER = r"\[S\d{1,6}\]"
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

# A sentence ends at punctuation, optionally followed by closing marks and its own markers.
CLOSING = r"[\"'”’»」』)*_]*"
SENTENCE_END = (rf"(?<!\b[Nn]o(?=\.\s\d))[.!?]{CLOSING}(?:(?:\s*{MARKER})+{CLOSING})?(?:\s+(?!\s|[a-z]|{MARKER})|$)"
                rf"|[。！？]{CLOSING}(?:\s*{MARKER})*\s*")
# The full stop after these words and after initials ends no sentence, and neither does the one in "No. 5".
ABBREVIATION = (r"\b(?:dr|mrs?|ms|prof|st|figs?|eqs?|refs?|secs?|ch|vols?|pp|al|vs|cf|ca|approx|etc|jr|sr|inc"
                r"|e\.g|i\.e|[a-z])$")
LIST_PREFIX = r"^\s*(?:>\s*)*(?:(?:[-*+]|\d{1,2}[.)]|#+)\s+)?"

# Scripts written without spaces, where each character is compared like a word.
UNSPACED = "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
LETTER = rf"(?:[^\W_{UNSPACED}]|[\u0300-\u036f])"
WORD = rf"[{UNSPACED}]|{LETTER}+(?:['’]{LETTER}+)*"
# A copied quote may gain or lose these words. Any other change could alter what it says.
MINOR = set("a an the this that these those it its which and of also then thus however".split())
NEGATION = (r"(?i)\b(?:not|no|never|none|nobody|nothing|cannot|neither|nor|without|hardly|fail(?:s|ed)?)\b"
            r"(?!\s+(?:doubt|only)\b)|n['’]t\b|不(?![仅僅但])|[没沒无無未]|非(?!常)")
CLAUSE_START = r"[.,;:!?()。，；：！？]|\b(?:but|because|when|while|although|though|whereas)\b"
DENIED = (r"(?i)\W*(?:is|are|was|were|has been|have been)\s+(?:\w+\s+)?"
          r"(?:false|untrue|incorrect|wrong|a myth|disproved|refuted|rejected)\b")

SUPERSCRIPTS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
UNITS = set("m dm cm mm km nm μm s ft".split())
# Reference numbers that a paper puts inside its sentences.
REFERENCE = r"\[\d{1,3}(?:\s*[,;–-]\s*\d{1,3})*\]"
FORGED = r"(?<![ \t])[ \t]*\[\[\d+\]\]\([^)\s]*\)"
INLINE_CODE = r"(?<!`)(`+)(?!`).{1,2000}?(?<!`)\2(?!`)|\$[^$\n]*\$|\\\(.{1,2000}?\\\)|\\\[.{1,2000}?\\\]"
# A copied reference ends a phrase. Mid-sentence, as in "the set contains [5] elements", it may be content.
COPIED = r"(?:(?<=[.,;:])|(?<![ \t])[ \t]+)(?:\[\d{1,3}\][ \t]*(?=\[\d))*\[\d{1,3}\](?=[.,;:!?)]|\s+[A-Z]|\s*$)"


def normalize(body):
    """Write every marker as [S1] and remove numbers that only look like checked citations."""
    body = re.sub(FORGED, " ", body)

    def drop_copied(match):
        assigned = match.string[max(0, match.start() - 1):match.start()] == "="
        return match.group() if match.group(1) or assigned else ""

    # Papers number their own references, and a model can copy them. Code and formulas keep their brackets.
    pieces = []
    position = 0
    for kind, start, end in blocks(body):
        block = body[start:end]
        if kind not in ("code", "formula"):
            block = re.sub(rf"(?s)({INLINE_CODE})|{COPIED}", drop_copied, block)
        pieces += [body[position:start], block]
        position = end
    body = "".join(pieces) + body[position:]
    body = re.sub(r"\[\s*S\d{1,6}(?:[\s,;&–-]|and\b|pp?\.|pages?\b|S?\d)*\]",
                  lambda match: "".join(f"[{item}]" for item in re.findall(r"S\d{1,6}\b", match.group())), body)
    body = re.sub(rf"\[({MARKER})\]", r"\1", body)
    body = re.sub(rf"({MARKER})\((?:https?:|#)[^)\s]*\)", r"\1", body)
    body = re.sub(rf"({MARKER}),\s*(?={MARKER})", r"\1", body)
    return re.sub(FORGED, " ", body)  # Removing a number can complete another forged link.


def blocks(body):
    """Yield the kind and span of each paragraph, list item, heading, table row, formula and code block."""
    kind = start = None
    end = offset = 0
    formula_end = 0
    for line, code in code_lines(body):
        begin, offset = offset, offset + len(line)
        if code in ("in", "close") or begin < formula_end:
            end = offset
            if code == "close":
                yield kind, start, end
                kind = None
            continue
        formula = re.match(r"\s*(?:\$\$|\\\[)", line)
        if formula and not code:
            # An opening mark that is never closed must not hide the rest of the guide.
            closing = body.find("$$" if "$$" in formula.group() else "\\]", begin + formula.end())
            formula_end = max(closing, 0)
        found = ("code" if code else "" if not line.strip(" \t\r\n>") else "heading" if re.match(r"\s*#", line)
                 else "row" if re.match(r"\s*\|", line) else "formula" if formula else "text")
        new_item = re.match(r"\s*(?:>\s*)*(?:[-*+]|\d{1,2}[.)])\s", line)
        if kind and (found != "text" or kind != "text" or new_item):
            yield kind, start, end
            kind = None
        if found and not kind:
            kind, start = found, begin
        end = offset
    if kind:
        yield kind, start, end


def sentences(text):
    """Return the span of each sentence, including the markers that follow it."""
    ends = [match.end() for match in re.finditer(SENTENCE_END, text)
            if text[match.start()] != "." or not re.search(ABBREVIATION, text[max(0, match.start() - 12):match.start()], re.I)]
    ends = sorted({*ends, len(text)})
    return list(zip([0, *ends], ends))


def statement(text):
    """Return a sentence as one line without markers or list, quote and table syntax."""
    text = re.sub(rf"(?<!\s)\s*{MARKER}|{MARKER}", "", text)
    text = re.sub(r"(?<!\s)\s*\n[\s>]*", " ", re.sub(LIST_PREFIX, "", text)).strip()
    if text.startswith("|"):
        text = text.strip("| ")
    return text.replace("**", "") if text.count("**") % 2 else text


def find_claims(body):
    """Locate each run of markers and the sentence it follows."""
    claims = []
    for kind, start, end in blocks(body):
        block = body[start:end]
        # A cell means little without the rest of its row, so a row counts as one sentence.
        spans = sentences(block) if kind in ("text", "heading") else [(0, len(block))]
        complete = {}
        for match in re.finditer(rf"(?<![ \t])[ \t]*{MARKER}(?:[ \t]*{MARKER})*", block):
            first, last = next(span for span in spans if match.start() < span[1])
            # Runaway output is taken whole, since rebuilding it for every marker would take minutes.
            text = statement(block[first:match.start()]) if match.start() - first < 1500 else ""
            if length(text) < 3:
                # "According to [S1], ..." says nothing until the sentence is complete.
                if first not in complete:
                    complete[first] = statement(block[first:last])
                text = complete[first]
            ids = list(dict.fromkeys(int(number) for number in re.findall(r"\d+", match.group())))
            claims.append({"span": (start + match.start(), start + match.end()),
                           "text": "" if kind == "code" else text, "ids": ids})
    return claims


def find_uncited(body):
    """Locate prose sentences without a marker, and where a citation would go."""
    claims = []
    for kind, start, end in blocks(body):
        if kind != "text":
            continue
        for first, last in sentences(body[start:end]):
            sentence = body[start + first:start + last].rstrip()
            closing = re.search(rf"[.。]{CLOSING}$", sentence)
            text = statement(sentence)
            # Questions, lead-ins and fragments are not statements that a source can confirm.
            if closing and length(text) >= 6 and not re.search(MARKER, sentence):
                position = start + first + closing.start()
                claims.append({"span": (position, position), "text": text, "ids": []})
    return claims


def tokens(text):
    """Return each word in a comparable form with its span."""
    return [(unicodedata.normalize("NFKC", match.group()).lower().replace("’", "'"), *match.span())
            for match in re.finditer(WORD, text)]


def words(text):
    return [word for word, _, _ in tokens(text)]


def length(text):
    # Two characters are about one word in scripts without spaces.
    return sum(0.5 if re.match(f"[{UNSPACED}]", word) else 1 for word in words(text))


def plain_figures(text):
    """Write figures one way, so that 1,200 is 1200 and 10³ is 10^3 rather than 103."""
    text = re.sub(f"[{''.join(map(chr, SUPERSCRIPTS))}]+",
                  lambda match: "^" + match.group().translate(SUPERSCRIPTS), text)
    text = re.sub(r"(?<=\d)(?:,|\u2009|\u202f)(?=\d{3}(?!\d))", "", text)
    text = re.sub(rf"(?<=\d)(?=[¼-¾⅐-⅞])|(?<=[{UNSPACED}])|(?=[{UNSPACED}])", " ", text)
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    text = re.sub(r"\d", lambda match: str(unicodedata.decimal(match.group())), text)
    text = re.sub(r"(?<![\w)\]%°])(?<!\d\s)–(?=\.?\d)", "-", text)
    # A superscript with nothing before it is a mass number, as in ²³⁵U. After punctuation it is a footnote.
    text = re.sub(r"(?<![\w)\]}%°.,;:!?\"'”’])\^(?=\d)", " ", text)
    return re.sub(r"\^\{([^{}]*)\}", r"^\1", re.sub(r"(?i)\bminus\s+(?=\d)", "-", text))


def numbers(text):
    """Return the figures in a text, with signs and exponents."""
    found = set()
    for base, power, number in re.findall(
            r"([^\W\d_]+)\^([-+]?\d+)|((?:(?<![\w.^)\]%°-])-)?(?<![\w.^])(?:\d+(?:\.\d+)?|\.\d+)(?:\^[-+]?\d+)?)",
            plain_figures(text)):
        if number:
            found.add(re.sub(r"^(-?)\.", r"\g<1>0.", number).replace("+", ""))
        elif base not in UNITS:
            found.add(f"{base[-1]}^{power}".replace("+", ""))
    return found


def figures_in(wanted, text):
    """Return the wanted figures that the text gives."""
    flat = plain_figures(text)
    found = wanted & numbers(text)
    for figure in wanted - found:
        # Wikipedia and PDF text lose superscripts, leaving 2×10^30 as 2×1030. Alone, 103 is just a number.
        before = "" if re.search(r"^[^\W\d]|\^-", figure) else r"(?<=[×x*·])\s*"
        if "^" in figure and re.search(rf"{before}(?<![\d.]){re.escape(figure.replace('^', ''))}(?!\d)", flat):
            found.add(figure)
    return found


def powers(text):
    """Map each unit to its exponents, ignoring signs because m⁻³ and /m³ say the same."""
    found = {}
    pattern = rf"(?<![^\W\d_])({'|'.join(UNITS)})(?:\^[-+]?|-)?(\d)(?![\d.]*\d)"
    for unit, power in re.findall(pattern, plain_figures(text)):
        found.setdefault(unit, set()).add(power)
    return found


def figures_agree(claim, quote, passage):
    """Tell whether the source gives every figure in the claim and the quote contradicts none."""
    quote, passage = (re.sub(REFERENCE, " ", text) for text in (quote, passage))
    figures = numbers(claim)
    given = powers(passage)
    return (figures_in(figures, passage) == figures
            and (not figures or figures_in(figures, quote) == figures or numbers(quote) <= figures)
            and all(exponents <= given.get(unit, exponents) for unit, exponents in powers(claim).items()))


def slip(copied, original):
    """Tell whether two differing stretches of a quote and its source say the same thing."""
    if re.search(r"\d", "".join(copied + original)):
        return False
    if "".join(copied) == "".join(original):
        return True  # Text from a PDF can split a word, as in "accumu- lates".
    left, right = ([word for word in stretch if word not in MINOR] for stretch in (copied, original))
    pairs = [sorted(pair, key=len) for pair in zip(left, right)]
    return len(left) == len(right) and all(
        len(short) >= 4 and longer.startswith(short) and len(longer) - len(short) <= 2 for short, longer in pairs)


def occurrences(wanted, found):
    """Yield the word ranges where the quote occurs, exactly or else with small copying slips."""
    exact = [start for start in range(len(found) - len(wanted) + 1) if found[start:start + len(wanted)] == wanted]
    if exact:
        yield from ((start, start + len(wanted)) for start in exact)
        return
    runs = SequenceMatcher(None, wanted, found, autojunk=False).get_matching_blocks()
    # Count only runs of three or more words, so scattered common words do not match.
    runs = [run for run in runs if run.size >= 3]
    if sum(run.size for run in runs) < 0.8 * len(wanted):
        return
    low = max(0, runs[0].b - runs[0].a - 2)
    high = runs[-1].b + len(wanted) - runs[-1].a + 2
    changes = SequenceMatcher(None, wanted, found[low:high], autojunk=False).get_opcodes()
    # Source words before and after the quote are not part of it.
    while changes and changes[0][0] == "insert":
        del changes[0]
    while changes and changes[-1][0] == "insert":
        del changes[-1]
    if all(kind == "equal" or slip(wanted[a:b], found[low + c:low + d]) for kind, a, b, c, d in changes):
        yield low + changes[0][3], low + changes[-1][4]


def find_quote(quote, passages):
    """Return the quote as the source words it and the passage it occurs in, or None."""
    if length(quote) < 4:
        return None
    # Blank out reference numbers, which a copied quote may leave out, without moving the words.
    wanted = words(re.sub(REFERENCE, " ", quote))
    for passage in passages:
        found = tokens(re.sub(REFERENCE, lambda match: " " * len(match.group()), passage))
        for first, last in occurrences(wanted, [word for word, _, _ in found]):
            start, end = found[first][1], found[last - 1][2]
            # A quote that leaves out the "not" before it, or "is false" after it, reverses its source.
            clause = re.split(CLAUSE_START, passage[:start], flags=re.I)[-1]
            if not re.search(NEGATION, clause) and not re.match(DENIED, passage[end:]):
                return passage[start:end], passage
    return None


def supported(source, claims, progress=print_progress):
    """Map each claim the source supports to its quote and the passage containing it."""
    confirmed = {}
    room = available(prompts.VERIFY, config.VERIFY_TOKENS)
    for start in range(0, len(claims), config.CLAIMS_PER_CHECK):
        batch = claims[start:start + config.CLAIMS_PER_CHECK]
        listing = "\n\nClaims:\n" + "\n".join(f"{number}. {text}" for number, text in enumerate(batch, 1))
        header = f"Source: {source['title']}\n"
        remaining = room - size(listing) - size(header)
        excerpts = []
        order = rank(" ".join(batch), source["passages"])
        # A passage in another language or script may share no term with the claims.
        for index in order + [index for index in range(len(source["passages"])) if index not in order]:
            passage = source["passages"][index]
            if size(passage) + 2 <= remaining:
                excerpts.append(passage)
                remaining -= size(passage) + 2
        if not excerpts:
            continue
        progress(f"Checking {len(batch)} statement{'s' * (len(batch) > 1)} against {source['title']}")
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
            match = find_quote(quote, excerpts)
            if not match:
                continue
            quote, passage = match
            # A real quote does not excuse a figure the source never gives, nor one the quote contradicts.
            if figures_agree(claim, quote, passage):
                confirmed[claim] = {"quote": quote, "passage": passage}
    return confirmed


def confirm(claims, sources, progress=print_progress):
    """Map (claim text, source id) to evidence, for cited sources and then for likelier ones."""
    evidence = {}

    def check(pairs):
        for source in sources:
            texts = list(dict.fromkeys(text for text, number in pairs if number == source["id"] and text))
            if texts:
                found = supported(source, texts, progress)
                evidence.update({(text, source["id"]): match for text, match in found.items()})

    check([(claim["text"], number) for claim in claims for number in claim["ids"]])
    found = {}
    for text, number in evidence:
        found.setdefault(text, []).append(number)
    # Statements without a confirmed source may match another passage already retrieved.
    passages = [(source["id"], passage) for source in sources for passage in source["passages"]]
    retries = []
    for claim in claims:
        if any((claim["text"], number) in evidence for number in claim["ids"]):
            continue
        if claim["text"] in found:
            # The same sentence was confirmed elsewhere in the guide.
            claim["ids"] = found[claim["text"]]
            continue
        for index in rank(claim["text"], [passage for _, passage in passages]):
            if passages[index][0] not in claim["ids"]:
                claim["ids"].append(passages[index][0])
                retries.append((claim["text"], passages[index][0]))
                break
    check(retries)
    return evidence


def finish(body, sources, progress=print_progress):
    """Keep only confirmed citations, then append sources and claims to check.

    Returns the text, one entry per citation in reading order, and the totals. Progress is
    called with a message before every model call and may raise to stop the work.
    """
    body = normalize(body.encode("utf-8", "replace").decode())
    cited = find_claims(body)
    marked = {claim["text"] for claim in cited}
    claims = sorted(cited + find_uncited(body), key=lambda claim: claim["span"])
    known = {source["id"]: source for source in sources}
    evidence = confirm(claims, sources, progress)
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
            title, kind = (re.sub(r"([\[\]\\*_`<>])", r"\\\1", known[number][key]) for key in ("title", "kind"))
            url = known[number]["url"]
            if url.startswith("#pdf-"):
                # PDF citations jump to a local reference without exposing a filesystem path.
                reference = f'<a id="{url[1:]}"></a>{title}'
            else:
                reference = f"[{title}]({url})"
            body += f"{position}. {reference}. {kind}.\n"
        body += (f"\n{check['confirmed']} of {check['statements']} statements were matched to a passage in a "
                 "source and carry its number. The rest come from the model's own knowledge or were not confirmed.")
    else:
        body += "No statement here was confirmed against a source. This guide rests on the model's own knowledge."
    return body, citations, check
