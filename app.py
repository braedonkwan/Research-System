"""Local web app for starting, watching and reading research runs."""
import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import traceback
from urllib.parse import unquote
import webbrowser

import config
import pdfs
from model_client import ResearchError, model_status
from pipeline import clean_topic, execute, extend, positive_rounds
from run_state import Run, load

WEB = Path(__file__).resolve().parent / "web"
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
MAX_REQUEST = 65536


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
        self.errors = {}

    def start(self, prepare):
        """Start the run that prepare() returns, unless another one is active."""
        with self.lock:
            if self.run:
                raise RequestError(409, f"Already researching \"{self.run.topic}\". Stop it or wait for it to finish.")
            run = prepare()
            run.save()
            self.stopping.clear()
            self.errors.pop(run.path.stem, None)
            run.on_save = self.check_stop
            self.run = run
            self.thread = threading.Thread(target=self.work, args=(run,), daemon=True)
            self.thread.start()
            return run.path.stem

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

    def view(self, run):
        name = run.path.stem
        active = self.run is not None and self.run.path == run.path
        if active:
            status = "stopping" if self.stopping.is_set() else "running"
        elif run.guide:
            status = "done"
        else:
            status = "failed" if name in self.errors else "paused"
        return {"id": name, "status": status, "error": self.errors.get(name, "")}


def find(jobs, name):
    active = jobs.run
    if active and active.path.stem == name:
        return active
    # Match against the directory listing so that a name can never point elsewhere.
    for path in config.RUNS_DIR.glob("*.json"):
        if path.stem == name:
            return load(path)
    raise RequestError(404, "No such run.")


def list_runs(jobs):
    entries = []
    for path in config.RUNS_DIR.glob("*.json"):
        try:
            run = find(jobs, path.stem)
            entries.append({**jobs.view(run), "topic": run.topic, "rounds": run.rounds, "check": run.check,
                            "turns": len(run.transcript), "updated": path.stat().st_mtime})
        except (ResearchError, RequestError, OSError) as exc:
            print(f"Skipped {path}: {exc}", file=sys.stderr)
    return sorted(entries, key=lambda entry: entry["updated"], reverse=True)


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

    def handle_request(self, action):
        # Other websites can send requests to local servers, so accept only this app's own address.
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        try:
            if self.headers.get("Host") not in hosts or (origin and origin.partition("://")[2] not in hosts):
                raise RequestError(403, "Open this app at its own local address.")
            action(unquote(self.path.partition("?")[0]))
        except RequestError as exc:
            self.reply(exc.status, {"error": str(exc)})
        except (ResearchError, ValueError) as exc:
            self.reply(400, {"error": str(exc)})
        except OSError as exc:
            self.reply(500, {"error": str(exc)})

    def do_GET(self):
        self.handle_request(self.get)

    def do_POST(self):
        self.handle_request(self.post)

    def get(self, path):
        jobs = self.server.jobs
        if path in FILES:
            name, kind = FILES[path]
            self.reply(200, (WEB / name).read_bytes(), kind)
        elif path == "/api/status":
            self.reply(200, model_status())
        elif path == "/api/pdf-limits":
            self.reply(200, {"files": config.PDF_MAX_FILES, "bytes": config.PDF_MAX_BYTES})
        elif path == "/api/runs":
            self.reply(200, list_runs(jobs))
        elif path.startswith("/api/runs/"):
            run = find(jobs, path.removeprefix("/api/runs/"))
            data = run.as_dict()
            del data["path"], data["on_save"], data["memory"], data["recent"], data["pdf_index"]
            self.reply(200, {**data, **jobs.view(run)})
        else:
            raise RequestError(404, "Not found.")

    def post(self, path):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "Send JSON.")
        length = int(self.headers.get("Content-Length") or 0)
        limit = MAX_REQUEST
        if path == "/api/runs":
            limit += 4 * (config.PDF_MAX_BYTES // 3 + config.PDF_MAX_FILES)
        if not 0 <= length <= limit:
            raise RequestError(413, "Request too large.")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise RequestError(400, "Send a JSON object.")
        jobs = self.server.jobs
        if path == "/api/runs":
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

            self.reply(201, {"id": jobs.start(prepare)})
            return
        name, _, action = path.removeprefix("/api/runs/").rpartition("/")
        if action == "stop":
            jobs.stop(name)
        elif action == "continue":
            question = field(data, "question", str, "")

            def prepare():
                run = find(jobs, name)
                extend(run, question=question)
                return run

            jobs.start(prepare)
        else:
            raise RequestError(404, "Not found.")
        self.reply(200, {"id": name})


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
    except OSError as exc:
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
