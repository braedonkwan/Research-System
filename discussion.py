"""Run one turn per role per round with a shared model and bounded memory."""
import config
import prompts
from model_client import ResearchError, available, chat, size
from summarizer import condense

AGENTS = (("Researcher", prompts.RESEARCHER), ("Critical Analyst", prompts.ANALYST))


def discuss(topic, rounds):
    transcript = []
    recent = []
    memory = ""
    for number in range(1, rounds + 1):
        for name, role in AGENTS:
            print(f"[Round {number}/{rounds}] {name}", flush=True)
            system = role + "\n" + prompts.DISCUSSION
            header = f"Topic: {topic}\nRound {number} of {rounds}\nEarlier notes and recent discussion:\n"
            budget = available(system, config.TURN_TOKENS) - size(header)
            if budget < 2048:
                raise ResearchError("Too little discussion space. Shorten the topic or increase CONTEXT.")
            history = "\n\n".join(filter(None, [memory, *recent]))
            if size(history) > budget:
                # Keep the newest complete turns verbatim whenever they fit.
                kept = []
                remaining = budget * 2 // 3
                for turn in reversed(recent):
                    if size(turn) + 2 > remaining:
                        break
                    kept.insert(0, turn)
                    remaining -= size(turn) + 2
                older = recent[:len(recent) - len(kept)]
                source = "\n\n".join(filter(None, [memory, *older]))
                memory = condense(topic, source, budget // 3)
                recent = kept
                history = "\n\n".join([memory, *recent])
            reply = chat(system, header + history, config.TURN_TOKENS,
                         config.DISCUSSION_TEMPERATURE)
            turn = f"{name}: {reply}"
            recent.append(turn)
            transcript.append(turn)
    return transcript
