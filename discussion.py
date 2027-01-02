"""Run one turn per role per round with a shared model and bounded memory."""
import config
import pdfs
import prompts
import sources
from model_client import ResearchError, available, chat, chat_json, size
from summarizer import condense

AGENTS = (("Researcher", prompts.RESEARCHER), ("Critical Analyst", prompts.ANALYST))
FOCUS_SCHEMA = {
    "type": "object",
    "properties": {"question": {"type": "string"}, "query": {"type": "string"}},
    "required": ["question", "query"],
    "additionalProperties": False,
}


def tail(text, budget):
    return text.encode()[-budget:].decode(errors="ignore") if budget > 0 else ""


def choose_focus(run):
    """Pick this round's question: the reader's if one is waiting, else the most useful gap."""
    request = run.requests[0] if run.requests else ""
    covered = "\n".join(f"- {step['question']}" for step in run.plan)
    first_with_pdfs = run.pdfs and not run.plan
    header = (f"Topic: {run.topic}\nRound {len(run.plan) + 1} of {run.rounds}\n"
              f"Covered questions:\n{tail(covered, 2000) or 'none'}\n"
              + (f"Required question, asked by the reader: {request}\n" if request else "")
              + ("Opening PDF excerpts:\n" if first_with_pdfs else "Latest discussion:\n"))
    history = "\n\n".join(filter(None, [run.memory, *run.recent]))
    system = prompts.FOCUS
    if run.pdfs:
        system += "\nUse specific terms from the attached PDFs in the search query when relevant."
    room = available(system, config.FOCUS_TOKENS) - size(header)
    if first_with_pdfs:
        history = pdfs.preview(run, min(room, 2400))
    answer = chat_json(system, header + tail(history, room), config.FOCUS_TOKENS, FOCUS_SCHEMA) or {}
    clean = {}
    for key in ("question", "query"):
        value = answer.get(key)
        value = " ".join(value.split())[:300] if isinstance(value, str) else ""
        clean[key] = value or run.topic
    return request or clean["question"], clean["query"]


def compact(run, budget):
    """Return the discussion so far, folding older turns into notes when it is too long."""
    history = "\n\n".join(filter(None, [run.memory, *run.recent]))
    if size(history) <= budget:
        return history
    # Keep the newest complete turns verbatim whenever they fit.
    kept = []
    remaining = budget * 2 // 3
    for turn in reversed(run.recent):
        if size(turn) + 2 > remaining:
            break
        kept.insert(0, turn)
        remaining -= size(turn) + 2
    older = run.recent[:len(run.recent) - len(kept)]
    source = "\n\n".join(filter(None, [run.memory, *older]))
    run.memory = condense(run.topic, source, budget // 3, run.report)
    run.recent = kept
    return "\n\n".join([run.memory, *run.recent])


def discuss(run):
    """Advance the run to its last round, saving after every step."""
    while len(run.transcript) < run.rounds * len(AGENTS):
        index, speaker = divmod(len(run.transcript), len(AGENTS))
        name, role = AGENTS[speaker]
        system = role + "\n" + prompts.DISCUSSION
        if run.pdfs:
            system += ("\nPrioritize relevant passages from the attached PDFs. If the reader asks about "
                       "a document and the passages are insufficient, say what is missing. "
                       "Only attribute information to a PDF when a retrieved passage supports it.")
        room = available(system, config.TURN_TOKENS)
        if len(run.plan) <= index:
            run.report("Choosing a question")
            question, query = choose_focus(run)
            print(f"[Round {index + 1}/{run.rounds}] {question}", flush=True)
            evidence = ""
            if run.pdfs or not run.offline:
                run.report(f"Searching for \"{query}\"")
                evidence = sources.gather(run, question, query, room // 3)
            run.plan.append({"question": question, "query": query, "evidence": evidence})
            del run.requests[:1]
            run.save()
        step = run.plan[index]
        header = (f"Topic: {run.topic}\nRound {index + 1} of {run.rounds}\n"
                  f"This round's question: {step['question']}\n\n"
                  f"Evidence:\n{step['evidence'] or 'None available. Do not use source markers for this round.'}\n\n"
                  "Earlier notes and recent discussion:\n")
        budget = room - size(header)
        if budget < 2048:
            raise ResearchError("Too little discussion space. Shorten the topic or raise RESEARCH_CONTEXT.")
        history = compact(run, budget)
        run.report(f"{name} is responding")
        reply = chat(system, header + history, config.TURN_TOKENS,
                     config.DISCUSSION_TEMPERATURE)
        turn = f"{name}: {reply}"
        run.recent.append(turn)
        run.transcript.append(turn)
        run.save()
