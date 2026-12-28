# Research System

Turn a topic and a number of rounds into one Markdown study guide with checked
citations. One Ollama model does all the writing. The searches use Wikipedia and
Crossref, which need no account or key.

1. Each round starts by choosing the question that would help most at that point.
2. The program searches for that question and picks the most relevant passages from
   Wikipedia articles and journal abstracts.
3. A researcher and a critical analyst each respond, citing those passages.
4. After the last round the model writes a standalone guide from the discussion.
5. Every citation in the guide is checked. The model must quote the source text that
   supports the statement, and the program confirms that the quote is really there.
   Any figures in the statement must appear there too. A statement with a wrong or
   missing citation is tried against the best match among the other retrieved
   passages. Citations that still fail are removed and listed under "Claims to check".

## Setup on the inference machine

Use Python 3.10 or newer and a running Ollama server. The Python code requires
only the standard library. Run the commands from the project folder. On Windows
you can substitute `py` for `python`.

Check installed models with `ollama list`. If you want the default model and it
is missing, run `ollama pull qwen2.5:7b` on the inference machine. The program
never installs or downloads a model. If the server is stopped, start the Ollama
app or run `ollama serve` in a separate terminal.

To use an existing model instead, set its exact tag in PowerShell before launch.

```powershell
$env:RESEARCH_MODEL = "your-installed-model:tag"
```

## Run in the browser

```powershell
python app.py
```

This opens a local app where you can start research, follow the discussion live, stop
and continue runs, and read finished guides. Click a citation number to see the
passage behind it, with the supporting quote highlighted. Ask a follow-up question
below a guide to add a round on it. One run is active at a time. Use `--port` to change
the port from 8765. The app accepts connections only from the same computer, so to use
Ollama on another machine set `RESEARCH_OLLAMA_URL` as described below.

## Run in the terminal

```powershell
python main.py
python main.py --topic "Black holes" --rounds 10
python main.py --rounds 5
python main.py --topic "How do glaciers form?" --rounds 4 --offline
```

Missing inputs are prompted individually. Provide a nonempty topic and a positive
integer round count. Quote multiword topics. Progress appears in the terminal.
Press Ctrl+C to cancel.

Progress is saved after every turn, so a cancelled or failed run can continue.

```powershell
python main.py --resume
python main.py --resume output/runs/black-holes_2026-12-21_143000.json --rounds 15
python main.py --resume output/runs/black-holes_2026-12-21_143000.json --ask "Can they evaporate?"
```

The first command continues the latest unfinished run. The second names a run and
raises its round count, which also extends a finished run and writes a new guide. The
third adds a round on your own question. The terminal and the browser app share the
same saved runs. Do not continue one run in both at the same time.

The program creates `output/` beside the script and prints the completed file's
path, for example `output/black-holes_2026-12-21_143000.md`. Existing guides are
preserved. The matching file in `output/runs/` holds the full discussion, the
questions asked and every passage retrieved. Delete it when you no longer need it.

## Configuration and limits

Edit `config.py` to change generation limits, temperatures, output location,
context size and how much evidence each round uses. Select a context your model and hardware support. The server
defaults to `http://127.0.0.1:11434`. Set `RESEARCH_OLLAMA_URL` to change it.
All topic and discussion text goes to the selected server.

Search queries, which are based on your topic and the discussion, go to Wikipedia
and Crossref. Use `--offline` to keep everything on the Ollama server. An offline
guide has no citations and says so. If a search service cannot be reached, the run
prints a warning and continues without it.

A run uses three model calls per round, one final synthesis call and usually one or
two checking calls per source. Long discussions require extra calls to compress
older material. A conservative
UTF-8 byte estimate reserves space for generation and may trigger compression
early. The full transcript is kept for final synthesis. Compression
can lose details. If notes stop shrinking or generation hits a limit, the run
reports an error instead of saving a partial guide.

A numbered citation means that a matching passage exists in the source. The model
still judges whether that passage supports the statement, and the source itself can be
wrong. Statements without a number were not verified. Only English Wikipedia and
journal abstracts are searched, not full papers or the wider web. Check important
claims independently.

The figure check is strict. A correct statement that rounds or converts a number is
left unconfirmed.

## Offline tests

```powershell
python -m unittest discover -s tests
```

Tests use mock responses and temporary output files. They require no model, GPU or
network.

## References

The discussion follows [agent_topics](https://github.com/braedonkwan/agent_topics).
The compression approach draws on [PDF Summarizer](https://github.com/braedonkwan/PDF-Summarizer-System).
