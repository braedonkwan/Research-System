# Research System

Turn a topic and a number of rounds into one Markdown study guide. A researcher
and a critical analyst take turns using the same Ollama model. Each round
includes one response from each role. The same model then writes a standalone
explanation based on the full discussion.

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

## Run

```powershell
python main.py
python main.py --topic "Black holes" --rounds 10
python main.py --rounds 5
python main.py --topic "How do glaciers form?"
```

Missing inputs are prompted individually. Provide a nonempty topic and a positive
integer round count. Quote multiword topics. Progress appears in the terminal.
Press Ctrl+C to cancel. There is no saved checkpoint.

The program creates `output/` beside the script and prints the completed file's
path, for example `output/black-holes_2026-12-21_143000.md`. Only the study guide
is saved. Existing files are preserved.

## Configuration and limits

Edit `config.py` to change generation limits, temperatures, output location and
context size. Select a context your model and hardware support. The server
defaults to `http://127.0.0.1:11434`. Set `RESEARCH_OLLAMA_URL` to change it.
All topic and discussion text goes to the selected server.

A run uses two discussion calls per round and one final synthesis call. Long
discussions require extra calls to compress older material. A conservative
UTF-8 byte estimate reserves space for generation and may trigger compression
early. The full transcript stays in memory for final synthesis. Compression
can lose details. If notes stop shrinking or generation hits a limit, the run
reports an error instead of saving a partial guide.

The agents rely on model knowledge. They do not search the web or verify sources.
Both roles can share the same factual errors. Check important claims independently.

## Offline tests

```powershell
python -m unittest discover -s tests
```

Tests use mock responses and temporary output files. They require no model or GPU.

## References

The discussion follows [agent_topics](https://github.com/braedonkwan/agent_topics).
The compression approach draws on [PDF Summarizer](https://github.com/braedonkwan/PDF-Summarizer-System).
