import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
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
