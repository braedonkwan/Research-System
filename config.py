"""Settings shared by every stage."""
import os
from pathlib import Path

MODEL_PROVIDER = os.getenv("RESEARCH_PROVIDER", "ollama").strip().lower()
MODEL = os.getenv("RESEARCH_MODEL", "").strip()
if not MODEL and MODEL_PROVIDER == "ollama":
    MODEL = "qwen2.5:7b"
OLLAMA_URL = os.getenv("RESEARCH_OLLAMA_URL", "").strip().rstrip("/") or "http://127.0.0.1:11434"
if "://" not in OLLAMA_URL:
    OLLAMA_URL = "http://" + OLLAMA_URL
RUNPOD_ENDPOINT_ID = os.getenv("RESEARCH_RUNPOD_ENDPOINT_ID", "").strip()
OUTPUT_DIR = Path(__file__).resolve().parent / "output"
RUNS_DIR = OUTPUT_DIR / "runs"

CONTEXT = 16384
# A bad setting is reported by the first model call or status check, so importing this file never fails.
PROBLEM = ""
_context = os.getenv("RESEARCH_CONTEXT", "").strip()
if _context.isdecimal() and len(_context) < 9 and int(_context) >= 8192:
    CONTEXT = int(_context)
elif _context:
    PROBLEM = f"Set RESEARCH_CONTEXT to a whole number of at least 8192, not {_context[:40]!r}."
TEMPLATE_RESERVE = 512
FOCUS_TOKENS = 256
TURN_TOKENS = 1536
NOTES_TOKENS = 1024
SUMMARY_TOKENS = 4096
# Current Claude models always think, and that counts toward the output limit.
THINKING_TOKENS = 8192
VERIFY_TOKENS = 1536
DISCUSSION_TEMPERATURE = 0.7
SUMMARY_TEMPERATURE = 0.1
TIMEOUT = 1800
RETRIES = 2
RETRY_MAX_WAIT = 300

# Source retrieval. Evidence sizes are in UTF-8 bytes, like every prompt budget.
WIKIPEDIA_URL = "https://en.wikipedia.org/w/api.php"
CROSSREF_URL = "https://api.crossref.org/works"
WIKIPEDIA_RESULTS = 2
CROSSREF_RESULTS = 4
SEARCH_TIMEOUT = 20
SEARCH_MAX_WAIT = 60
SEARCH_REST = 300
PASSAGE_BYTES = 900
EVIDENCE_BYTES = 4500
PASSAGES_PER_SOURCE = 3
CLAIMS_PER_CHECK = 6

# Per-run limits for PDF ingestion and local full-text retrieval.
PDF_MAX_FILES = 10
PDF_MAX_BYTES = 25 * 1024 * 1024
PDF_MAX_PAGES = 2000
PDF_MAX_TEXT_BYTES = 16 * 1024 * 1024
PDF_RESULTS = 24
