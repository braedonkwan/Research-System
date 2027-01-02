from contextlib import closing, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import config
import main
from model_client import ResearchError, size
import pdfs
from run_state import Run, load
import sources


def document(*pages, password=None):
    """Create real PDFs with one line of ASCII text per page."""
    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    for text in pages:
        page = writer.add_blank_page(width=600, height=800)
        page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 40 740 Td ({text}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = stream
    if password:
        writer.encrypt(password)
    data = io.BytesIO()
    writer.write(data)
    return data.getvalue()


class PDFTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        settings = patch.multiple(config, OUTPUT_DIR=self.root, RUNS_DIR=self.root / "runs")
        settings.start()
        self.addCleanup(settings.stop)
        for redirect in (redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def test_offline_guide_and_follow_up_reuse_index(self):
        path = self.root / "ice notes.pdf"
        quote = "Packed snow changes into granular firn."
        path.write_bytes(document("Isotopes reveal past temperatures.", "", quote))
        focus = {"question": "How is firn formed?", "query": "firn"}
        verdict = {"verdicts": [{"claim": 1, "supported": True, "quote": quote}]}
        with patch("sources.search") as web, patch("discussion.chat_json", return_value=focus) as planner, \
                patch("discussion.chat", return_value="Snow becomes firn [S1].") as turns, \
                patch("summarizer.chat", return_value="Snow becomes firn [S1]."), \
                patch("citations.chat_json", return_value=verdict):
            main.main(["--topic", "Ice", "--rounds", "1", "--offline", "--pdf", str(path)])
            run = load(next(config.RUNS_DIR.glob("*.json")))
            self.assertIn("PDF 1: Isotopes reveal", planner.call_args.args[1])
            self.assertNotIn(quote, planner.call_args.args[1])
            self.assertEqual(run.pdfs, [{"name": path.name, "pages": 3, "passages": 2}])
            for call in turns.call_args_list:
                self.assertIn("[S1] ice notes.pdf (PDF 1, page 3)", call.args[1])
                self.assertIn(quote, call.args[1])
                self.assertNotIn("Isotopes", call.args[1])
            self.assertEqual(run.citations[0]["passage"], quote)
            guide = Path(run.guide).read_text(encoding="utf-8")
            self.assertIn("[[1]](#pdf-1-page-3)", guide)
            self.assertIn('id="pdf-1-page-3"></a>ice notes.pdf. PDF 1, page 3', guide)
            self.assertNotIn(str(self.root), guide)
            path.unlink()
            with patch("pdfs.extract", side_effect=AssertionError("reparsed")):
                main.main(["--resume", str(run.path), "--ask", "What do isotopes reveal?"])
            resumed = load(run.path)
            self.assertIn("Isotopes reveal", resumed.plan[1]["evidence"])
            self.assertIn("[S2] ice notes.pdf (PDF 1, page 1)", resumed.plan[1]["evidence"])
            self.assertEqual(resumed.sources[0]["passages"], [quote])
            web.assert_not_called()

    def test_mixed_search_budget_deduplication_and_run_isolation(self):
        run = Run("Cliffs", 1)
        pdf = document("Geology describes the formation of cliffs.")
        other = document("Cliffs are steep rock faces.")
        pdfs.ingest(run, [("notes.pdf", pdf), ("alias.pdf", pdf), ("notes.pdf", other)])
        self.assertEqual(len(run.pdfs), 2)
        web = {"title": "Coast", "kind": "Wikipedia", "text": "Waves erode cliffs.", "url": "https://example.org"}
        with patch("sources.search", return_value=[web]):
            self.assertEqual(sources.gather(run, "cliffs", "cliff", 12), "")
            result = sources.gather(run, "cliffs", "cliff", 300)
        self.assertLessEqual(size(result), 300)
        self.assertIn("PDF 1, page 1", result)
        self.assertIn("PDF 2, page 1", result)
        self.assertIn("Waves erode cliffs.", result)
        separate = Run("Cliffs", 1, offline=True)
        pdfs.ingest(separate, [("notes.pdf", document("Stars emit light."))])
        self.assertEqual(sources.gather(separate, "cliffs", "cliff", 300), "")

    def test_best_matching_page_gets_the_limited_evidence_budget(self):
        run = Run("Glaciers", 1, offline=True)
        pages = ["Glaciers can be found in many mountain ranges."] * 5
        pages.append("Glaciers slide faster when meltwater reaches the bed.")
        pdfs.ingest(run, [("notes.pdf", document(*pages))])
        evidence = sources.gather(run, "Why do glaciers slide?", "glacier meltwater", 110)
        self.assertLessEqual(size(evidence), 110)
        self.assertIn("PDF 1, page 6", evidence)
        self.assertNotIn("mountain", evidence)

    def test_limits_invalid_and_unreadable_files_leave_no_index(self):
        run = Run("Ice", 1)
        valid = ("valid.pdf", document("Glaciers flow."))
        for invalid, message in [
            (("../outside.pdf", valid[1]), "filename"),
            (("fake.pdf", b"not PDF"), "not a PDF"),
            (("broken.pdf", b"%PDF-broken"), "Could not read"),
            (("blank.pdf", document("")), "OCR"),
            (("locked.pdf", document("Secret", password="test")), "encrypted"),
        ]:
            with self.subTest(message), self.assertRaisesRegex((ResearchError, ValueError), message):
                pdfs.ingest(run, [valid, invalid])
        for limit in ("PDF_MAX_FILES", "PDF_MAX_BYTES", "PDF_MAX_PAGES", "PDF_MAX_TEXT_BYTES"):
            with patch.object(config, limit, 0), self.assertRaises((ResearchError, ValueError)):
                pdfs.ingest(run, [valid])
        self.assertEqual(list(config.RUNS_DIR.iterdir()), [])
        self.assertFalse(run.pdfs)

    def test_topic_fallback_chunk_budget_and_missing_index(self):
        run = Run("glaciers", 1, offline=True)
        with patch.object(config, "PASSAGE_BYTES", 80):
            pdfs.ingest(run, [("notes.pdf", document("Long text. " * 100 + "Glaciers move downhill."))])
        matches = pdfs.search(run, "Unmatched", '" OR *')
        self.assertEqual(len(matches), 1)
        self.assertLessEqual(size(matches[0][1]), 80)
        self.assertIn("Glaciers move", matches[0][1])
        (config.RUNS_DIR / run.pdf_index).unlink()
        with self.assertRaisesRegex(ResearchError, "Cannot search PDF index"):
            pdfs.search(run, "ice", "ice")
        self.assertEqual(list(config.RUNS_DIR.iterdir()), [])

    def test_extracted_text_is_repaired(self):
        for raw, expected in [
            ("A glac-\nier and a well-\nknown, well-known x-\nray of COVID-\n19", "A glacier and a well-known, well-known x-ray of COVID-19"),
            ("short-\nand long-term state-of-the-\nart", "short- and long-term state-of-the-art"),
            ("so\u00adlar gla\u00ad\ncier \ufb01rn", "solar glacier firn"),
            ("a\x00b \ud835 \ud835\udc00", "ab \U0001d400"),
            ("\u51b0\u5ddd\u7531\n\u96ea\u5f62\u6210\u3002", "\u51b0\u5ddd\u7531\u96ea\u5f62\u6210\u3002"),
        ]:
            self.assertEqual(pdfs.clean(raw), expected)

    def test_search_covers_unspaced_scripts_and_variant_spellings(self):
        run = Run("Ice", 1, offline=True)
        pages = ["\u51b0\u5ddd\u662f\u7531\u96ea\u5f62\u6210\u7684\u3002", "\uc0b0\uc5c5\ud601\uba85\uc740 \uc601\uad6d\uc5d0\uc11c",
                 "\u0e18\u0e32\u0e23\u0e19\u0e49\u0e33\u0e41\u0e02\u0e47\u0e07\u0e44\u0e2b\u0e25", "Oceans absorb CO\u2082.", "Schr\u00f6dinger wrote it."]
        with patch("pdfs.extract", return_value=pages):
            pdfs.ingest(run, [("notes.pdf", b"")])
        for page, query in enumerate(["\u51b0\u5ddd", "\uc0b0\uc5c5\ud601\uba85", "\u0e19\u0e49\u0e33\u0e41\u0e02\u0e47\u0e07", "CO2", "Schrodinger"], 1):
            with self.subTest(query):
                matches = pdfs.search(run, query, query)
                self.assertEqual([source["url"] for source, _ in matches], [f"#pdf-1-page-{page}"])
                self.assertEqual(matches[0][1], pages[page - 1])

    def test_index_from_an_earlier_version_still_works(self):
        run = Run("Ice", 1, offline=True, pdfs=[{"name": "old.pdf", "pages": 1, "passages": 2}],
                  pdf_index=f"pdf-{'a' * 32}.sqlite3")
        config.RUNS_DIR.mkdir(parents=True)
        with closing(sqlite3.connect(config.RUNS_DIR / run.pdf_index)) as db:
            db.execute("CREATE VIRTUAL TABLE passages USING fts5("
                       "document UNINDEXED, page UNINDEXED, text, tokenize='porter unicode61')")
            db.executemany("INSERT INTO passages VALUES (1, 1, ?)",
                           [("Glaciers flow.",), ("\uc0b0\uc5c5\ud601\uba85 \uc2dc\ub300",)])
            db.commit()
        for query, expected in (("glacier", "Glaciers flow."), ("\uc0b0\uc5c5\ud601\uba85", "\uc0b0\uc5c5\ud601\uba85 \uc2dc\ub300")):
            self.assertEqual([text for _, text in pdfs.search(run, query, query)], [expected])
        self.assertIn("PDF 1: Glaciers flow.", pdfs.preview(run, 500))

    def test_later_rounds_prefer_unseen_pdf_passages(self):
        run = Run("Glaciers", 2, offline=True)
        pages = [f"Glaciers flow. {'Filler ' * count}" for count in range(1, 5)]
        pdfs.ingest(run, [("notes.pdf", document(*pages))])
        first = sources.gather(run, "glaciers", "glaciers", 160)
        second = sources.gather(run, "glaciers", "glaciers", 160)
        self.assertEqual([page for page in range(1, 5) if f"page {page})" in first], [1, 2])
        # The best match stays, and a new page replaces the other repeat.
        self.assertEqual([page for page in range(1, 5) if f"page {page})" in second], [1, 3])
