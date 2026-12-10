"""Settings read from config.json (copy config.example.json and fill it in)."""
import json
import sys
from pathlib import Path

_f = Path(__file__).parent / "config.json"
if not _f.exists():
    sys.exit("Missing config.json: copy config.example.json to config.json and fill it in.")
_c = json.loads(_f.read_text(encoding="utf-8"))

SHEET_ID = _c["sheet_id"]                 # the Google Sheet holding one tab per store
AGENT_NAME = _c.get("agent_name", "")      # signs the drafted messages
PAGE_PASSWORD = _c.get("page_password", "")  # unlocks the portal page
