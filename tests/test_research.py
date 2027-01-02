import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

import citations
import config
import discussion
import main
import pipeline
import prompts
import run_state
import sources
import summarizer
from model_client import ResearchError, available, size
from run_state import Run

FOCUS = {"question": "Why does it fall?", "query": "gravity force"}
GLACIER = {"id": 1, "title": "Glacier", "url": "https://example.org/g", "kind": "Wikipedia",
           "passages": ["Snow accumulates and refreezes, turning into granular snow called firn."]}
FIRN = {"id": 2, "title": "Firn", "url": "https://example.org/f", "kind": "Wikipedia",
        "passages": ["Firn has a density greater than 550 kilograms per cubic metre."]}


class ResearchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)
        for patcher in (patch.object(config, "OUTPUT_DIR", self.output),
                        patch.object(config, "RUNS_DIR", self.output / "runs")):
            patcher.start()
            self.addCleanup(patcher.stop)
        for redirect in (redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def test_input_modes(self):
        for args, answers in [
            ([], ["", "Gravity", "0", "2"]),
            (["--rounds", "2"], ["Gravity"]),
            (["--topic", "Gravity"], ["2"]),
            (["--topic", "Gravity", "--rounds", "2"], []),
        ]:
            with self.subTest(args=args), patch("builtins.input", side_effect=answers) as ask, \
                    patch("pipeline.discuss") as discuss, patch("pipeline.summarize", return_value="body"):
                main.main(args)
                run = discuss.call_args.args[0]
                self.assertEqual((run.topic, run.rounds, run.offline), ("Gravity", 2, False))
                self.assertEqual(ask.call_count, len(answers))

    def test_invalid_input(self):
        for value in ("0", "-1", "1.2", ""):
            with self.assertRaises(ValueError):
                pipeline.positive_rounds(value)
        with self.assertRaises(ValueError):
            pipeline.clean_topic("   ")
        with self.assertRaises(SystemExit):
            main.main(["--resume", "--topic", "Gravity"])
        with self.assertRaises(SystemExit):
            main.main(["--topic", "Gravity", "--rounds", "1", "--ask", "Why?"])

    def test_rounds_and_synthesis(self):
        run = Run("Gravity", 2, offline=True)
        with patch("discussion.chat", side_effect=["first", "second", "third", "fourth"]) as turns, \
                patch("discussion.chat_json", return_value=FOCUS) as focus, patch("sources.search") as search:
            discussion.discuss(run)
        search.assert_not_called()
        self.assertEqual((turns.call_count, focus.call_count), (4, 2))
        self.assertIn(FOCUS["question"], focus.call_args.args[1])
        for index, call in enumerate(turns.call_args_list):
            self.assertIn(discussion.AGENTS[index % 2][1], call.args[0])
            self.assertIn(FOCUS["question"], call.args[1])
            if index:
                self.assertIn(run.transcript[index - 1], call.args[1])
        with patch("summarizer.chat", return_value="# Title\n## Overview\nGravity attracts.") as writer:
            body = summarizer.summarize("Gravity", run.transcript)
        self.assertEqual(writer.call_args.args[0], prompts.SUMMARY)
        for turn in run.transcript:
            self.assertIn(turn, writer.call_args.args[1])
        self.assertEqual(body, "## Overview\nGravity attracts.")

    def test_large_discussion(self):
        run = Run("Gravity", 10, offline=True)
        with patch("discussion.chat", return_value="detail " * 300) as turns, \
                patch("discussion.chat_json", return_value=None), \
                patch("summarizer.chat", return_value="short notes") as notes:
            discussion.discuss(run)
            self.assertTrue(notes.called)
            self.assertEqual(len(run.transcript), 20)
            self.assertIn("short notes", turns.call_args.args[1])
            self.assertIn(run.transcript[-2], turns.call_args.args[1])
            for call in turns.call_args_list:
                self.assertLessEqual(size(call.args[1]), available(call.args[0], config.TURN_TOKENS))
            summarizer.summarize("Gravity", run.transcript)
            self.assertEqual(notes.call_args.args[0], prompts.SUMMARY)

    def test_unicode_chunks_and_stalled_compression(self):
        text = "🌍 orbit. " * 500
        parts = list(summarizer.chunks(text, 101))
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(size(part) <= 101 for part in parts))
        with patch("summarizer.chat", return_value=text), self.assertRaises(ResearchError):
            summarizer.condense("Orbit", text, 1000)

    def test_create_file(self):
        first = run_state.create_file(self.output, "A / B?", ".md", "α")
        second = run_state.create_file(self.output, "A / B?", ".md", "β")
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_text(encoding="utf-8"), "α")
        self.assertEqual(second.read_text(encoding="utf-8"), "β")
        self.assertEqual((first.parent, first.suffix), (self.output, ".md"))

    def test_interrupted_run_resumes_without_repeating_work(self):
        with patch("discussion.chat_json", return_value=FOCUS) as focus, \
                patch("sources.search", return_value=[]), patch("pipeline.summarize", return_value="body"):
            with patch("discussion.chat", side_effect=["one", "two", "three", KeyboardInterrupt]), \
                    self.assertRaises(KeyboardInterrupt):
                main.main(["--topic", "Gravity", "--rounds", "2"])
            with patch("discussion.chat", side_effect=["four"]) as turns:
                main.main(["--resume"])
            self.assertEqual((turns.call_count, focus.call_count), (1, 2))
            saved = next(config.RUNS_DIR.glob("*.json"))
            self.assertEqual([turn.split(": ")[1] for turn in run_state.load(saved).transcript],
                             ["one", "two", "three", "four"])
            with self.assertRaises(ResearchError):
                main.main(["--resume"])
            with self.assertRaises(SystemExit):
                main.main(["--resume", str(saved)])
            with patch("discussion.chat", side_effect=["five", "six"]):
                main.main(["--resume", str(saved), "--rounds", "3"])
            self.assertEqual(len(run_state.load(saved).transcript), 6)
            self.assertEqual(len(list(self.output.glob("*.md"))), 2)

    def test_reader_question_gets_its_own_round(self):
        run = Run("Gravity", 1, offline=True, plan=[FOCUS], transcript=["a", "b"], guide="old.md", body="Old guide.")
        run.save()
        with patch("discussion.chat_json", return_value=FOCUS) as focus, \
                patch("discussion.chat", side_effect=["c", "d"]) as turns, \
                patch("pipeline.summarize", return_value="New guide."):
            main.main(["--resume", str(run.path), "--ask", "  Does light fall? "])
        self.assertIn("Does light fall?", focus.call_args.args[1])
        self.assertIn("This round's question: Does light fall?", turns.call_args.args[1])
        saved = run_state.load(run.path)
        self.assertEqual((saved.rounds, saved.requests, len(saved.transcript)), (2, [], 4))
        self.assertTrue(saved.body.startswith("New guide."))

    def test_save_waits_for_a_reader(self):
        run = Run("Gravity", 1)
        run.save()
        with patch("run_state.os.replace", side_effect=[PermissionError, None]) as attempts, patch("run_state.time.sleep"):
            run.save()
        self.assertEqual(attempts.call_count, 2)

    def test_failed_citation_check_keeps_the_draft(self):
        run = Run("Glaciers", 1, sources=[GLACIER], transcript=["a", "b"], plan=[FOCUS], model=config.MODEL)
        run.save()
        with patch("pipeline.summarize", return_value="Snow becomes firn [S1].") as writer, \
                patch("citations.chat_json", side_effect=ResearchError("down")), self.assertRaises(ResearchError):
            main.main(["--resume"])
        with patch("pipeline.summarize") as second, patch("citations.chat_json", return_value=None):
            main.main(["--resume"])
        writer.assert_called_once()
        second.assert_not_called()

    def test_gather_selects_relevant_new_passages(self):
        filler = "Unrelated prose about medieval trade routes. " * 15
        page = {"title": "Glacier (ice)", "url": "https://example.org/Glacier_(ice)", "kind": "Wikipedia",
                "text": f"{filler}\nFirn becomes glacial ice under pressure.\n{filler}\nGlaciers slide over meltwater."}
        run = Run("Glaciers", 2)
        with patch.object(config, "PASSAGE_BYTES", 700), \
                patch("sources.search", side_effect=lambda query: [dict(page)]):
            first = sources.gather(run, "How does firn become ice?", "firn", 1000)
            second = sources.gather(run, "Why do glaciers slide?", "slide meltwater", 1000)
        self.assertIn("[S1] Glacier (ice)", first)
        self.assertIn("Firn becomes glacial ice", first)
        self.assertIn("Glaciers slide over meltwater", second)
        self.assertNotIn("Firn becomes", second)
        self.assertLessEqual(size(first), 1000)
        self.assertEqual(len(run.sources), 1)
        self.assertEqual(run.sources[0]["url"], "https://example.org/Glacier_%28ice%29")

    def test_evidence_stays_within_budget(self):
        results = [{"title": f"Title {n}", "url": f"https://example.org/{n}", "kind": "Wikipedia",
                    "text": "\n".join(f"Glacier fact {n} {i}. " + "ice " * 100 for i in range(9))} for n in range(12)]
        with patch("sources.search", return_value=results):
            for budget in (0, 500, 1500, 4000):
                evidence = sources.gather(Run("Glaciers", 1), "glacier", "glacier", budget)
                self.assertLessEqual(size(evidence), budget)

    def test_search_survives_provider_failure(self):
        with patch("sources.search_wikipedia", side_effect=OSError("offline")), \
                patch("sources.search_crossref", return_value=[GLACIER]):
            self.assertEqual(sources.search("ice"), [GLACIER])

    def test_rate_limit_waits_as_asked(self):
        headers = Message()
        headers["Retry-After"] = "7"
        limited = HTTPError("https://example.org", 429, "Too Many Requests", headers, None)
        with patch("sources.urlopen", side_effect=[limited, io.BytesIO(b'{"ok": 1}')]), \
                patch("sources.time.sleep") as sleep:
            self.assertEqual(sources.get_json("https://example.org", {}), {"ok": 1})
        sleep.assert_called_once_with(7)

    def test_crossref_filters_and_cleans(self):
        items = [
            {"title": ["Glacier sliding"], "DOI": "10.1/a(b)", "issued": {"date-parts": [[2020]]},
             "container-title": ["Ice &amp;amp; Snow"], "abstract": "<jats:title>Abstract</jats:title><jats:p>Glacier sliding, p &amp;lt; 0.05.</jats:p>"},
            {"title": ["RETRACTED: Glacier sliding"], "DOI": "10.1/b", "abstract": "Glacier sliding"},
            {"title": ["Bread"], "DOI": "10.1/c", "abstract": "Yeast."},
        ]
        with patch("sources.get_json", return_value={"message": {"items": items}}):
            results = sources.search_crossref("glacier sliding")
        self.assertEqual(results, [{"title": "Glacier sliding", "url": "https://doi.org/10.1/a%28b%29",
                                    "kind": "Ice & Snow, 2020, abstract", "text": "Glacier sliding, p < 0.05."}])

    def test_find_claims(self):
        body = citations.normalize("Intro text. Ice flows, e.g. downhill [S1, S2] and melts [S3].\n"
                                   "- Firn is dense. [S1] Snow is light [S2].")
        self.assertEqual([(claim["text"], claim["ids"]) for claim in citations.find_claims(body)], [
            ("Ice flows, e.g. downhill", [1, 2]),
            ("Ice flows, e.g. downhill and melts", [3]),
            ("Firn is dense.", [1]),
            ("Snow is light", [2]),
        ])

    def test_find_uncited(self):
        body = ("## A heading that is long enough to count.\n- Firn is a dense kind of old snow.\n"
                "Ice slowly flows downhill under its weight. Water is wet. Does ice really flow like honey does?\n"
                "Snow becomes firn after one full year. [S1] **Every glacier has a zone of ablation.**\n"
                "```\ncode that looks like a full sentence here.\n```\n")
        claims = citations.find_uncited(body)
        self.assertEqual([claim["text"] for claim in claims], [
            "Firn is a dense kind of old snow.", "Ice slowly flows downhill under its weight.",
            "**Every glacier has a zone of ablation.**"])
        for claim in claims:
            self.assertEqual(body[claim["span"][0]], ".")

    def test_quotes_must_come_from_the_source(self):
        passages = GLACIER["passages"]
        self.assertEqual(citations.find_quote("snow accumulates and refreezes turning into granular snow", passages),
                         (passages[0][:58], passages[0]))
        self.assertIsNone(citations.find_quote("Snow melts into a warm tropical ocean current", passages))
        self.assertIsNone(citations.find_quote("snow", passages))

    def test_wrong_figure_is_rejected_despite_a_real_quote(self):
        claims = ["Firn is denser than 550 kilograms", "Firn is denser than 830 kilograms"]
        verdicts = [{"claim": n, "supported": True, "quote": FIRN["passages"][0]} for n in (1, 2)]
        with patch("citations.chat_json", return_value={"verdicts": verdicts}):
            self.assertEqual(list(citations.supported(FIRN, claims)), claims[:1])
        self.assertEqual(citations.numbers("CO2 rose 1,200.5 units, then 3."), {"1200.5", "3"})

    def test_miscited_and_uncited_statements_find_their_source(self):
        def verify(system, content, limit, schema):
            source = FIRN if "Source: Firn" in content else GLACIER
            listing = content.partition("Claims:\n")[2].splitlines()
            fits = "density" if source is FIRN else "granular"
            return {"verdicts": [{"claim": n, "supported": fits in line, "quote": source["passages"][0]}
                                 for n, line in enumerate(listing, 1)]}

        draft = "Firn has a high density [S1]. Snow turns into a granular form called firn."
        with patch("citations.chat_json", side_effect=verify):
            guide, cites, check = citations.finish(draft, [GLACIER, FIRN])
        self.assertTrue(guide.startswith("Firn has a high density [[1]](https://example.org/f). Snow turns into a "
                                         "granular form called firn [[2]](https://example.org/g)."))
        self.assertEqual([(cite["number"], cite["source"]) for cite in cites], [(1, 2), (2, 1)])
        self.assertEqual(cites[0]["passage"], FIRN["passages"][0])
        self.assertEqual(check, {"statements": 2, "confirmed": 2})
        self.assertNotIn("Claims to check", guide)

    def test_only_confirmed_citations_survive(self):
        draft = ("Snow turns into firn [S1]. Firn is denser than 550 [S2]. "
                 "Glaciers are made of glass [S1]. Ice is blue [S9]. Rivers are wet.")

        def verify(system, content, limit, schema):
            if "Source: Firn" in content:
                return {"verdicts": [{"claim": 1, "supported": True, "quote": FIRN["passages"][0]}]}
            return {"verdicts": [
                {"claim": 1, "supported": True, "quote": GLACIER["passages"][0]},
                # The model approves this one but invents the quotation.
                {"claim": 2, "supported": True, "quote": "Glaciers are composed entirely of clear glass"},
                {"claim": 9, "supported": True, "quote": GLACIER["passages"][0]},
            ]}

        with patch("citations.chat_json", side_effect=verify):
            guide, cites, check = citations.finish(draft, [GLACIER, FIRN])
        self.assertEqual((len(cites), check["confirmed"]), (2, 2))
        text, _, rest = guide.partition("\n\n## Claims to check")
        self.assertEqual(text, "Snow turns into firn [[1]](https://example.org/g). Firn is denser than 550 "
                               "[[2]](https://example.org/f). Glaciers are made of glass. Ice is blue. Rivers are wet.")
        doubtful, _, listed = rest.partition("## Sources")
        self.assertIn("- Glaciers are made of glass", doubtful)
        self.assertIn("- Ice is blue", doubtful)
        self.assertNotIn("firn", doubtful)
        self.assertIn("1. [Glacier](https://example.org/g). Wikipedia.\n2. [Firn]", listed)

    def test_unsourced_guide_says_so(self):
        guide, _, _ = citations.finish("Gravity attracts.", [])
        self.assertIn("model's own knowledge", guide)
        self.assertNotIn("Claims to check", guide)


if __name__ == "__main__":
    unittest.main()
