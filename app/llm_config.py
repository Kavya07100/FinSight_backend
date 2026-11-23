"""
app/llm_config.py

Single source of truth for which Groq model the app generates text with.
Set GROQ_MODEL in .env (local) or in Railway's service variables (prod) to
switch models without a code change -- Groq retires models periodically
(llama-3.3-70b-versatile was shut down on 16 Aug 2026 and every call to it
started returning 404 model_not_found).
"""

import os
from dotenv import load_dotenv

load_dotenv()

GROQ_MODEL = os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b"
