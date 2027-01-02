# Research System

Turn a topic and a number of rounds into one Markdown study guide with checked
citations. One selected model does all the writing. Search your own PDFs, Wikipedia
and Crossref together, or skip the web searches.

1. Each round starts by choosing the question that would help most at that point.
2. The program searches for that question and picks the most relevant passages from
   attached PDFs, Wikipedia articles and journal abstracts.
3. A researcher and a critical analyst each respond, citing those passages.
4. After the last round the model writes a standalone guide from the discussion.
5. Every citation in the guide is checked. The model must quote the source text that
   supports the statement, and the program confirms that the quote is really there.
   The quote may not drop a "not" or change a figure, and any figures in the statement
   must appear in the source too. A statement with a wrong or
   missing citation is tried against the best match among the other retrieved
   passages. Citations that still fail are removed and listed under "Claims to check".

## Choose a model provider

Use Python 3.10 or newer. Run the examples from the project folder. On Windows
you can substitute `py` for `python`. Runs without PDFs use the standard library.
For PDF support and the tests, install `pypdf` and use a Python build with SQLite
FTS5 enabled.

```powershell
python -m pip install -r requirements.txt
```

Set the provider in the PowerShell session where you launch the browser app or CLI.
It applies to all runs in that process, including saved runs you continue.
Restart the app after changing providers.

### Ollama on your machine

Ollama is the default. Start the Ollama app or run `ollama serve` in another
terminal. Run `ollama list` to see installed models, or use
`ollama pull qwen2.5:7b` to install the default model.

```powershell
$env:RESEARCH_PROVIDER = "ollama"
$env:RESEARCH_MODEL = "qwen2.5:7b"
$env:RESEARCH_OLLAMA_URL = "http://127.0.0.1:11434"
python app.py
```

`RESEARCH_OLLAMA_URL` also accepts an address without `http://`, such as `127.0.0.1:11434`.

### Ollama on a RunPod GPU Pod

