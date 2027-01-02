"""A research run that is saved after every step so it can be resumed."""
from dataclasses import asdict, dataclass, field, fields, replace as replace_fields
from datetime import datetime
import json
import os
from pathlib import Path
import re
import time

import config
from model_client import ResearchError


# Set while a run is in memory and never written to its file.
RUNTIME = {"path", "on_save", "activity", "saved"}
INDEX_NAME = r"pdf-[a-f0-9]{32}\.sqlite3"


def write(path, text, mode="w"):
    with path.open(mode, encoding="utf-8") as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())  # A power cut must not leave a renamed but empty file.


def create_file(directory, topic, extension, text):
    """Write text to a new, uniquely named file without replacing an existing one."""
    slug = re.sub(r"[^\w-]+", "-", topic.lower())[:72].strip("-_") or "research"
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    directory.mkdir(parents=True, exist_ok=True)
    counter = 0
    while True:
        suffix = f"-{counter}" if counter else ""
        path = directory / f"{slug}_{stamp}{suffix}{extension}"
        try:
            write(path, text, "x")
            return path
        except FileExistsError:
            counter += 1
        except BaseException:
            path.unlink(missing_ok=True)
            raise


@dataclass
class Run:
    topic: str
    rounds: int
    offline: bool = False
    model: str = ""
    plan: list = field(default_factory=list)        # one {question, query, evidence} per round
    transcript: list = field(default_factory=list)  # every turn, in order
    recent: list = field(default_factory=list)      # turns not yet folded into memory
    memory: str = ""
    sources: list = field(default_factory=list)     # {id, title, url, kind, passages}
    requests: list = field(default_factory=list)    # reader questions waiting for a round
    draft: str = ""                                 # guide before its citations are checked
    guide: str = ""                                 # path of the finished guide, empty while unfinished
    body: str = ""                                  # latest finished guide text
    citations: list = field(default_factory=list)   # {number, source, quote, passage} in body order
    check: dict = field(default_factory=dict)       # {statements, confirmed}
    path: Path = None
    on_save: object = None                          # called after each save or report; may raise to stop the run
    provider: str = ""
    pdfs: list = field(default_factory=list)        # indexed documents, in upload order
    pdf_index: str = ""                            # SQLite file next to the saved run
    activity: str = ""                              # latest reported step
    saved: str = ""                                 # the file's text as this process last read or wrote it

    def save(self):
        text = json.dumps(self.as_dict(), ensure_ascii=False, indent=1)
        if self.path is None:
            try:
                self.path = create_file(config.RUNS_DIR, self.topic, ".json", text)
            except BaseException:
                if self.pdf_index:  # Nothing else records the name of this index.
                    (config.RUNS_DIR / self.pdf_index).unlink(missing_ok=True)
                raise
        else:
            # Two programs continuing one run would overwrite each other's steps, so the later one stops.
            if self.saved and read(self.path) != self.saved:
                raise ResearchError(f"{self.path} was changed or deleted by another program, so this one stopped.")
            temporary = self.path.with_name(self.path.name + ".tmp")
            write(temporary, text)
            retry(os.replace, temporary, self.path)
        self.saved = text
        if self.on_save:
            self.on_save()

    def report(self, message):
        """Show what happens next, and give a stop request the chance to take effect first."""
        self.activity = message.strip()
        print(message, flush=True)
        if self.on_save:
            self.on_save()

    def as_dict(self):
        data = asdict(replace_fields(self, path=None, on_save=None))
        return {key: value for key, value in data.items() if key not in RUNTIME}


def read(path):
    """Return a saved run's text, or nothing if it is gone."""
    try:
        return retry(path.read_text, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def retry(action, *args, **options):
    # Windows refuses to replace or delete a file while another program is reading it, and the reverse.
    for attempt in range(20):
        try:
            return action(*args, **options)
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.1)


def load(path):
    path = Path(path)
    try:
        text = retry(path.read_text, encoding="utf-8")
        data = json.loads(text)
        kinds = {item.name: item.type for item in fields(Run) if item.name not in RUNTIME}
        data = {key: value for key, value in data.items() if key in kinds}
        for key, value in data.items():
            item = str if key in ("transcript", "recent", "requests") else dict
            if type(value) is not kinds[key] or (kinds[key] is list and any(type(entry) is not item for entry in value)):
                raise ValueError(f"Invalid value for {key}.")
        return Run(**data, path=path, saved=text)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise ResearchError(f"Cannot read saved run {path}. {exc}") from exc


def delete(path):
    """Delete a saved run and its own PDF index. Finished guides stay."""
    # Searching the text also finds the index of a damaged run. Quotes inside saved text are escaped.
    match = re.search(rf'"pdf_index":\s*"({INDEX_NAME})"', read(path))
    own_index = match and not any(match[1] in read(other) for other, _ in saved_runs() if other != path)
    # The run goes first: if Windows refuses because the file is open, everything is still intact.
    retry(path.unlink)
    retry(path.with_name(path.name + ".tmp").unlink, missing_ok=True)
    if own_index:
        retry((path.parent / match[1]).unlink, missing_ok=True)


def saved_runs():
    """Return the path and file status of every saved run, latest first."""
    found = []
    for path in config.RUNS_DIR.glob("*.json"):
        try:
            found.append((path, path.stat()))
        except OSError:
            pass  # Deleted since the directory was read.
    return sorted(found, key=lambda item: item[1].st_mtime, reverse=True)


def latest_unfinished():
    for path, _ in saved_runs():
        try:
            run = load(path)
        except ResearchError:
            continue
        if not run.guide:
            return run
    raise ResearchError(f"No unfinished run in {config.RUNS_DIR}.")
