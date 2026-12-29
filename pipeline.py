"""Carry a run from its current state to a finished guide."""
import config
from citations import finish
from discussion import discuss
from model_client import PROVIDERS, model_name
from run_state import create_file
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


def extend(run, rounds=None, question=""):
    """Prepare a saved run to continue, optionally with more rounds or a reader's question."""
    question = " ".join(question.split())[:500]
    target = rounds if rounds is not None else run.rounds + bool(question)
    needed = len(run.plan) + len(run.requests) + bool(question)
    if target < needed:
        raise ValueError(f"This run needs at least {needed} rounds.")
    if run.guide and target == run.rounds and not question:
        raise ValueError(f"This run is finished: {run.guide}. Raise the number of rounds or ask a question.")
    if question:
        run.requests.append(question)
    if question or target != run.rounds:
        # More discussion makes the existing draft and guide out of date.
        run.rounds, run.draft, run.guide = target, "", ""


def execute(run):
    """Run every remaining step, saving after each, and return the guide's path."""
    provider = config.MODEL_PROVIDER
    model = model_name()
    label = f"{model} ({PROVIDERS.get(provider, provider)})"
    prior_provider = run.provider or "ollama"
    if run.model and (run.model, prior_provider) != (model, provider):
        prior = f"{run.model} ({PROVIDERS.get(prior_provider, prior_provider)})"
        print(f"This run last used {prior} and continues with {label}.", flush=True)
    run.model, run.provider = model, provider
    run.save()
    print(f"Researching \"{run.topic}\" with {label}. Progress is saved to {run.path}", flush=True)
    discuss(run)
    if not run.draft:
        print("Writing the guide...", flush=True)
        run.draft = summarize(run.topic, run.transcript)
        run.save()
    body, citations, check = finish(run.draft, run.sources)
    path = create_file(config.OUTPUT_DIR, run.topic, ".md", f"# {run.topic}\n\n{body}\n")
    run.body, run.citations, run.check, run.guide = body, citations, check, str(path)
    run.save()
    print(f"Saved to {path}", flush=True)
    return path
