import re
import time
import unittest
from unittest.mock import patch

import citations
import discussion
import summarizer
from model_client import ResearchError
from run_state import Run

PASSAGE = ("Glaciers are not made of pure glass in any part of the known world today. At depth ice reaches 830 "
           "and firn 550 kilograms per cubic metre. It is not true that snow turns into solid rock overnight.")
CHINESE = "积雪在压力下逐渐变成粒雪，密度为550公斤每立方米。粒雪不会在一夜之间变成坚硬的冰。"


def source(number, *passages, **details):
    return {"id": number, "title": f"Title {number}", "url": f"https://example.org/{number}",
            "kind": "Wikipedia", "passages": list(passages), **details}


def approve(quote):
    """Stand in for a model that supports every claim with one quote."""
    return lambda *args: {"verdicts": [{"claim": n, "supported": True, "quote": quote} for n in range(1, 7)]}


def quoted(quote, passage=PASSAGE):
    match = citations.find_quote(quote, [passage])
    return match and match[0]


class CitationTests(unittest.TestCase):
    def claims(self, body):
        return [(claim["text"], claim["ids"]) for claim in citations.find_claims(citations.normalize(body))]

    def uncited(self, body):
        return [claim["text"] for claim in citations.find_uncited(body)]

    def check(self, claim, quote, passage):
        with patch("citations.chat_json", side_effect=approve(quote)):
            return bool(citations.supported(source(1, passage), [claim], lambda message: None))

    def test_a_changed_quote_is_rejected(self):
        for quote in ("Glaciers are made of pure glass in any part of the known world today",
                      "Glaciers are never made of pure glass in any part of the known world today",
                      "any part of the known world today at depth ice reaches 830 and firn 990 kilograms",
                      "at depth ice reaches 830 and water 550 kilograms per cubic metre",
                      "ice reaches 830 and firn 550 kilograms per square metre",
                      # The source denies these two, which the quotes leave out.
                      "snow turns into solid rock overnight", "made of pure glass in any part of the known world",
                      # Two separate sentences do not make one quote.
                      "Glaciers are not made of pure glass in any part. Snow turns into solid rock overnight"):
            with self.subTest(quote):
                self.assertIsNone(quoted(quote))

    def test_small_copying_slips_return_the_source_wording(self):
        for quote, expected in (
                ("glaciers are not made of pure glass in any part of known world", PASSAGE[:66]),
                ("Glacier are not made of pure glass in any part of the known world", PASSAGE[:66]),
                ("the ice reaches 830 and firn 550 kilograms per cubic metre", None),
                ("At depth ice reaches 830 and the firn 550 kilograms per cubic metre.",
                 "At depth ice reaches 830 and firn 550 kilograms per cubic metre")):
            with self.subTest(quote):
                self.assertEqual(quoted(quote), expected)
        self.assertEqual(quoted("all of the ﬁrn accumulates slowly over many years", "All of the firn accumu- lates slowly over many years."),
                         "All of the firn accumu- lates slowly over many years")

    def test_unspaced_scripts_can_be_quoted(self):
        self.assertEqual(quoted("积雪在压力下逐渐变成粒雪", CHINESE), "积雪在压力下逐渐变成粒雪")
        self.assertIsNone(quoted("粒雪会在一夜之间变成坚硬的冰", CHINESE))
        self.assertIsNone(quoted("粒雪", CHINESE))
        self.assertTrue(self.check("粒雪的密度为550公斤", "密度为550公斤每立方米", CHINESE))
        self.assertFalse(self.check("粒雪的密度为830公斤", "密度为550公斤每立方米", CHINESE))
        self.assertEqual(self.claims("积雪变成粒雪。粒雪的密度很高[S1]。冰会流动。"), [("粒雪的密度很高", [1])])
        # An English claim shares no term with this source, which is still checked.
        self.assertTrue(self.check("Snow becomes firn", "积雪在压力下逐渐变成粒雪", CHINESE))

    def test_numbers(self):
        for text, expected in (
                ("1,200 and 1\u202f200", {"1200"}), ("pairs 1,2", {"1", "2"}), (".5 mm", {"0.5"}),
                ("from −5 to 5 °C", {"-5", "5"}), ("minus 5", {"-5"}), ("5-10% in 1990–2000", {"5", "10", "1990", "2000"}),
                ("10³ or 10^{3} or 10^3", {"10^3"}), ("10⁻³", {"10^-3"}), ("103", {"103"}), ("٣٤ and ３４", {"34"}),
                ("密度为830公斤", {"830"}), ("550 kg/m³ or m^3", {"550"}), ("E = mc² and CO₂", {"c^2"}),
                ("COVID-19", {"19"}), ("2½", {"2", "1"})):
            with self.subTest(text):
                self.assertEqual(citations.numbers(text), expected)

    def test_figures_must_match_the_source(self):
        quote = "the star has a mass of about"
        for claim, passage, expected in (
                ("The mass is 2×10³⁰ kg", "The star has a mass of about 2×1030 kg.", True),
                ("The mass is 2×10³⁰ kg", "The star has a mass of about 2×10³⁰ kg.", True),
                ("The mass is 2×10³¹ kg", "The star has a mass of about 2×1030 kg.", False),
                ("The mass is 1030 kg", "The star has a mass of about 10³⁰ kg.", False),
                ("The charge is -5", "The star has a mass of about 5 and a charge.", False)):
            with self.subTest(claim):
                self.assertIs(self.check(claim, quote, passage), expected)
        # The passage mentions 830, but the quoted part gives firn another figure.
        self.assertFalse(self.check("Firn reaches 830 kilograms", "and firn 550 kilograms per cubic metre", PASSAGE))
        self.assertTrue(self.check("Firn reaches 550 kilograms", "and firn 550 kilograms per cubic metre", PASSAGE))

    def test_lookalike_figures_are_not_confirmed(self):
        for claim, quote in (
                ("Most natural uranium is ²³⁵U", "most natural uranium is ²³⁸U in ore"),
                ("Firn is 550 kg/m^2", "the firn here is 550 kg/m^3"), ("Firn is 550 kg/m²", "the firn here is 550 kg/m3"),
                ("The town had 10^3 people", "the town had some 103 people"),
                ("There are 2^5 states", "there are some 25 states"),
                ("Firn is 12 years old", "the firn is rather old [12] in places")):
            with self.subTest(claim):
                self.assertFalse(self.check(claim, quote, quote + "."))
        for claim, quote in (("Most is ²³⁸U", "most natural uranium is ²³⁸U in ore"),
                             ("Firn is 550 kg/m³", "the firn here is 550 kg m⁻³"),
                             ("Firn is 550 kg/m³", "firn is 550 kilograms per cubic metre")):
            with self.subTest(claim):
                self.assertTrue(self.check(claim, quote, quote + "."))
        # One matching figure does not excuse another that the quote contradicts.
        passage = "In 1990 firn reached 550 kg. Ice reached 830."
        self.assertFalse(self.check("Firn reached 830 in 1990", "in 1990 firn reached 550 kg", passage))
        self.assertTrue(self.check("Ice was 550 in 1990", "the ice then reached 550 kg",
                                   "In 1990 we drilled. The ice then reached 550 kg."))

    def test_reference_numbers_and_accents_do_not_hide_a_quote(self):
        passage = "Ice covers much of all land on Earth [12] and much of the sea [3, 4]."
        for quote in (passage, "Ice covers much of all land on Earth and much of the sea."):
            self.assertEqual(citations.find_quote(quote, [passage])[1], passage)
        self.assertTrue(citations.find_quote("the work of Poincaré on orbits", ["See the work of Poincare\u0301 on orbits."]))

    def test_denials_outside_the_quote_are_noticed(self):
        quote = "glaciers can flow uphill over ridges"
        for before, after in (("The data do not support the claim that ", ""), ("None of the trials showed that ", ""),
                              ("The trials failed to show that ", ""), ("The claim that ", " is false")):
            with self.subTest(before):
                self.assertIsNone(citations.find_quote(quote, [before + quote + after + "."]))
        for before in ("Glaciers do not stay still because ", "There is no doubt that ", "This is not ice but "):
            with self.subTest(before):
                self.assertTrue(citations.find_quote(quote, [before + quote + "."]))

    def test_a_marker_inside_bold_ends_its_sentence(self):
        self.assertEqual(self.claims("**Ice floats on cold water. [S1]** Rocks sink in warm water. [S2]")[1],
                         ("Rocks sink in warm water.", [2]))

    def test_code_and_formulas_do_not_hide_later_claims(self):
        for block in ("1. ```bash\n   ls\n   ```", "~~~\n```\n~~~", "```x = 1``` is code.", "$$\nv = 3\n$$", "$$ v"):
            with self.subTest(block):
                self.assertIn(("Firn is dense snow", [1]), self.claims(block + "\n\nFirn is dense snow [S1]."))

    def test_normalize_keeps_brackets_that_are_content(self):
        for text in ("Set v = [3] and f(x)[1].", "$$\nv = [3]\n$$", "~~~python\nx = [1]\n~~~", "``x = [1]`` here",
                     "The set contains [5] elements.", "| a | [2] |", "\\[ v = [3] \\]", "In [1984] and [0, 1]."):
            with self.subTest(text):
                self.assertEqual(citations.normalize(text), text)
        self.assertEqual(citations.normalize("Ice flows [12]. Firn is dense.[3][4] Snow falls [5]"),
                         "Ice flows. Firn is dense. Snow falls")
        self.assertNotRegex(citations.normalize("Ice [[1] [2]](http://x) flows."), r"\[\[\d+\]\]\(")

    def test_only_a_list_of_sources_is_cut_from_the_end(self):
        for ending in ("## References\n- [S1] A\n\nIn short, glaciers flow.", "## Sources\nRivers carry silt [S1].",
                       "## Sources\n- Rivers carry silt [S1].", "```python\n# Sources\nurls = 1\n```\n\nThe end."):
            with self.subTest(ending):
                self.assertEqual(summarizer.guide_text("Ice.\n\n" + ending), "Ice.\n\n" + ending)
        for ending in ("## Sources\n\n1. [S1] Glacier\n2. Firn, Wikipedia", "**References**\n[1] https://example.org"):
            with self.subTest(ending):
                self.assertEqual(summarizer.guide_text("Ice.\n\n" + ending), "Ice.")

    def test_damaged_and_repetitive_drafts_finish(self):
        citations.finish("Lone \ud800 surrogate [S1].", [])
        started = time.monotonic()
        for draft in (" " * 50_000, "a [S1]\n" * 1000, "[S" + "1" * 50_000, "[" * 50_000, "`" * 50_000, "$ " * 20_000):
            citations.finish(draft, [])
        self.assertLess(time.monotonic() - started, 10)

    def test_claim_boundaries(self):
        for body, expected in (
                ("As Dr. Smith showed in Fig. 3, firn is dense [S1].", "As Dr. Smith showed in Fig. 3, firn is dense"),
                ("It rose, cf. Smith et al. 2019 and No. 5, in the U.S. Arctic [S1].",
                 "It rose, cf. Smith et al. 2019 and No. 5, in the U.S. Arctic"),
                ("Ice is blue. Firn weighs 0.5 kg [S1].", "Firn weighs 0.5 kg"),
                ("He said \"ice is blue.\" Firn is dense [S1].", "Firn is dense"),
                ("**Ice is blue.** Firn is dense [S1].", "Firn is dense"),
                ("**Firn is dense [S1].**", "Firn is dense"),
                ("Firn is dense.** [S1] Snow is light.", "Firn is dense."),
                ("Is it? Firn is a dense\nkind of old snow. [S1]", "Firn is a dense kind of old snow."),
                ("Firn is a dense kind of snow.\n[S1]", "Firn is a dense kind of snow."),
                ("> Ice is blue. Firn is a dense\n> kind of snow [S1].", "Firn is a dense kind of snow"),
                ("- Ice is blue\n  1. Firn is dense [S1]\n", "Firn is dense"),
                ("Ice reached this height in\n1990. Firn is dense [S1].", "Firn is dense"),
                ("| Firn | 550 kg | [S1] |", "Firn | 550 kg"),
                ("| Firn [S1] | 550 kg |", "Firn | 550 kg"),
                ("According to [S1], firn is dense. Ice is blue.", "According to, firn is dense."),
                ("Ice is blue. [S1] says firn is dense.", "Ice is blue."),
                ("```\nx = 1 [S1]\n```", "")):
            with self.subTest(body):
                self.assertEqual(self.claims(body), [(expected, [1])])

    def test_uncited_sentences_may_wrap(self):
        body = "Firn is a dense kind of old snow that\nforms over years. Ice is\nblue.\n\nA new paragraph that has no end"
        self.assertEqual(self.uncited(body), ["Firn is a dense kind of old snow that forms over years."])
        self.assertEqual(self.uncited("积雪在压力下逐渐变成密度更高的粒雪。"), ["积雪在压力下逐渐变成密度更高的粒雪。"])

    def test_marker_spellings(self):
        for text, expected in (("[S1, S2]", "[S1][S2]"), ("[S1], [S2]", "[S1][S2]"), ("[S1 and S2]", "[S1][S2]"),
                               ("[S1, p. 4]", "[S1]"), ("[[S1]](https://example.org)", "[S1]"), ("[S1](#pdf-1)", "[S1]")):
            with self.subTest(text):
                self.assertEqual(citations.normalize(f"Ice flows {text}."), f"Ice flows {expected}.")

    def test_the_model_cannot_number_its_own_citations(self):
        draft = "Ice flows [[7]](https://example.org/x) downhill [12]. Use `a [1]` or $x [2]$.\n\n```\nb [3]"
        guide, cites, _ = citations.finish(draft, [], lambda message: None)
        self.assertTrue(guide.startswith("Ice flows  downhill. Use `a [1]` or $x [2]$.\n\n```\nb [3]"))
        self.assertEqual(cites, [])

    def test_a_repeated_sentence_gets_the_same_citation(self):
        sentence = "Firn is a dense kind of old snow"
        sources = [source(1, sentence + "."), source(2, "Old snow is dense, a kind of firn, firn, firn.")]

        def verify(system, content, limit, schema):
            return approve(sentence)() if "Source: Title 1" in content else {"verdicts": []}

        with patch("citations.chat_json", side_effect=verify):
            guide, cites, check = citations.finish(f"{sentence} [S1]. {sentence} [S2].", sources, lambda message: None)
        self.assertEqual((len(cites), check), (2, {"statements": 1, "confirmed": 1}))
        self.assertNotIn("Claims to check", guide)

    def test_progress_comes_before_each_call_and_can_stop_the_check(self):
        events = []
        body = " ".join(f"Glacier number {n} is made of ice [S1]." for n in range(8))
        with patch("citations.chat_json", side_effect=lambda *args: events.append("call")):
            citations.finish(body, [source(1, PASSAGE)], events.append)
        self.assertEqual(events, ["Checking 6 statements against Title 1", "call",
                                  "Checking 2 statements against Title 1", "call"])
        with patch("citations.chat_json") as chat, self.assertRaises(KeyboardInterrupt):
            citations.finish(body, [source(1, PASSAGE)], unittest.mock.Mock(side_effect=KeyboardInterrupt))
        chat.assert_not_called()

    def test_source_details_cannot_add_markup(self):
        page = source(1, "Firn is a dense kind of snow.", url="#pdf-1-page-3", title="<b>a</b>.pdf", kind="Ice <i>, 2020")
        with patch("citations.chat_json", side_effect=approve("Firn is a dense kind of snow")):
            guide, _, _ = citations.finish("Firn is a dense kind of snow [S1].", [page], lambda message: None)
        self.assertIn('1. <a id="pdf-1-page-3"></a>\\<b\\>a\\</b\\>.pdf. Ice \\<i\\>, 2020.\n', guide)
        self.assertEqual(re.findall(r"(?<!\\)<\w+", guide), ["<a"])


