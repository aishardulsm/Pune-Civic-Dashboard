"""Paths and small helpers shared by the pipeline steps."""
import json
import re
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
PDFS = ROOT / ".cache" / "pdfs"          # not committed; downloaded again when needed
EXTRACTED = DATA / "extracted"           # one JSON file per PDF, as returned by Claude
SOURCES = DATA / "sources.json"          # every agenda PDF we know about
CORRECTIONS = DATA / "corrections.json"  # fixes found by the second reading, or added by hand
VERIFIED = DATA / "verified"             # one JSON file per PDF, from the second reading
CROSSCHECKED = DATA / "crosschecked"     # the same, from another company's model
PENDING = DATA / "pending_batch.json"    # exists only while a batch is running
REVIEW = DATA / "review.md"              # what a person should look at

BODIES = {"SC": "standing-committee", "GB": "general-body"}
START = "2026-04-01"


def load(path, default):
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", "utf-8")


def key_for(body, url):
    """A stable, readable file name for one PDF."""
    name = urllib.parse.unquote(url.rsplit("/", 1)[-1]).removesuffix(".pdf")
    month = re.search(r"/(20\d\d-\d\d)/", url)
    return f"{body}_{month[1] if month else 'undated'}_" + re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")
