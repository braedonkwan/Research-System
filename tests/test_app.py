import base64
import http.client
import json
import os
import socket
import threading
import time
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

    def test_report_shows_the_activity_and_stops_without_a_save(self):
        reported, release = threading.Event(), threading.Event()

        def execute(run):
            run.report("  Researcher")
            reported.set()
            release.wait(10)
            run.report("Critical Analyst")
            self.fail("The run continued after it was stopped")

        with patch("app.execute", side_effect=execute):
            path = "/api/runs/" + self.request("POST", "/api/runs", {"topic": "Gravity", "rounds": 1})[1]["id"]
            self.assertTrue(reported.wait(10))
            self.assertEqual(self.request("GET", path)[1]["activity"], "Researcher")
            self.request("POST", path + "/stop", {})
            release.set()
            self.wait()
        run = self.request("GET", path)[1]
        self.assertEqual((run["status"], run["activity"], run["error"]), ("paused", "", ""))
        self.assertNotIn("saved", run)

    def test_indexing_does_not_block_other_requests(self):
        indexing, release = threading.Event(), threading.Event()
        other = Run("Light", 1)
        other.save()

        def extract(*args):
            indexing.set()
            release.wait(10)
            return ["Gravity attracts matter."]

        data = {"topic": "Gravity", "rounds": 1, "pdfs": [{"name": "a.pdf", "data": "JVBERi0="}]}
        replies = []
        with patch("app.execute"), patch("pdfs.extract", side_effect=extract):
            first = threading.Thread(target=lambda: replies.append(self.request("POST", "/api/runs", data)))
            first.start()
            self.assertTrue(indexing.wait(10))
            self.assertEqual(self.request("POST", "/api/runs", {"topic": "Light", "rounds": 1})[0], 409)
            path = "/api/runs/" + other.path.stem
            self.assertEqual(self.request("POST", path + "/stop", {})[0], 409)
            self.assertEqual(self.request("POST", path + "/delete", {})[0], 200)
            release.set()
            first.join(10)
            self.assertEqual(replies[0][0], 201)
            self.wait()
            # A failed start frees the slot and leaves no index that no run mentions.
            with patch("run_state.os.fsync", side_effect=OSError("disk full")):
                self.assertEqual(self.request("POST", "/api/runs", data), (500, {"error": "disk full"}))
            self.assertEqual(len(list(config.RUNS_DIR.iterdir())), 2)
            self.assertEqual(self.request("POST", "/api/runs", {"topic": "Light", "rounds": 1})[0], 201)
            self.wait()

    def test_delete(self):
        started, release = threading.Event(), threading.Event()

        def execute(run):
            started.set()
            release.wait(10)

        with patch("app.execute", side_effect=execute), patch("pdfs.extract", return_value=["Gravity attracts."]):
            name = self.request("POST", "/api/runs", {"topic": "Gravity", "rounds": 1, "pdfs": [
                {"name": "a.pdf", "data": "JVBERi0="}]})[1]["id"]
            path = f"/api/runs/{name}/delete"
            self.assertTrue(started.wait(10))
            self.assertEqual(self.request("POST", path, {})[0], 409)
            release.set()
            self.wait()
        self.assertEqual(self.request("POST", path, {}, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.request("POST", path, [])[0], 400)
        self.assertEqual(self.request("POST", "/api/runs/..%2f..%2fconfig/delete", {})[0], 404)
        self.assertEqual(len(list(config.RUNS_DIR.iterdir())), 2)
        self.assertEqual(self.request("POST", path, {}), (200, {"id": name}))
        self.assertEqual(list(config.RUNS_DIR.iterdir()), [])
        self.assertEqual(self.request("POST", path, {})[0], 404)

    def test_unexpected_errors_and_bad_requests_get_a_reply(self):
        with patch("app.model_status", side_effect=KeyError("name")):
            status, reply = self.request("GET", "/api/status")
        self.assertEqual(status, 500)
        self.assertIn("KeyError", reply["error"])
        for length in ("-1", "ten", "1_0"):
            self.assertEqual(self.request("POST", "/api/runs", None, {"Content-Length": length})[0], 400, length)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("POST", "/api/runs", "[" * 60000, {"Content-Type": "application/json"})
        self.assertEqual(connection.getresponse().status, 400)
        self.assertEqual(self.request("POST", "/elsewhere/stop", {})[0], 404)

    def test_refused_upload_is_read_so_that_the_reply_arrives(self):
        big = {"question": "x" * 30_000_000}
        self.assertEqual(self.request("POST", "/api/runs/any/continue", big)[0], 413)
        self.assertEqual(self.request("POST", "/api/runs", big, {"Origin": "https://evil.example"})[0], 403)

    def test_disconnected_browser_is_ignored(self):
        Run("Gravity", 1, transcript=["x" * 20_000_000]).save()
        name = next(config.RUNS_DIR.glob("*.json")).stem
        with patch.object(self.server, "handle_error") as problem:
            with socket.create_connection(("127.0.0.1", self.port)) as client:
                client.sendall(f"GET /api/runs/{name} HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode())
                client.recv(10)
            time.sleep(0.3)
            self.assertEqual(self.request("GET", "/api/runs")[0], 200)
        problem.assert_not_called()

    def test_listing_reads_only_changed_runs(self):
        runs = [Run(topic, 1, transcript=["a"]) for topic in ("Gravity", "Light")]
        for age, run in enumerate(runs):
            run.save()
            os.utime(run.path, (1000 - age, 1000 - age))
        (config.RUNS_DIR / "broken.json").write_text('{"topic": "Ice", "rounds": "3"}', encoding="utf-8")
        with patch("app.load", wraps=app.load) as load:
            first = self.request("GET", "/api/runs")[1]
            self.assertEqual([(run["topic"], run["turns"], run["status"]) for run in first],
                             [("Gravity", 1, "paused"), ("Light", 1, "paused")])
            self.assertEqual(self.request("GET", "/api/runs")[1], first)
            self.assertEqual(load.call_count, 3)
            runs[1].guide = "guide.md"
            runs[1].save()
            latest = self.request("GET", "/api/runs")[1][0]
            self.assertEqual((latest["topic"], latest["status"]), ("Light", "done"))
            self.assertEqual(load.call_count, 4)

    def test_port_out_of_range(self):
        with self.assertRaises(SystemExit) as stopped:
            app.main(["--port", "99999", "--no-browser"])
        self.assertIn("Cannot use port 99999", stopped.exception.code)


if __name__ == "__main__":
    unittest.main()