Start Ollama on the Pod with `OLLAMA_HOST=127.0.0.1:11434 ollama serve`. In
another Pod terminal, pull the model you want with `ollama pull qwen2.5:7b`.
Use the host, mapped port, and SSH key from the Pod's **SSH over exposed TCP**
command. Open a tunnel from your computer and keep it running.
[RunPod SSH setup](https://docs.runpod.io/pods/configuration/use-ssh)

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:11435:127.0.0.1:11434 -p YOUR_SSH_PORT root@YOUR_POD_IP
```

In a second PowerShell window on your computer, point the app at the tunnel.

```powershell
$env:RESEARCH_PROVIDER = "ollama"
$env:RESEARCH_MODEL = "qwen2.5:7b"
$env:RESEARCH_OLLAMA_URL = "http://127.0.0.1:11435"
python app.py
```

### RunPod Serverless with vLLM

Use a deployed vLLM endpoint serving an instruction-tuned model. Enter the
endpoint ID and the exact model name exposed by that endpoint. RunPod bills
inference to your RunPod account.
[RunPod vLLM endpoint setup](https://docs.runpod.io/serverless/vllm/openai-compatibility)

```powershell
$env:RESEARCH_PROVIDER = "runpod"
$env:RESEARCH_RUNPOD_ENDPOINT_ID = "your-endpoint-id"
$env:RESEARCH_MODEL = "your-served-model-id"
$env:RUNPOD_API_KEY = "your-runpod-api-key"
python app.py
```

### ChatGPT subscription through Codex

Install the Codex CLI, make sure `codex` is on your PATH, and run `codex login`
with your ChatGPT account. The app uses the saved CLI sign-in and draws from
your plan's Codex usage. Clear `RESEARCH_MODEL` to use the CLI's default or set
it to a Codex model available on your account.
[Codex authentication](https://learn.chatgpt.com/docs/auth)

```powershell
codex login status
$env:RESEARCH_PROVIDER = "codex"
Remove-Item Env:RESEARCH_MODEL -ErrorAction SilentlyContinue
python app.py
```

### Claude subscription through Claude Code

[Install Claude Code](https://code.claude.com/docs/en/setup), make sure `claude`
is on your PATH, and run `claude auth login` with your Claude account. The VS Code
extension alone does not add `claude` to your PATH. The app runs the CLI with its
saved sign-in, never reads the sign-in itself, and draws from your plan's usage
limits. It ignores `ANTHROPIC_API_KEY` for this provider, so runs are not billed to
that key. Clear `RESEARCH_MODEL` to use the CLI's default or set it to an alias
such as `sonnet` or a full model name. Use this with your own account only.
[Claude Code authentication](https://code.claude.com/docs/en/authentication)

```powershell
claude auth status
$env:RESEARCH_PROVIDER = "claude-code"
Remove-Item Env:RESEARCH_MODEL -ErrorAction SilentlyContinue
python app.py
```

### Claude API and subscription credits

Use a Claude Console API key and a model that supports structured outputs.
If your Claude Max, Ultra, or Team plan offers monthly API credits, claim
them into a Claude Console organization and use a key from that organization.
Your Console organization handles any other API usage and billing.
[Claude plan API credits](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-ultra-and-team-plans)

```powershell
$env:RESEARCH_PROVIDER = "claude"
$env:RESEARCH_MODEL = "claude-sonnet-5-6"
$env:ANTHROPIC_API_KEY = "your-claude-console-api-key"
python app.py
```

### Keep keys out of the repository

The app reads API keys only from environment variables and does not save them. If you
keep them in a file, use a name that `.gitignore` covers, such as `.env` or
`keys.local.ps1`. The app does not load these files itself.

## Run in the browser

```powershell
python app.py
```

This opens a local app where you can start research, follow the discussion live, stop
and continue runs, and read finished guides. Click a citation number to see the
passage behind it, with the supporting quote highlighted. Ask a follow-up question
below a guide to add a round on it. One run is active at a time. **Stop** takes effect
before the next model call, and **Continue** picks up from the last saved step. Use
`--port` to change the port from 8765. The browser app accepts connections only from the
same computer.

**Copy Markdown** and **Download Markdown** export a guide. **Delete** removes a run's saved
discussion, sources and PDF index, and keeps the finished guides in `output/`. A filter
box appears above the library once it holds eight runs.

## Research PDFs

Under **New research**, choose one or more files under **PDF sources**. Enter a
topic or question and start the run. Select **Skip web searches** to use PDFs as
the only retrieved sources. In the terminal, repeat `--pdf` for each document.

```powershell
python main.py --topic "How does snow become firn?" --rounds 3 --pdf "field notes.pdf" --pdf study.pdf --offline
```

The app extracts text page by page and builds a local SQLite full-text index.
The first planning step sees short opening excerpts to help it choose search
terms. Each round ranks passages by keyword relevance using BM25 and alternates
PDF and web matches, starting with the best PDF match. Later rounds prefer passages
not used before. This works without an embedding model, and also covers Chinese,
Japanese, Korean and Thai text. PDFs indexed by an earlier version need a new run for that. Try terms from the papers if a question misses relevant text.
Both discussion roles see the selected passages. The **Sources** tab lists the
indexed documents and retrieved pages. Checked citations identify the filename
and PDF page counting from 1, including any cover pages.

The default limits per run are 10 files, 25 MiB combined, 2,000 pages and 16 MiB
of extracted text. Identical files are indexed once. Use unlocked PDFs with
selectable text. Run OCR first for image-only scans. Images and diagrams are
not indexed, and tables or multi-column text may be extracted out of order.

The app keeps extracted text in a `pdf-*.sqlite3` file beside the saved run in
`output/runs/`. Its name is recorded in the run's `pdf_index` field. Keep both
files together for follow-ups. You can move or delete the original PDFs after
ingestion. To remove the stored material, use **Delete** in the browser, then delete any
generated guides in `output/`. Start a new run to change the attached files.

**Privacy** — The selected model receives prompts with PDF excerpts. Web queries
can include terms from the documents. For local processing, use a local Ollama
model and **Skip web searches** or `--offline`.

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
python main.py --list
python main.py --resume
python main.py --resume output/runs/black-holes_2026-12-21_143000.json --rounds 15
python main.py --resume output/runs/black-holes_2026-12-21_143000.json --ask "Can they evaporate?"
```

The first command lists the saved runs. The second continues the latest unfinished one.
The third names a run and raises its round count, which also extends a finished run and
writes a new guide. The fourth adds a round on your own question. The terminal and the
browser app share the same saved runs. Do not continue one run in both at the same time.
If that happens, one of them stops with an error instead of overwriting the other.

The program creates `output/` beside the script and prints the completed file's
path, for example `output/black-holes_2026-12-21_143000.md`. Existing guides are
preserved. The matching file in `output/runs/` holds the full discussion, the
questions asked and every passage retrieved. Delete it when you no longer need it.

## Configuration and limits

Edit `config.py` to change generation limits, temperatures, output location and how
much evidence each round uses. Set `RESEARCH_CONTEXT` to change the context size from
16384. Use a whole number of at least 8192 that your model and hardware support.

Stage output limits apply directly to Ollama and RunPod. Claude API requests allow up
to 8,192 extra tokens (`THINKING_TOKENS`), because current Claude models think before
answering and that thinking is billed as output. The Claude API, Codex and Claude Code
also receive the stage limit as an instruction. Ollama and RunPod support the configured
temperatures. Thinking is turned off for Ollama models that allow it. On RunPod, choose a
model that does not reason before answering, or raise the stage limits.

Search queries, which are based on your topic and the discussion, go to Wikipedia
and Crossref. The browser's **Skip web searches** option and the CLI's
`--offline` flag skip both services. PDF retrieval and citation checks still run
when documents are attached.
The selected model provider still receives topics and prompts. To keep inference
on your machine, use a locally installed model with Ollama. If a search service
cannot be reached after a few retries, the run prints a warning and continues without it.

A run uses three model calls per round, one final synthesis call and usually one or
two checking calls per source. Long discussions require extra calls to compress
older material. A conservative
UTF-8 byte estimate reserves space for generation and may trigger compression
early. The full transcript is kept for final synthesis. Compression
can lose details. If notes stop shrinking or generation hits a limit, the run
reports an error instead of saving a partial guide.

A numbered citation means that a matching passage exists in the source. The model
still judges whether that passage supports the statement, and the source itself can be
wrong. Statements without a number were not verified. Web searches cover English
Wikipedia and journal abstracts. Attach a PDF to search a full paper. Check
important claims independently.

The figure check is strict. A correct statement that rounds or converts a number is
left unconfirmed. The program catches a wrong power, such as m² for m³, but no other unit
errors, so those rest on the model's judgement. Bracketed reference numbers and source lists that the model writes
itself are removed from the guide.

## Offline tests

```powershell
python -m unittest discover -s tests
node --test tests/web.test.js
```

Tests use mock responses and temporary output files. They require no model, GPU or
network. The second command covers the browser page and needs Node.js, but no packages.

## References

The discussion follows [agent_topics](https://github.com/braedonkwan/agent_topics).
The compression approach draws on [PDF Summarizer](https://github.com/braedonkwan/PDF-Summarizer-System).
