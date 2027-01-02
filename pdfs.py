"""Extract PDF text once and search a run's pages locally with SQLite FTS5."""
from contextlib import closing, contextmanager
import hashlib
from io import BytesIO
import re
import sqlite3
import unicodedata
from uuid import uuid4

import config
from model_client import ResearchError, size
from run_state import INDEX_NAME
from summarizer import chunks


STOP_WORDS = set("a about an and are as at be been between by can did do does for from had has have how if in "
                 "into is it its of on or pdf pdfs than that the their them then there these they this those "
                 "to was were what when where which who why will with would".split())
# Thai, Lao, Burmese, Khmer, kana, Chinese and Korean, where spaces do not separate single words.
UNSPACED = ("[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3005\u3040-\u30fa\u30fc-\u30ff"
            "\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U0003ffff]")
# Indic vowel signs are not word characters to re, but they belong to the word.
WORD = re.compile(rf"{UNSPACED}+|(?:(?!{UNSPACED})(?:[^\W_]|[\u0900-\u0963\u0971-\u0dff]))+")


def words(text):
    """Split text into search words, using overlapping character pairs where words are not spaced."""
    # Ignore subscripts, ligatures and accents, which queries often leave out.
    text = unicodedata.normalize("NFKD", text).lower()
    text = unicodedata.normalize("NFC", re.sub(r"(?<=[a-z])[\u0300-\u036f]+|\u00ad", "", text))
    found = []
    for word in WORD.findall(re.sub(r"(?<=\w)['\u2019](?:s|t|re|ve|ll|d|m)\b", "", text)):
        if re.match(UNSPACED, word):
            word = re.sub(r"\W", "", word)
            found += [word[start:start + 2] for start in range(max(1, len(word) - 1))]
        else:
            found.append(word)
    return found


def clean(text):
    """Undo extraction artefacts that would break matching, quoting or saving."""
    # Pair up surrogates, and drop any lone one because it cannot be encoded as UTF-8.
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")
    text = re.sub("[\ufb00-\ufb06]", lambda match: unicodedata.normalize("NFKC", match.group()), text)
    text = re.sub("[\x00-\x08\x0e-\x1b\x7f]", "", text)
    # Chinese and Japanese lines wrap without a space.
    text = re.sub(r"(?<=[\u3001-\u9fff\uff00-\uffef])[ \t]*\n\s*(?=[\u3001-\u9fff\uff00-\uffef])", "", text)

    compounds = set(re.findall(r"\b(?=(\w+-\w+))", text))

    def join(match):
        first, second = match.groups()
        compound = f"{first}-{second}"
        if second in ("and", "or", "to", "nor"):
            return f"{first}- {second}"  # As in short- and long-term.
        # Keep the hyphen in COVID-19, x-ray, mother-in-law and compounds that the page also uses within a line.
        broken = (len(first) > 1 and (first + second).isalpha() and second.islower()
                  and match.string[max(0, match.start() - 1):match.start()] != "-")
        return first + second if broken and compound not in compounds else compound

    text = re.sub(r"\b(\w+)[-\u00ad\u2010][ \t]*\n\s*(\w+)", join, text)
    return " ".join(text.replace("\u00ad", "").split())


def read_files(paths):
    for path in paths:
        with path.open("rb") as stream:
            yield path.name, stream.read(config.PDF_MAX_BYTES + 1)


def extract(name, data, pages_left):
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ResearchError("PDF support requires pypdf. Run python -m pip install -r requirements.txt.") from exc

    if not name.lower().endswith(".pdf") or not data.startswith(b"%PDF-"):
        raise ValueError(f"{name} is not a PDF.")
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise ResearchError(f"{name} is encrypted. Supply an unlocked PDF.")
        if len(reader.pages) > pages_left:
            raise ResearchError(f"Attach at most {config.PDF_MAX_PAGES} PDF pages in total.")
        for page in reader.pages:
            yield clean(page.extract_text())
    except ResearchError:
        raise
    except Exception as exc:
        # Different malformed PDF objects can raise different parser exceptions.
        raise ResearchError(f"Could not read {name}. Supply a valid, unlocked PDF.") from exc


