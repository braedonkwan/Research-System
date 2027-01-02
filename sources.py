"""Find passages in attached PDFs, Wikipedia articles and journal abstracts."""
from collections import Counter
from email.utils import parsedate_to_datetime
from functools import lru_cache
import html
from http.client import HTTPException
from itertools import zip_longest
import json
import math
import re
import sys
from threading import Thread
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import config
import pdfs
from model_client import size
from summarizer import chunks

BACK_MATTER = {"see also", "references", "notes", "further reading", "external links",
               "bibliography", "citations", "sources", "footnotes"}
# Enough letters must remain that metal and meter, mother and moth, or Andes and "and" stay apart.
ENDING = re.compile("([a-z]{4,}?)(?:ational|ations?|ated|ates?|ating|ative|ions?|ments?|ings?|ive|es|ed|ism|ium|ity|is|e|o)$|"
                    "([a-z]{5,}?)(?:etic|etical|esis|ical|ics?|ious|ous|ine|ers?|ial|als?|ary|ly|ia|a|y|i)$")
# One bad record should not cost the rest of the results.
MALFORMED = (KeyError, IndexError, TypeError, AttributeError, ValueError)


def stem(word):
    """Crudely strip English endings, so that slide and sliding, or nation and national, share a term."""
    while True:
        match = ENDING.match(word)
        shorter = match[1] or match[2] if match else word
        if word.endswith("ies") and len(word) > 4:
            shorter = word[:-3] + "y"
        elif not match or not re.search("[aeiouy]", shorter):
            shorter = re.sub("(?<=[a-z]{2}[a-rt-z])s$", "", word)
        shorter = re.sub(r"([^\W\daeiou])\1$", r"\1", shorter)
        if shorter == word:
            return word
        word = shorter


@lru_cache(maxsize=4096)
def terms(text):
    # Cached because checking a guide ranks the same passages once per statement.
    return tuple(stem(word) for word in pdfs.words(text))


@lru_cache(maxsize=256)
def query_terms(text):
    """Return the terms worth matching, keeping stop words only when there is nothing else."""
    found = pdfs.words(text)
    kept = [word for word in found if word not in pdfs.STOP_WORDS] or found
    return tuple(dict.fromkeys(map(stem, kept)))


def rank(query, passages):
    """Order passage indexes by BM25 relevance, dropping those that share no term."""
    documents = [Counter(terms(passage)) for passage in passages]
    average = sum(sum(doc.values()) for doc in documents) / max(1, len(documents)) or 1
    scores = {}
    for term in query_terms(query):
        matches = sum(term in doc for doc in documents)
        weight = math.log(1 + (len(documents) - matches + 0.5) / (matches + 0.5))
        for index, doc in enumerate(documents):
            if term in doc:
                length = 0.25 + 0.75 * sum(doc.values()) / average
                scores[index] = scores.get(index, 0) + weight * doc[term] * 2.5 / (doc[term] + 1.5 * length)
    return sorted(scores, key=lambda index: (-scores[index], index))


def get_json(url, parameters):
    return fetch(url + "?" + urlencode(parameters))


# Services that kept failing, with the time to try them again, so that later searches do not wait for them too.
resting = {}


# Rounds on one topic keep finding the same articles. Failures raise, so they are not cached.
@lru_cache(maxsize=32)
def fetch(url):
    """Load JSON, retrying failures that tend to pass. Callers share the result, so must not alter it."""
    request = Request(url, headers={"User-Agent": "research-cli/1.0"})
    if time.monotonic() < resting.get(request.host, 0):
        raise OSError("It kept failing a moment ago, so this search skipped it.")
    waited = 0
    for attempt in range(config.RETRIES + 1):
        wait = 5 * 2 ** attempt
        try:
            with urlopen(request, timeout=config.SEARCH_TIMEOUT) as response:
                data = json.load(response)
            # Wikipedia reports a busy search backend in an ordinary 200 response.
            error = data.get("error") if isinstance(data, dict) else None
            if not error:
                return data
            failure = ValueError(error.get("info") or error)
            passing = re.search("busy|ratelimit|maxlag|internal", str(error.get("code")))
        except HTTPError as exc:
            failure = exc
            passing = exc.code == 429 or exc.code >= 500
            # Both services ask rate-limited clients to wait before trying again.
            wait = retry_after(exc.headers.get("Retry-After", ""), wait)
        except (OSError, HTTPException) as exc:
            failure = exc
            # One retry, because each timeout is long. A failed name lookup usually means no connection.
            passing = attempt == 0 and isinstance(getattr(exc, "reason", exc),
                                                  (TimeoutError, ConnectionError, HTTPException))
            wait = 1
        waited += wait
        if not passing or attempt == config.RETRIES or waited > config.SEARCH_MAX_WAIT:
            if passing or attempt:
                resting[request.host] = time.monotonic() + config.SEARCH_REST
            raise failure
        time.sleep(wait)


def retry_after(value, default):
    """Read a Retry-After header, which holds either seconds or a date."""
    if value.isdecimal():
        return int(value)
    try:
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (TypeError, ValueError):
        return default


def article_text(extract):
    """Drop headings and everything from the first reference section onward."""
    lines = []
    for line in extract.splitlines():
        heading = re.fullmatch(r"\s*(=+)\s*(.+?)\s*\1\s*", line)
        if not heading:
            lines.append(line)
        elif heading.group(2).lower() in BACK_MATTER:
            break
    return "\n".join(lines)


