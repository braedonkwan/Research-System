"""Local web app for starting, watching and reading research runs."""
import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
from urllib.parse import unquote
import webbrowser

import config
import pdfs
from model_client import ResearchError, model_status
from pipeline import clean_topic, execute, extend, positive_rounds
from run_state import Run, delete, load, saved_runs

WEB = Path(__file__).resolve().parent / "web"
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
MAX_REQUEST = 65536
DRAIN_SECONDS = 20


class Stopped(Exception):
    pass


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Jobs:
    """Run one research job at a time, because the model server is shared."""

    def __init__(self):
        self.lock = threading.Lock()
        self.run = None
        self.thread = None
        self.stopping = threading.Event()
        self.preparing = None  # id of the run being prepared, empty for a new one
        self.errors = {}
        self.summaries = {}    # path: (file version, summary), so that listing reads only changed runs

    def start(self, prepare, name=""):
        """Start the run that prepare() returns, unless another one is active."""
        with self.lock:
            if self.run:
                raise RequestError(409, f"Already researching \"{self.run.topic}\". Stop it or wait for it to finish.")
            if self.preparing is not None:
                raise RequestError(409, "Another run is being prepared. Try again when it has started.")
            self.preparing = name
        try:
            # Indexing PDFs can take minutes, so other requests must not wait for the lock meanwhile.
            run = prepare()
            run.save()
            with self.lock:
                self.stopping.clear()
                self.errors.pop(run.path.stem, None)
                run.on_save = self.check_stop
                self.thread = threading.Thread(target=self.work, args=(run,), daemon=True)
                self.thread.start()
                self.run = run
            return run.path.stem
        finally:
            self.preparing = None

    def check_stop(self):
        if self.stopping.is_set():
            raise Stopped

    def work(self, run):
        try:
            execute(run)
        except Stopped:
            pass
        except (ResearchError, OSError, ValueError) as exc:
            self.errors[run.path.stem] = str(exc)
        except Exception as exc:
            traceback.print_exc()
            self.errors[run.path.stem] = f"Unexpected error: {exc!r}. See the terminal for details."
        finally:
            with self.lock:
                self.run = None

    def stop(self, name):
        with self.lock:
            if not self.run or self.run.path.stem != name:
                raise RequestError(409, "This run is not active.")
            self.stopping.set()

    def delete(self, name):
        with self.lock:
            if name == self.preparing or (self.run and self.run.path.stem == name):
                raise RequestError(409, "This run is active. Stop it before deleting it.")
            delete(locate(name))
            self.errors.pop(name, None)

    def view(self, name, guide, active):
        if active:
            status = "stopping" if self.stopping.is_set() else "running"
        elif guide:
            status = "done"
        else:
            status = "failed" if name in self.errors else "paused"
        return {"id": name, "status": status, "error": self.errors.get(name, "")}


def locate(name):
    # Match against the directory listing so that a name can never point elsewhere.
    for path in config.RUNS_DIR.glob("*.json"):
        if path.stem == name:
            return path
    raise RequestError(404, "No such run.")


def find(jobs, name):
    """Return a run and whether it is active. Its own thread may finish it at any moment."""
    active = jobs.run
    if active and active.path.stem == name:
        return active, True
    return load(locate(name)), False


def summarize(run):
    return {"topic": run.topic, "rounds": run.rounds, "check": run.check, "turns": len(run.transcript)}


def list_runs(jobs):
    entries = []
    summaries = {}
    active = jobs.run
    for path, file in saved_runs():
        if active and active.path == path:
            entries.append({**jobs.view(path.stem, "", True), **summarize(active), "updated": file.st_mtime})
            continue
        version = (file.st_mtime_ns, file.st_size)
        known, guide, summary = jobs.summaries.get(path, (None, "", None))
        if known != version:
            try:
                run = load(path)
                guide, summary = run.guide, summarize(run)
            except ResearchError as exc:
                print(f"Skipped {path}: {exc}", file=sys.stderr)
                if isinstance(exc.__cause__, OSError):
                    continue  # Possibly readable again next time.
                summary = None
        summaries[path] = version, guide, summary
        if summary:
            entries.append({**jobs.view(path.stem, guide, False), **summary, "updated": file.st_mtime})
    jobs.summaries = summaries
    return entries


def field(data, name, kind, default):
    value = data.get(name, default)
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise RequestError(400, f"Invalid value for {name}.")
    return value


