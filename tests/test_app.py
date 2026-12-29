import base64
import http.client
import json
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app
import config
from model_client import ResearchError
from run_state import Run


class AppTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        output = Path(directory.name)
        self.server = app.Server(0)
        self.port = self.server.server_address[1]
        for patcher in (patch.object(config, "OUTPUT_DIR", output), patch.object(config, "RUNS_DIR", output / "runs")):
            patcher.start()
            self.addCleanup(patcher.stop)
        for redirect in (redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, data=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        headers = {"Content-Type": "application/json", **(headers or {})}
        connection.request(method, path, None if data is None else json.dumps(data), headers)
        response = connection.getresponse()
        body = response.read()
        return response.status, json.loads(body) if "json" in response.headers["Content-Type"] else body

    def wait(self):
        thread = self.server.jobs.thread
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def test_serves_only_its_own_files(self):
        for path in app.FILES:
            self.assertEqual(self.request("GET", path)[0], 200)
        Run("Secret", 1).save()
        for path in ("/app.py", "/../config.py", "/api/runs/../../config", "/api/runs/%2e%2e%2fconfig", "/api/runs/*"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_rejects_other_websites(self):
        data = {"topic": "Gravity", "rounds": 1}
        with patch("app.execute") as execute:
            for headers in ({"Host": "evil.example"}, {"Origin": "https://evil.example"}, {"Origin": "null"}):
                self.assertEqual(self.request("POST", "/api/runs", data, headers)[0], 403, headers)
            self.assertEqual(self.request("POST", "/api/runs", data, {"Content-Type": "text/plain"})[0], 415)
            self.assertEqual(self.request("GET", "/api/runs", headers={"Host": "evil.example"})[0], 403)
        execute.assert_not_called()

    def test_rejects_invalid_input(self):
        for data in ({}, {"topic": " ", "rounds": 1}, {"topic": "Gravity", "rounds": 0}, {"topic": 5, "rounds": 1},
                     {"topic": "Gravity", "rounds": True}, []):
            self.assertEqual(self.request("POST", "/api/runs", data)[0], 400, data)
        self.assertEqual(self.request("GET", "/api/runs"), (200, []))

    def test_pdf_upload_validation_and_index_metadata(self):
        data = {"topic": "Gravity", "rounds": 1, "offline": True}
        with patch("app.execute") as execute:
            for upload in ("server.pdf", {"name": "file.pdf", "data": "bad!"}, {"name": "file.pdf"}):
                self.assertEqual(self.request("POST", "/api/runs", {**data, "pdfs": [upload]})[0], 400)
            execute.assert_not_called()
            self.assertEqual(self.request("GET", "/api/runs"), (200, []))
            pdf = b"%PDF-1.4" + b" " * app.MAX_REQUEST
            data["pdfs"] = [{"name": "paper.pdf", "data": base64.b64encode(pdf).decode()}]
            with patch("pdfs.extract", return_value=["Gravity attracts matter."]) as extract:
                status, created = self.request("POST", "/api/runs", data)
            extract.assert_called_once_with("paper.pdf", pdf, config.PDF_MAX_PAGES)
            self.assertEqual(status, 201)
            self.wait()
        run = self.request("GET", "/api/runs/" + created["id"])[1]
        self.assertEqual(run["pdfs"], [{"name": "paper.pdf", "pages": 1, "passages": 1}])
        self.assertNotIn("pdf_index", run)
        self.assertNotIn("Gravity attracts matter.", json.dumps(run))

    def test_one_run_at_a_time_and_stop(self):
        started, release = threading.Event(), threading.Event()

        def execute(run):
            started.set()
            release.wait(10)
            run.transcript.append("Researcher: hello")
            run.save()
            self.fail("The run continued after it was stopped")

        with patch("app.execute", side_effect=execute):
            status, created = self.request("POST", "/api/runs", {"topic": "Gravity", "rounds": 2})
            self.assertEqual(status, 201)
            self.assertTrue(started.wait(10))
            path = "/api/runs/" + created["id"]
            self.assertEqual(self.request("GET", path)[1]["status"], "running")
            self.assertEqual(self.request("POST", "/api/runs", {"topic": "Light", "rounds": 1})[0], 409)
            self.assertEqual(self.request("POST", path + "/stop", {})[0], 200)
            self.assertEqual(self.request("GET", path)[1]["status"], "stopping")
            release.set()
            self.wait()
        run = self.request("GET", path)[1]
        self.assertEqual((run["status"], run["transcript"], run["error"]), ("paused", ["Researcher: hello"], ""))
        self.assertEqual(len(self.request("GET", "/api/runs")[1]), 1)

    def test_failure_is_reported_and_can_continue(self):
        with patch("app.execute", side_effect=ResearchError("Ollama is down")):
            created = self.request("POST", "/api/runs", {"topic": "Gravity", "rounds": 1})[1]
            self.wait()
        path = "/api/runs/" + created["id"]
        run = self.request("GET", path)[1]
        self.assertEqual((run["status"], run["error"]), ("failed", "Ollama is down"))

        def execute(run):
            run.guide, run.body = "guide.md", "Done."
            run.save()

        with patch("app.execute", side_effect=execute):
            self.assertEqual(self.request("POST", path + "/continue", {})[0], 200)
            self.wait()
        self.assertEqual(self.request("GET", path)[1]["status"], "done")
        self.assertEqual(self.request("POST", path + "/continue", {})[0], 400)
        with patch("app.execute") as again:
            self.assertEqual(self.request("POST", path + "/continue", {"question": "Why?"})[0], 200)
            self.wait()
        self.assertEqual(again.call_args.args[0].requests, ["Why?"])


if __name__ == "__main__":
    unittest.main()