class SynthesisTests(unittest.TestCase):
    def test_discussion_reports_each_step(self):
        run = Run("Ice", 1)
        with patch.object(run, "report", create=True) as report, patch("discussion.sources.gather", return_value=""), \
                patch.object(Run, "save"), patch("discussion.chat", return_value="reply"), \
                patch("discussion.chat_json", return_value={"question": "Why?", "query": "ice flow"}), \
                patch("builtins.print"):
            discussion.discuss(run)
        self.assertEqual([call.args[0] for call in report.call_args_list],
                         ["Choosing a question", 'Searching for "ice flow"', "Researcher is responding",
                          "Critical Analyst is responding"])

    def test_wrapping_is_removed(self):
        code = "```python\nx = 1\n```"
        for reply, expected in (
                ("```markdown\n\n# Ice\n\nIce flows.\n```", "Ice flows."),
                (f"```markdown\n# Ice\n{code}\n```", code),
                (f"```markdown\n# Ice\n{code}", code),
                ("```\n# Ice\nIce flows.\n```", "Ice flows."),
                ("```\na\n```\nIce flows.\n```\nb\n```", "```\na\n```\nIce flows.\n```\nb\n```"),
                ("\n\n# Ice\nIce flows.", "Ice flows."),
                ("Ice flows.\n\n## Sources\n\n- [S1] Glacier\n- [S2] Firn", "Ice flows."),
                ("Ice flows.\n\n**References:**\n1. Glacier", "Ice flows."),
                ("## Sources\nSun.\n\n## Uses\nHeat.", "## Sources\nSun.\n\n## Uses\nHeat."),
                ("## Sources of error\nDrift.", "## Sources of error\nDrift.")):
            with self.subTest(reply):
                self.assertEqual(summarizer.guide_text(reply), expected)
        with patch("summarizer.chat", return_value="# Only a title"), self.assertRaises(ResearchError):
            summarizer.summarize("Ice", ["turn"], lambda message: None)

    def test_progress_and_a_part_that_does_not_shrink(self):
        events = []
        text = "first " * 2400 + "second " * 200
        replies = iter(["long " * 4000, "short"])
        with patch("summarizer.chat", side_effect=lambda *args: events.append("call") or next(replies)):
            notes = summarizer.condense("Ice", text, 15200, events.append)
        self.assertTrue(notes.startswith("first") and notes.endswith("short"))
        self.assertEqual(events, ["Condensing earlier material, part 1 of 2", "call",
                                  "Condensing earlier material, part 2 of 2", "call"])


if __name__ == "__main__":
    unittest.main()