def uploaded_pdfs(files):
    for item in files:
        if not isinstance(item, dict):
            raise RequestError(400, "Send each PDF with a name and base64 data.")
        name = field(item, "name", str, "")
        encoded = field(item, "data", str, "")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise RequestError(400, "Invalid base64 PDF data.") from exc
        yield name, data


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body, kind="application/json"):
        if kind == "application/json":
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                         "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def drain(self):
        """Read a refused upload, since closing with data waiting can reset the connection before the reply is seen."""
        deadline = time.monotonic() + DRAIN_SECONDS
        self.connection.settimeout(DRAIN_SECONDS)
        while self.unread > 0 and time.monotonic() < deadline:
            data = self.rfile.read1(min(self.unread, MAX_REQUEST))  # Returns what has arrived, so the deadline holds.
            if not data:
                break
            self.unread -= len(data)

    def handle_request(self, action):
        # Other websites can send requests to local servers, so accept only this app's own address.
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts |= {"127.0.0.1", "localhost"}  # Browsers leave out the default port.
        origin = self.headers.get("Origin")
        length = self.headers.get("Content-Length") or "0"
        self.unread = int(length) if length.isascii() and length.isdigit() and len(length) < 19 else -1
        try:
            if self.headers.get("Host") not in hosts or (origin and origin.partition("://")[2] not in hosts):
                raise RequestError(403, "Open this app at its own local address.")
            result = action(unquote(self.path.partition("?")[0]))
        except RequestError as exc:
            result = exc.status, {"error": str(exc)}
        except (ResearchError, ValueError) as exc:
            result = 400, {"error": str(exc)}
        except OSError as exc:
            result = 500, {"error": str(exc)}
        except Exception as exc:
            traceback.print_exc()
            result = 500, {"error": f"Unexpected error: {exc!r}. See the terminal for details."}
        try:
            self.reply(*result)
            self.drain()
        except OSError:
            pass  # The browser closed the connection, so nobody is waiting for the reply.

    def do_GET(self):
        self.handle_request(self.get)

    def do_POST(self):
        self.handle_request(self.post)

    def get(self, path):
        jobs = self.server.jobs
        if path in FILES:
            name, kind = FILES[path]
            return 200, (WEB / name).read_bytes(), kind
        if path == "/api/status":
            return 200, model_status()
        if path == "/api/pdf-limits":
            return 200, {"files": config.PDF_MAX_FILES, "bytes": config.PDF_MAX_BYTES}
        if path == "/api/runs":
            return 200, list_runs(jobs)
        if path.startswith("/api/runs/"):
            name = path.removeprefix("/api/runs/")
            run, active = find(jobs, name)
            data = run.as_dict()
            del data["memory"], data["recent"], data["pdf_index"]
            return 200, {**data, **jobs.view(name, run.guide, active), "activity": run.activity if active else ""}
        raise RequestError(404, "Not found.")

    def read_json(self, limit):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "Send JSON.")
        length = self.unread
        if length < 0:
            raise RequestError(400, "Invalid Content-Length.")
        if length > limit:
            raise RequestError(413, "Request too large.")
        body = self.rfile.read(length)
        self.unread = 0
        try:
            data = json.loads(body or b"{}")
        except (ValueError, RecursionError) as exc:
            raise RequestError(400, "Invalid JSON.") from exc
        if not isinstance(data, dict):
            raise RequestError(400, "Send a JSON object.")
        return data, length

    def post(self, path):
        jobs = self.server.jobs
        if path == "/api/runs":
            data, length = self.read_json(MAX_REQUEST + 4 * (config.PDF_MAX_BYTES // 3 + config.PDF_MAX_FILES))
            files = field(data, "pdfs", list, [])
            data.pop("pdfs", None)
            if length > MAX_REQUEST and (not files or len(json.dumps(data)) > MAX_REQUEST):
                raise RequestError(413, "Request too large.")
            topic = clean_topic(field(data, "topic", str, ""))
            rounds = positive_rounds(field(data, "rounds", int, 0))
            offline = field(data, "offline", bool, False)

            def prepare():
                run = Run(topic, rounds, offline=offline)
                if files:
                    pdfs.ingest(run, uploaded_pdfs(files))
                return run

            return 201, {"id": jobs.start(prepare)}
        data, _ = self.read_json(MAX_REQUEST)
        if not path.startswith("/api/runs/"):
            raise RequestError(404, "Not found.")
        name, _, action = path.removeprefix("/api/runs/").rpartition("/")
        if action == "stop":
            jobs.stop(name)
        elif action == "delete":
            jobs.delete(name)
        elif action == "continue":
            question = field(data, "question", str, "")

            def prepare():
                run, _ = find(jobs, name)
                extend(run, question=question)
                return run

            jobs.start(prepare, name)
        else:
            raise RequestError(404, "Not found.")
        return 200, {"id": name}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let two copies share a port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, port):
        super().__init__(("127.0.0.1", port), Handler)
        self.jobs = Jobs()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Open the research system in a browser.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser window")
    args = parser.parse_args(argv)
    try:
        server = Server(args.port)
    except (OSError, OverflowError) as exc:
        sys.exit(f"Cannot use port {args.port}. {exc}\nChoose another with --port.")
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"Research system running at {url}. Press Ctrl+C to quit.", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if server.jobs.run:
            print("The active run is saved up to its last completed step.")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    main()