def ingest(run, files):
    """Build one index for a new run. Discard the whole batch on any error."""
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.RUNS_DIR / f"pdf-{uuid4().hex}.sqlite3"
    documents = []
    seen = set()
    total = text_bytes = 0
    pages_left = config.PDF_MAX_PAGES
    try:
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE VIRTUAL TABLE passages USING fts5("
                       "document UNINDEXED, page UNINDEXED, text UNINDEXED, words, "
                       "tokenize='porter unicode61')")
            for count, (name, data) in enumerate(files, 1):
                if count > config.PDF_MAX_FILES:
                    raise ValueError(f"Attach at most {config.PDF_MAX_FILES} PDFs.")
                total += len(data)
                if total > config.PDF_MAX_BYTES:
                    raise ValueError(f"PDFs must total at most {config.PDF_MAX_BYTES // 1024**2} MiB.")
                name = " ".join(name.split())
                if not name or len(name) > 255 or re.search(r"[/\\\x00]", name):
                    raise ValueError("Invalid PDF filename.")
                digest = hashlib.sha256(data).digest()
                if digest in seen:
                    continue
                seen.add(digest)
                number = len(documents) + 1
                pages = passages = 0
                for pages, text in enumerate(extract(name, data, pages_left), 1):
                    text_bytes += size(text)
                    if text_bytes > config.PDF_MAX_TEXT_BYTES:
                        raise ValueError("Too much PDF text. Attach fewer or shorter documents.")
                    for passage in chunks(text, config.PASSAGE_BYTES):
                        db.execute("INSERT INTO passages VALUES (?, ?, ?, ?)",
                                   (number, pages, passage.strip(), " ".join(words(passage))))
                        passages += 1
                if not passages:
                    raise ValueError(f"No readable text in {name}. Run OCR on scanned pages first.")
                pages_left -= pages
                documents.append({"name": name, "pages": pages, "passages": passages})
            db.commit()
    except BaseException as exc:
        path.unlink(missing_ok=True)
        if isinstance(exc, sqlite3.Error):
            raise ResearchError(f"Cannot build the PDF index. SQLite with FTS5 is required. {exc}") from exc
        raise
    run.pdfs = documents
    run.pdf_index = path.name


@contextmanager
def open_index(run):
    if not re.fullmatch(INDEX_NAME, run.pdf_index):
        raise ResearchError("Invalid PDF index name in the saved run.")
    directory = run.path.parent if run.path else config.RUNS_DIR
    path = directory / run.pdf_index
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            yield db
    except sqlite3.Error as exc:
        raise ResearchError(f"Cannot search PDF index {path.name}. Keep it beside its saved run. {exc}") from exc


def preview(run, budget):
    """Help the planner find keywords even for a topic like 'summarize these papers'."""
    with open_index(run) as db:
        rows = db.execute("SELECT document, text FROM passages WHERE rowid IN "
                          "(SELECT min(rowid) FROM passages GROUP BY document) ORDER BY document")
        per_file = min(config.PASSAGE_BYTES, budget // len(run.pdfs) - 16)
        if per_file <= 0:
            return ""
        return "".join(f"PDF {number}: {text.encode()[:per_file].decode(errors='ignore')}\n"
                       for number, text in rows)


def search(run, question, query):
    """Return ranked (source, passage) pairs with stable page references across rounds."""
    if not run.pdfs:
        return []
    with open_index(run) as db:
        # Indexes built by earlier versions hold only the plain text.
        columns = [row[1] for row in db.execute("PRAGMA table_info(passages)")]
        split = words if "words" in columns else lambda text: re.findall(r"[^\W_]+", text.lower())
        for prompt in (f"{query} {question}", run.topic):
            # Quote individual words so model output cannot become FTS syntax.
            terms = [f'"{word}"' for word in dict.fromkeys(split(prompt)) if word not in STOP_WORDS][:64]
            if not terms:
                continue
            rows = db.execute("SELECT document, page, text FROM passages WHERE passages MATCH ? "
                              "ORDER BY rank, rowid LIMIT ?", (" OR ".join(terms), config.PDF_RESULTS))
            results = []
            for document, page, text in rows:
                source = {"title": run.pdfs[document - 1]["name"], "kind": f"PDF {document}, page {page}",
                          "url": f"#pdf-{document}-page-{page}"}
                results.append((source, text))
            if results:
                return results
    return []
