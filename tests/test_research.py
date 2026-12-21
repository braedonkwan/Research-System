import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import config
import discussion
import main
import prompts
import summarizer
from model_client import ResearchError, size


class ResearchTests(unittest.TestCase):
    def test_input_modes(self):
        for args, answers in [
            ([], ["", "Gravity", "0", "2"]),
            (["--rounds", "2"], ["Gravity"]),
            (["--topic", "Gravity"], ["2"]),
            (["--topic", "Gravity", "--rounds", "2"], []),
        ]:
            with self.subTest(args=args), patch("builtins.input", side_effect=answers) as ask, \
                    patch("main.discuss") as run, patch("main.summarize"), patch("main.save"):
                main.main(args)
                run.assert_called_once_with("Gravity", 2)
                self.assertEqual(ask.call_count, len(answers))

    def test_invalid_input(self):
        for value in ("0", "-1", "1.2", ""):
            with self.assertRaises(ValueError):
                main.positive_rounds(value)
        with self.assertRaises(ValueError):
            main.clean_topic("   ")

    def test_rounds_and_synthesis(self):
        with patch("discussion.chat", side_effect=["first", "second", "third", "fourth"]) as turns:
            transcript = discussion.discuss("Gravity", 2)
        self.assertEqual(turns.call_count, 4)
        for index, call in enumerate(turns.call_args_list):
            self.assertIn(discussion.AGENTS[index % 2][1], call.args[0])
            if index:
                self.assertIn(transcript[index - 1], call.args[1])
        with patch("summarizer.chat", return_value="## Overview\nGravity attracts.") as writer:
            document = summarizer.summarize("Gravity", transcript)
        self.assertEqual(writer.call_args.args[0], prompts.SUMMARY)
        for turn in transcript:
            self.assertIn(turn, writer.call_args.args[1])
        self.assertEqual(document, "# Gravity\n\n## Overview\nGravity attracts.\n")

    def test_large_discussion(self):
        with patch("discussion.chat", return_value="detail " * 300) as turns, \
                patch("summarizer.chat", return_value="short notes") as notes:
            transcript = discussion.discuss("Gravity", 10)
            self.assertTrue(notes.called)
            self.assertEqual(len(transcript), 20)
            self.assertIn("short notes", turns.call_args.args[1])
            self.assertIn(transcript[-2], turns.call_args.args[1])
            summarizer.summarize("Gravity", transcript)
            self.assertEqual(notes.call_args.args[0], prompts.SUMMARY)

    def test_unicode_chunks_and_stalled_compression(self):
        text = "🌍 orbit. " * 500
        parts = list(summarizer.chunks(text, 101))
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(size(part) <= 101 for part in parts))
        with patch("summarizer.chat", return_value=text), self.assertRaises(ResearchError):
            summarizer.condense("Orbit", text, 1000)

    def test_save(self):
        with TemporaryDirectory() as directory, patch.object(config, "OUTPUT_DIR", Path(directory)):
            first = main.save("A / B?", "α")
            second = main.save("A / B?", "β")
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_text(encoding="utf-8"), "α")
            self.assertEqual(second.read_text(encoding="utf-8"), "β")
            self.assertEqual(first.parent, Path(directory))
            self.assertEqual(first.suffix, ".md")