def search_wikipedia(query):
    common = {"action": "query", "format": "json", "formatversion": 2}
    # Ask for spare hits to replace pages that turn out to be unusable.
    found = get_json(config.WIKIPEDIA_URL, {**common, "list": "search", "srsearch": query,
                                            "srlimit": config.WIKIPEDIA_RESULTS * 2})
    results = []
    failure = None
    for hit in found["query"]["search"]:
        if len(results) == config.WIKIPEDIA_RESULTS:
            break
        try:
            page = get_json(config.WIKIPEDIA_URL, {
                **common, "prop": "extracts|info|pageprops", "ppprop": "disambiguation", "explaintext": 1,
                "inprop": "url", "pageids": hit["pageid"]})["query"]["pages"][0]
            # A disambiguation page only lists links to other articles.
            if "disambiguation" not in page.get("pageprops", {}):
                results.append({"title": page["title"], "url": page["canonicalurl"], "kind": "Wikipedia",
                                "text": article_text(page["extract"])})
        except MALFORMED as exc:
            failure = exc
        except (OSError, HTTPException) as exc:
            failure = exc
            break
    if failure and not results:
        raise failure
    return results


def search_crossref(query):
    found = get_json(config.CROSSREF_URL, {
        "query.bibliographic": query, "rows": config.CROSSREF_RESULTS,
        "filter": "has-abstract:true,type:journal-article",
        "select": "title,DOI,abstract,issued,container-title"})
    wanted = set(query_terms(query))
    results = []
    for item in found["message"]["items"]:
        try:
            title = plain((item.get("title") or [""])[0])
            text = re.sub(r"^(?:Abstract|ABSTRACT)\b[\s.:]*", "", plain(item.get("abstract", "")))
            # Crossref matches loosely, so require most of the query to appear.
            overlap = wanted & set(terms(title + " " + text))
            if not title or re.match(r"\W*(retract|withdrawn)", title, re.I) or len(overlap) * 3 < len(wanted) * 2:
                continue
            year = (((item.get("issued") or {}).get("date-parts") or [[]])[0] or [None])[0]
            journal = plain((item.get("container-title") or ["Journal article"])[0])
            results.append({"title": title, "url": "https://doi.org/" + quote(item["DOI"], safe="/"),
                            "kind": f"{journal}, {year}, abstract" if year else f"{journal}, abstract",
                            "text": text})
        except MALFORMED:
            continue
    return results


def plain(markup):
    # Crossref abstracts are often escaped twice.
    text = html.unescape(html.unescape(markup))
    return " ".join(re.sub(r"</?[a-zA-Z][^<>]*>", " ", text).split())


def search(query):
    """Ask both services at once. Wikipedia results always come first."""
    found = {}

    def ask(name, provider):
        try:
            found[name] = provider(query)
        except Exception as exc:
            found[name] = exc

    workers = [Thread(target=ask, args=service, daemon=True)
               for service in (("Wikipedia", search_wikipedia), ("Crossref", search_crossref))]
    for worker in workers:
        worker.start()
    for worker in workers:
        # Windows delivers Ctrl+C only between waits.
        while worker.is_alive():
            worker.join(0.1)
    results = []
    for name in ("Wikipedia", "Crossref"):
        if isinstance(found[name], Exception):
            print(f"  {name} search failed: {found[name]}", file=sys.stderr, flush=True)
        else:
            results += found[name]
    return results


def split_passages(text):
    passages = []
    current = ""
    for line in filter(None, (line.strip() for line in text.splitlines())):
        for piece in chunks(line, config.PASSAGE_BYTES):
            if current and size(current) + size(piece) + 1 > config.PASSAGE_BYTES:
                passages.append(current)
                current = ""
            current = f"{current}\n{piece.strip()}".strip()
    return passages + [current] if current else passages


def web_candidates(run, question, query, known):
    if run.offline:
        return []
    # Fall back to the topic when the query finds nothing relevant that is new.
    for text in dict.fromkeys((query, run.topic)):
        candidates = []
        for result in search(text):
            # Parentheses would end a Markdown link early.
            result["url"] = result["url"].replace("(", "%28").replace(")", "%29")
            used = known.get(result["url"], {}).get("passages", [])
            candidates += [(result, passage) for passage in split_passages(result["text"]) if passage not in used]
        order = rank(f"{text} {question}", [passage for _, passage in candidates])
        if order:
            return [candidates[index] for index in order]
    return []


def gather(run, question, query, budget):
    """Interleave the two rankings, giving the best local match first use of the budget."""
    known = {source["url"]: source for source in run.sources}
    local = pdfs.search(run, question, query)
    # Keep the best PDF match even if an earlier round used it, then prefer passages not seen yet.
    local[1:] = sorted(local[1:], key=lambda match: match[1] in known.get(match[0]["url"], {}).get("passages", []))
    web = web_candidates(run, question, query, known)
    chosen = {}
    remaining = min(budget, config.EVIDENCE_BYTES)
    for result, passage in (pair for row in zip_longest(local, web) for pair in row if pair):
        # The label counts once per source, plus separators and marker.
        cost = size(passage) + 2
        if result["url"] not in chosen:
            cost += size(f"[S{len(run.sources) + len(chosen) + 1}] {result['title']} ({result['kind']})") + 8
        picked = chosen.get(result["url"], (result, []))[1]
        if cost > remaining or passage in picked or len(picked) >= config.PASSAGES_PER_SOURCE:
            continue
        chosen.setdefault(result["url"], (result, picked))[1].append(passage)
        remaining -= cost
    blocks = []
    for url, (result, passages) in chosen.items():
        source = known.get(url)
        if source is None:
            source = {"id": len(run.sources) + 1, "title": result["title"], "url": url,
                      "kind": result["kind"], "passages": []}
            run.sources.append(source)
        # A follow-up can retrieve the same PDF passage without duplicating it on disk.
        source["passages"].extend(text for text in passages if text not in source["passages"])
        blocks.append(f"[S{source['id']}] {source['title']} ({source['kind']})\n" + "\n".join(passages))
    return "\n\n".join(blocks)
