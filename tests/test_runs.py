import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import config
import main
import pipeline
import run_state
from model_client import ResearchError
from run_state import Run


class RunTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)
        settings = patch.multiple(config, OUTPUT_DIR=self.output, RUNS_DIR=self.output / "runs")
        settings.start()
        self.addCleanup(settings.stop)
        self.printed = io.StringIO()
        for redirect in (redirect_stdout(self.printed), redirect_stderr(io.StringIO())):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def files(self):
        return {path.name for path in config.RUNS_DIR.iterdir()}

    def indexed(self, topic, letter):
        run = Run(topic, 1, pdf_index=f"pdf-{letter * 32}.sqlite3")
        run.save()
        (config.RUNS_DIR / run.pdf_index).write_text("text", encoding="utf-8")
        return run

    def test_activity_is_not_saved(self):
        run = Run("Gravity", 1)
        run.report("  Researcher")
        run.save()
        self.assertEqual(run.activity, "Researcher")
        self.assertIn("  Researcher\n", self.printed.getvalue())
        self.assertFalse(run_state.RUNTIME & set(json.loads(run.path.read_text(encoding="utf-8"))))
        self.assertEqual(run_state.load(run.path).activity, "")

    def test_execute_passes_report_to_later_stages(self):
        run = Run("Gravity", 1)
        with patch("pipeline.discuss"), patch("pipeline.summarize", return_value="Draft") as summarize, \
                patch("pipeline.finish", return_value=("Body", [], {})) as finish:
            pipeline.execute(run)
        summarize.assert_called_once_with("Gravity", [], run.report)
        finish.assert_called_once_with("Draft", [], run.report)

    def test_failed_first_save_leaves_nothing_behind(self):
        # A lone surrogate is valid JSON input that cannot be written as UTF-8.
        run = self.indexed("Gravity", "a")
        run.path.unlink()
        run.path, run.topic = None, "\ud800"
        with self.assertRaises(ValueError):
            run.save()
        self.assertEqual(self.files(), set())

    def test_wrong_field_types_are_reported(self):
        config.RUNS_DIR.mkdir()
        path = config.RUNS_DIR / "run.json"
        good = {"topic": "Gravity", "rounds": 1}
        for bad in ({"rounds": "1"}, {"rounds": True}, {"topic": None}, {"plan": {}}, {"transcript": [1]},
                    {"sources": ["a"]}, {"check": []}):
            path.write_text(json.dumps({**good, **bad}), encoding="utf-8")
            with self.subTest(bad=bad), self.assertRaisesRegex(ResearchError, "Invalid value for"):
                run_state.load(path)
        for text in ("", "[]", '{"topic": "Gra', "[" * 100000):
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ResearchError, "Cannot read saved run"):
                run_state.load(path)
        path.write_text(json.dumps({**good, "later_version": 1, "on_save": "x", "path": "x"}), encoding="utf-8")
        self.assertEqual((run_state.load(path).path, run_state.load(path).on_save), (path, None))

    def test_second_program_cannot_overwrite_a_run(self):
        run = Run("Gravity", 1)
        run.save()
        other = run_state.load(run.path)
        other.transcript.append("Researcher: kept")
        other.save()
        other.save()
        for _ in range(2):
            with self.assertRaisesRegex(ResearchError, "another program"):
                run.save()
        self.assertEqual(run_state.load(run.path).transcript, ["Researcher: kept"])
        other.path.unlink()
        with self.assertRaisesRegex(ResearchError, "another program"):
            other.save()
        self.assertEqual(self.files(), set())

    def test_delete_removes_only_the_runs_own_files(self):
        run, other = self.indexed("Gravity", "a"), self.indexed("Light", "b")
        guide = self.output / "gravity.md"
        guide.write_text("Guide", encoding="utf-8")
        run.path.with_name(run.path.name + ".tmp").write_text("{", encoding="utf-8")
        run_state.delete(run.path)
        self.assertEqual(self.files(), {other.path.name, other.pdf_index})
        self.assertTrue(guide.exists())

        for name in ("../gravity.md", other.pdf_index, other.path.name, "pdf-*.sqlite3"):
            # The topic shows that saved text cannot pass for the field either.
            tampered = Run(f'"pdf_index": "{other.pdf_index}"', 1, pdf_index=name)
            tampered.save()
            run_state.delete(tampered.path)
            self.assertEqual(self.files(), {other.path.name, other.pdf_index}, name)
        self.assertTrue(guide.exists())

        other.path.write_text(other.path.read_text(encoding="utf-8").rstrip("}\n"), encoding="utf-8")
        with self.assertRaises(ResearchError):
            run_state.load(other.path)
        run_state.delete(other.path)
        self.assertEqual(self.files(), set())

    def test_failed_delete_keeps_the_index(self):
        run = self.indexed("Gravity", "a")
        with patch("run_state.Path.unlink", side_effect=PermissionError), patch("run_state.time.sleep"), \
                self.assertRaises(PermissionError):
            run_state.delete(run.path)
        self.assertEqual(self.files(), {run.path.name, run.pdf_index})

    def test_load_waits_for_a_writer(self):
        run = Run("Gravity", 1)
        run.save()
        text = run.path.read_text(encoding="utf-8")
        with patch("run_state.Path.read_text", side_effect=[PermissionError, text]), patch("run_state.time.sleep"):
            self.assertEqual(run_state.load(run.path).topic, "Gravity")

    def test_list_stands_alone(self):
        main.main(["--list"])
        self.assertIn("No saved runs", self.printed.getvalue())
        with self.assertRaises(SystemExit):
            main.main(["--list", "--topic", "Gravity"])

    def test_list_runs(self):
        Run("Gravity", 3, transcript=["a", "b", "c"]).save()
        Run("Light", 1, transcript=["a", "b"], guide="light.md").save()
        (config.RUNS_DIR / "broken.json").write_text("{", encoding="utf-8")
        with patch("main.execute") as execute:
            main.main(["--list"])
        execute.assert_not_called()
        text = self.printed.getvalue()
        for expected in ("unfinished  1/3 rounds  Gravity", "finished    1/1 rounds  Light", "unreadable", "broken.json"):
            self.assertIn(expected, text)

    def test_runs_deleted_while_listing_are_skipped(self):
        Run("Gravity", 1).save()
        gone = config.RUNS_DIR / "gone.json"
        with patch.object(Path, "glob", return_value=[gone, *config.RUNS_DIR.iterdir()]):
            self.assertEqual(run_state.latest_unfinished().topic, "Gravity")


if __name__ == "__main__":
    unittest.main()
