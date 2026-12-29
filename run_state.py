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
            with path.open("x", encoding="utf-8") as output:
                output.write(text)
            return path
        except FileExistsError:
            counter += 1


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
    on_save: object = None                          # called after each save; may raise to stop the run
    provider: str = ""
    pdfs: list = field(default_factory=list)        # indexed documents, in upload order
    pdf_index: str = ""                            # SQLite file next to the saved run

    def save(self):
        if self.path is None:
            self.path = create_file(config.RUNS_DIR, self.topic, ".json", self._json())
        else:
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_text(self._json(), encoding="utf-8")
            replace(temporary, self.path)
        if self.on_save:
            self.on_save()

    def as_dict(self):
        return asdict(replace_fields(self, path=None, on_save=None))

    def _json(self):
        data = self.as_dict()
        del data["path"], data["on_save"]
        return json.dumps(data, ensure_ascii=False, indent=1)


def replace(temporary, path):
    # Windows refuses to replace a file while another program is reading it.
    for attempt in range(20):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.1)


def load(path):
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        names = {item.name for item in fields(Run)} - {"path", "on_save"}
        return Run(**{key: value for key, value in data.items() if key in names}, path=path)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise ResearchError(f"Cannot read saved run {path}. {exc}") from exc


def latest_unfinished():
    paths = sorted(config.RUNS_DIR.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True)
    for path in paths:
        try:
            run = load(path)
        except ResearchError:
            continue
        if not run.guide:
            return run
    raise ResearchError(f"No unfinished run in {config.RUNS_DIR}.")
