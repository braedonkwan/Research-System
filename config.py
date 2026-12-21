"""Local inference settings shared by every stage."""
import os
from pathlib import Path

MODEL = os.getenv("RESEARCH_MODEL", "qwen2.5:7b")
OLLAMA_URL = os.getenv("RESEARCH_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OUTPUT_DIR = Path(__file__).resolve().parent / "output"

CONTEXT = 16384
TEMPLATE_RESERVE = 512
TURN_TOKENS = 1536
NOTES_TOKENS = 1024
SUMMARY_TOKENS = 4096
DISCUSSION_TEMPERATURE = 0.7
SUMMARY_TEMPERATURE = 0.1
TIMEOUT = 1800
RETRIES = 2
