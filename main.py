"""Terminal entry point for the research system."""
import argparse
from datetime import datetime
import re
import sys

import config
from discussion import discuss
from model_client import ResearchError
from summarizer import summarize


def clean_topic(value):
    topic = " ".join(value.split())
    if not topic:
        raise ValueError("Enter a nonempty research topic.")
    return topic


def positive_rounds(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise ValueError("Rounds must be a positive integer.")


def read_value(value, label, validate):
    if value is not None:
        return validate(value)
    while True:
        try:
            return validate(input(label))
        except ValueError as exc:
            print(exc, file=sys.stderr)


def save(topic, document):
    slug = re.sub(r"[^\w-]+", "-", topic.lower())[:72].strip("-_") or "research"
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    counter = 0
    while True:
        suffix = f"-{counter}" if counter else ""
        path = config.OUTPUT_DIR / f"{slug}_{stamp}{suffix}.md"
        try:
            with path.open("x", encoding="utf-8") as output:
                output.write(document)
            return path
        except FileExistsError:
            counter += 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Create a Markdown study guide using two local AI agents.")
    parser.add_argument("--topic", help="Topic or concept to research")
    parser.add_argument("--rounds", help="Positive number of two-agent rounds")
    args = parser.parse_args(argv)
    try:
        if args.rounds is not None:
            positive_rounds(args.rounds)
        topic = read_value(args.topic, "Enter research topic: ", clean_topic)
        rounds = read_value(args.rounds, "Enter number of rounds: ", positive_rounds)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"Starting research with {config.MODEL}...", flush=True)
    transcript = discuss(topic, rounds)
    print("Summarizing research...", flush=True)
    path = save(topic, summarize(topic, transcript))
    print(f"Saved to {path}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("Research cancelled.")
    except (ResearchError, OSError, ValueError) as exc:
        sys.exit(f"Research failed: {exc}")
