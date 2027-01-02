from contextlib import redirect_stderr
from email.message import Message
from email.utils import formatdate
from http.client import RemoteDisconnected
import io
import json
import socket
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from run_state import Run
import sources

PAGE = {"title": "Ice", "canonicalurl": "https://example.org/Ice", "extract": "Ice floats."}
BUSY = {"error": {"code": "cirrussearch-too-busy-error", "info": "Search is currently too busy."}}


def reply(data):
    return io.BytesIO(json.dumps(data).encode())


def http_error(code, **headers):
    message = Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return HTTPError("https://example.org", code, "Error", message, None)


class SourceTests(unittest.TestCase):
    def setUp(self):
        for forget in (sources.fetch.cache_clear, sources.resting.clear):
            forget()
            self.addCleanup(forget)

    def load(self, *replies):
        """Return the result or error, and the waits between attempts."""
        sources.fetch.cache_clear()
        sources.resting.clear()
        with patch("sources.urlopen", side_effect=replies), patch("sources.time.sleep") as sleep:
            try:
                result = sources.get_json("https://example.org", {"q": "ice"})
            except (OSError, ValueError) as exc:
                result = exc
        return result, [call.args[0] for call in sleep.call_args_list]

    def test_passing_failures_are_retried(self):
        reset = ConnectionResetError("reset")
        for failures, waits in [([http_error(502)], [5]), ([reply(BUSY), http_error(503)], [5, 10]), ([reset], [1]),
                                ([RemoteDisconnected("closed")], [1]), ([URLError(TimeoutError("slow"))], [1])]:
            with self.subTest(failures=failures):
                self.assertEqual(self.load(*failures, reply({"ok": 1})), ({"ok": 1}, waits))

    def test_lasting_failures_are_not_retried(self):
        for failure in (http_error(404), http_error(429, Retry_After="3600"), URLError(socket.gaierror("no name"))):
            with self.subTest(failure=failure):
                self.assertEqual(self.load(failure), (failure, []))
        result, waits = self.load(reply({"error": {"code": "badvalue", "info": "Bad value."}}))
        self.assertEqual((str(result), waits), ("Bad value.", []))
        self.assertEqual(self.load(TimeoutError(), TimeoutError("still slow"))[1], [1])
        self.assertEqual(str(self.load(*(reply(BUSY) for _ in range(3)))[0]), BUSY["error"]["info"])

    def test_retry_after_accepts_a_date(self):
        _, waits = self.load(http_error(429, Retry_After=formatdate(time.time() + 30, usegmt=True)), reply({}))
        self.assertIn(waits[0], range(28, 32))
        for value, wait in ((formatdate(0, usegmt=True), 0), ("soon", 5)):
            self.assertEqual(self.load(http_error(503, Retry_After=value), reply({}))[1], [wait])

    def test_repeated_requests_are_cached_but_failures_are_not(self):
        with patch("sources.urlopen", side_effect=[http_error(404), reply({"ok": 1})]) as web:
            with self.assertRaises(HTTPError):
                sources.get_json("https://example.org", {"q": "ice"})
            for _ in range(2):
                self.assertEqual(sources.get_json("https://example.org", {"q": "ice"}), {"ok": 1})
        self.assertEqual(web.call_count, 2)

    def wikipedia(self, *pages):
        hits = {"query": {"search": [{"pageid": number} for number in range(len(pages))]}}
        answers = [page if isinstance(page, Exception) else {"query": {"pages": [page]}} for page in pages]
        with patch("sources.get_json", side_effect=[hits, *answers]):
            return [result["title"] for result in sources.search_wikipedia("ice")]

    def test_wikipedia_replaces_unusable_pages(self):
        listing = {**PAGE, "title": "Ice (disambiguation)", "pageprops": {"disambiguation": ""}}
        self.assertEqual(self.wikipedia(listing, {"pageid": 1, "missing": True}, PAGE, {**PAGE, "title": "Snow"}),
                         ["Ice", "Snow"])
        self.assertEqual(self.wikipedia(PAGE, TimeoutError("slow")), ["Ice"])
        with self.assertRaises(TimeoutError):
            self.wikipedia(TimeoutError("slow"), PAGE)

    def test_crossref_skips_only_malformed_items(self):
        good = {"title": ["Ice"], "DOI": "10.1/a", "abstract": "Ice floats.", "issued": {"date-parts": [[]]}}
        items = [None, {**good, "abstract": None}, {"title": ["Ice"], "abstract": "No DOI."}, good]
        with patch("sources.get_json", return_value={"message": {"items": items}}):
            self.assertEqual(sources.search_crossref("What is ice?"), [
                {"title": "Ice", "url": "https://doi.org/10.1/a", "kind": "Journal article, abstract", "text": "Ice floats."}])

    def test_services_run_together_in_a_fixed_order(self):
        both = Barrier(2, timeout=5)

        def wikipedia(query):
            both.wait()
            time.sleep(0.05)
            return ["wikipedia"]

        def crossref(query):
            both.wait()
            return ["crossref"]

        with patch("sources.search_wikipedia", wikipedia), patch("sources.search_crossref", crossref):
            self.assertEqual(sources.search("ice"), ["wikipedia", "crossref"])
        errors = io.StringIO()
        with patch("sources.search_wikipedia", side_effect=AttributeError("odd reply")), \
                patch("sources.search_crossref", crossref), patch.object(both, "wait"), redirect_stderr(errors):
            self.assertEqual(sources.search("ice"), ["crossref"])
        self.assertIn("Wikipedia search failed: odd reply", errors.getvalue())

    def test_rank_ignores_stop_words_and_keeps_short_terms(self):
        passages = ["What is the theory of the history of the what?", "Low pH is harmful.", "Stars emit light."]
        self.assertEqual(sources.rank("What is the effect of pH?", passages), [1])
        self.assertEqual(sources.rank("a star", passages), [2])
        self.assertEqual(sources.rank("The Who", ["The Who played.", "Stars emit light."]), [0])
        self.assertEqual(sources.rank("\u51b0\u5ddd\u5982\u4f55\u79fb\u52a8", ["\u6052\u661f\u53d1\u5149\u3002", "\u51b0\u5ddd\u4f1a\u7f13\u6162\u79fb\u52a8\u3002"]), [1])

    def test_related_word_forms_share_a_term(self):
        for family in ("glacier glaciers glacial glaciation", "slide slides sliding", "star stars", "form formed formation",
                       "density densities dense", "run running runs", "city cities"):
            self.assertEqual(len(set(sources.terms(family))), 1, family)
        self.assertEqual(len(set(sources.terms("electron electric bed bee gas internet international"))), 7)

    def test_unrelated_words_do_not_share_a_term(self):
        for pair in ("andes and", "canal can", "area are", "note not", "data date", "metal meter", "mother moth"):
            self.assertEqual(len(set(sources.terms(pair))), 2, pair)
        for pair in ("environment environmental", "nation national", "volcano volcanic", "analysis analyses",
                     "function functional", "evolution evolutionary", "star stars", "ice ices"):
            self.assertEqual(len(set(sources.terms(pair))), 1, pair)

    def test_rank_prefers_the_related_word(self):
        self.assertEqual(sources.rank("environmental policy", ["Stars are hot.", "The environment is shaped by laws."]), [1])
        self.assertEqual(sources.rank("Andes uplift", ["Cattle and sheep and wool and milk.", "The Andes rose."]), [1])

    def test_a_failing_service_is_left_alone_for_a_while(self):
        down = HTTPError("https://example.org", 503, "Down", {"Retry-After": "40"}, None)
        with patch("sources.urlopen", side_effect=down) as request, patch("sources.time.sleep") as sleep:
            for page in ("a", "b"):
                with self.assertRaises(OSError):
                    sources.get_json("https://example.org/" + page, {})
        # A second wait of 40 seconds would pass the limit, and the next search does not try at all.
        self.assertEqual((request.call_count, sleep.call_count), (2, 1))

    def test_topic_is_searched_when_the_query_finds_nothing_new(self):
        run = Run("Ice", 2)
        pages = {"firn": {"title": "Firn", "text": "Firn is old snow."}, "Ice": {"title": "Ice", "text": "Ice floats."}}
        with patch("sources.search", side_effect=lambda query: [
                {**pages[query], "url": f"https://example.org/{query}", "kind": "Wikipedia"}]):
            first, second = (sources.gather(run, "What is firn?", "firn", 500) for _ in range(2))
        self.assertIn("Firn is old snow.", first)
        self.assertEqual(second, "[S2] Ice (Wikipedia)\nIce floats.")


if __name__ == "__main__":
    unittest.main()
