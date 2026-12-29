"""Find passages in attached PDFs, Wikipedia articles and journal abstracts."""
from collections import Counter
import html
from http.client import HTTPException
from itertools import zip_longest
import json
import math
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import config
import pdfs
from model_client import size
from summarizer import chunks

BACK_MATTER = {"see also", "references", "notes", "further reading", "external links",
               "bibliography", "citations", "sources", "footnotes"}


def terms(text):
    # Truncation is a crude stemmer: glacier, glaciers and glacial share a term.
    return [word[:6] for word in re.findall(r"\w+", text.lower()) if len(word) > 2]


def rank(query, passages):
    """Order passage indexes by BM25 relevance, dropping those that share no term."""
    documents = [Counter(terms(passage)) for passage in passages]
    average = sum(sum(doc.values()) for doc in documents) / max(1, len(documents)) or 1
    scores = {}
    for term in set(terms(query)):
        matches = sum(term in doc for doc in documents)
        weight = math.log(1 + (len(documents) - matches + 0.5) / (matches + 0.5))
        for index, doc in enumerate(documents):
            if term in doc:
                length = 0.25 + 0.75 * sum(doc.values()) / average
                scores[index] = scores.get(index, 0) + weight * doc[term] * 2.5 / (doc[term] + 1.5 * length)
    return sorted(scores, key=lambda index: (-scores[index], index))


def get_json(url, parameters):
    request = Request(url + "?" + urlencode(parameters), headers={"User-Agent": "research-cli/1.0"})
    for attempt in range(config.RETRIES + 1):
        try:
            with urlopen(request, timeout=config.SEARCH_TIMEOUT) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code not in (429, 503) or attempt == config.RETRIES:
                raise
            # Both services ask rate-limited clients to wait before trying again.
            wait = exc.headers.get("Retry-After", "")
            wait = int(wait) if wait.isdecimal() else 5 * 2 ** attempt
            if wait > config.SEARCH_MAX_WAIT:
                raise
            time.sleep(wait)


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
    found = get_json(config.WIKIPEDIA_URL, {**common, "list": "search", "srsearch": query,
                                            "srlimit": config.WIKIPEDIA_RESULTS})
    results = []
    for hit in found["query"]["search"]:
        page = get_json(config.WIKIPEDIA_URL, {**common, "prop": "extracts|info", "explaintext": 1,
                                               "inprop": "url", "pageids": hit["pageid"]})["query"]["pages"][0]
        results.append({"title": page["title"], "url": page["canonicalurl"], "kind": "Wikipedia",
                        "text": article_text(page.get("extract", ""))})
    return results


def search_crossref(query):
    found = get_json(config.CROSSREF_URL, {
        "query.bibliographic": query, "rows": config.CROSSREF_RESULTS,
        "filter": "has-abstract:true,type:journal-article",
        "select": "title,DOI,abstract,issued,container-title"})
    wanted = set(terms(query))
    results = []
    for item in found["message"]["items"]:
        title = plain((item.get("title") or [""])[0])
        text = re.sub(r"^(?:Abstract|ABSTRACT)\b[\s.:]*", "", plain(item.get("abstract", "")))
        # Crossref matches loosely, so require most of the query to appear.
        overlap = wanted & set(terms(title + " " + text))
        if not title or re.match(r"\W*(retract|withdrawn)", title, re.I) or len(overlap) * 3 < len(wanted) * 2:
            continue
        year = ((item.get("issued") or {}).get("date-parts") or [[None]])[0][0]
        journal = plain((item.get("container-title") or ["Journal article"])[0])
        results.append({"title": title, "url": "https://doi.org/" + quote(item["DOI"], safe="/"),
                        "kind": f"{journal}, {year}, abstract" if year else f"{journal}, abstract",
                        "text": text})
    return results


def plain(markup):
    # Crossref abstracts are often escaped twice.
    text = html.unescape(html.unescape(markup))
    return " ".join(re.sub(r"</?[a-zA-Z][^<>]*>", " ", text).split())


def search(query):
    results = []
    for name, provider in (("Wikipedia", search_wikipedia), ("Crossref", search_crossref)):
        try:
            results += provider(query)
        except (OSError, URLError, HTTPException, ValueError, KeyError, IndexError, TypeError) as exc:
            print(f"  {name} search failed: {exc}", file=sys.stderr, flush=True)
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
    results = search(query)
    if not results and query != run.topic:
        results = search(run.topic)
    candidates = []
    for result in results:
        # Parentheses would end a Markdown link early.
        result["url"] = result["url"].replace("(", "%28").replace(")", "%29")
        used = known.get(result["url"], {}).get("passages", [])
        candidates += [(result, passage) for passage in split_passages(result["text"]) if passage not in used]
    order = rank(f"{query} {question}", [passage for _, passage in candidates])
    return [candidates[index] for index in order]


def gather(run, question, query, budget):
    """Interleave the two rankings, giving the best local match first use of the budget."""
    known = {source["url"]: source for source in run.sources}
    local = pdfs.search(run, question, query)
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
