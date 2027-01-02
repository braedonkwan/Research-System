"""Terminal entry point for the research system."""
import argparse
from datetime import datetime
from pathlib import Path
import sys

import config
import pdfs
from model_client import ResearchError
from pipeline import clean_topic, execute, extend, positive_rounds
from run_state import Run, latest_unfinished, load, saved_runs


def read_value(value, label, validate):
    if value is not None:
        return validate(value)
    while True:
        try:
            return validate(input(label))
        except ValueError as exc:
            print(exc, file=sys.stderr)


def start_run(args, parser):
    try:
        rounds = None if args.rounds is None else positive_rounds(args.rounds)
        if args.resume is not None:
            if args.topic is not None or args.offline or args.pdf:
                raise ValueError("--resume keeps the saved topic, PDFs and mode. Combine it with --rounds or --ask only.")
            run = load(args.resume) if args.resume else latest_unfinished()
            extend(run, rounds, args.ask or "")
            return run
        if args.ask:
            raise ValueError("--ask adds a question to a saved run. Name the run with --resume.")
        topic = read_value(args.topic, "Enter research topic: ", clean_topic)
        if rounds is None:
            rounds = read_value(None, "Enter number of rounds: ", positive_rounds)
    except ValueError as exc:
        parser.error(str(exc))
    run = Run(topic, rounds, offline=args.offline)
    if args.pdf:
        print("Indexing PDFs...", flush=True)
        pdfs.ingest(run, pdfs.read_files(args.pdf))
        for number, document in enumerate(run.pdfs, 1):
            print(f"  PDF {number}: {document['name']} ({document['passages']} passages)", flush=True)
    return run


def list_runs():
    runs = saved_runs()
    if not runs:
        print(f"No saved runs in {config.RUNS_DIR}.")
    for path, file in runs:
        print(f"{datetime.fromtimestamp(file.st_mtime):%Y-%m-%d %H:%M}  ", end="")
        try:
            run = load(path)
            print(f"{'finished  ' if run.guide else 'unfinished'}  "
                  f"{len(run.transcript) // 2}/{run.rounds} rounds  {run.topic}")
        except ResearchError:
            print("unreadable")
        print(f"  {path}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Create a cited Markdown study guide from a discussion between two AI agents.")
    parser.add_argument("--topic", help="Topic or concept to research")
    parser.add_argument("--rounds", help="Positive number of two-agent rounds")
    parser.add_argument("--pdf", type=Path, action="append", metavar="FILE",
                        help="Index a PDF for this run. Repeat for more files.")
    parser.add_argument("--offline", action="store_true",
                        help="Skip Wikipedia and Crossref. Attached PDFs remain searchable.")
    parser.add_argument("--resume", nargs="?", const="", metavar="RUN",
                        help="Continue a saved run file, or the latest unfinished run")
    parser.add_argument("--ask", metavar="QUESTION", help="With --resume, research this question next")
    parser.add_argument("--list", action="store_true", help="List the saved runs, latest first, and exit")
    args = parser.parse_args(argv)
    if args.list:
        if any(value not in (None, False) for name, value in vars(args).items() if name != "list"):
            parser.error("Use --list on its own.")
        list_runs()
    else:
        execute(start_run(args, parser))


if __name__ == "__main__":
    # Questions and titles can contain characters a redirected Windows console cannot encode.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    hint = "Continue a saved run with: python main.py --resume"
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit(f"Research cancelled. {hint}")
    except (ResearchError, OSError, ValueError) as exc:
        sys.exit(f"Research failed: {exc}\n{hint}")
