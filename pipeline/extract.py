"""Step 2. Send new agenda PDFs to Claude and store one record per agenda item.

Uses the Message Batches API, which costs half of the normal price and usually finishes within an
hour. If a batch is not finished when the job has to stop, its id stays in data/pending_batch.json
and the next run collects it.
"""
import argparse
import base64
import csv
import io
import json
import sys
import time
from typing import Literal, Optional

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pydantic import BaseModel, ConfigDict, ValidationError
from pypdf import PdfReader, PdfWriter

from common import EXTRACTED, PENDING, ROOT, SOURCES, load, save
from fetch import pdf_path

MODEL = "claude-opus-5-6"
PRICE_IN, PRICE_OUT = 4.00, 20.00      # dollars per million tokens, before the 50% batch discount
PAGES, EXTRA = 3, 3                    # pages covered by one request, and pages added to finish the last item
OUTPUT_GUESS = 7000                    # tokens per request, only for the estimate shown before sending

TOPICS = Literal["Administration & policy", "Culture & heritage", "Drainage & flooding", "Education",
                 "Finance & tax", "Fire & safety", "Health", "Parks & sports", "Property & buildings",
                 "Roads & traffic", "Social welfare", "Street lighting", "Ward works (mixed)",
                 "Waste & sanitation", "Water supply"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Line(Strict):
    direction: Literal["from", "to"]
    work: str
    ward: Optional[str]
    amount_rupees: Optional[float]
    budget_code: Optional[str]


class Fact(Strict):
    label: str
    value: str


class Item(Strict):
    number: int
    overall_number: Optional[int]
    page: int
    complete: bool
    title: str
    title_marathi: str
    summary: str
    details: str
    kind: Literal["transfer", "contract", "member", "admin", "report", "opinion", "audit"]
    topic: TOPICS
    wards: list[str]
    old_ward_number: bool
    places: list[str]
    movers: list[str]
    amount_rupees: Optional[float]
    amount_label: Optional[str]
    organisation: Optional[str]
    lines: list[Line]
    facts: list[Fact]
    letter_number: Optional[str]
    letter_date: Optional[str]
    committee_resolution_number: Optional[int]
    committee_resolution_date: Optional[str]
    put_off_on: Optional[str]
    unsure: Optional[str]


class Adjournment(Strict):
    meeting_date: str
    adjourned_to: str


class Excerpt(Strict):
    meeting_date: Optional[str]
    adjournments: list[Adjournment]
    items: list[Item]


def lists():
    """Wards and members, so that names are spelled the same everywhere."""
    rows = csv.DictReader(open(ROOT / "pipeline" / "corporators.csv", encoding="utf-8"))
    members = "\n".join(f"{r['marathi']} = {r['name']}" + (f" ({r['seat']})" if r["seat"] else "") for r in rows)
    wards = "\n".join(f"{n} = {name}" for n, name in load(ROOT / "pipeline" / "ward_names.json", {}).items())
    return f"\nToday's wards:\n{wards}\n\nMembers (Marathi = English, seat):\n{members}\n"


def system_prompt():
    text = (ROOT / "pipeline" / "prompt.md").read_text("utf-8")
    return [{"type": "text", "text": text + lists(), "cache_control": {"type": "ephemeral"}}]


def output_format():
    return {"type": "json_schema", "schema": anthropic.transform_schema(Excerpt)}


def document(reader, start, stop):
    """Pages start+1 to stop of a PDF, as a document block."""
    writer = PdfWriter()
    for page in reader.pages[start:stop]:
        writer.add_page(page)
    writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    buffer = io.BytesIO()
    writer.write(buffer)
    return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                           "data": base64.b64encode(buffer.getvalue()).decode()}}


def requests_for(source):
    """Split one PDF into requests of a few pages each."""
    reader = PdfReader(pdf_path(source))
    total = len(reader.pages)
    for first in range(0, total, PAGES):
        last = min(first + PAGES, total)
        body = "Standing Committee" if source["body"] == "SC" else "General Body"
        params = MessageCreateParamsNonStreaming(
            model=MODEL, max_tokens=48000, system=system_prompt(),
            thinking={"type": "adaptive"},
            output_config={"effort": "medium", "format": output_format()},
            messages=[{"role": "user", "content": [
                document(reader, first, min(last + EXTRA, total)),
                {"type": "text", "text": f"{body} agenda, listed by PMC as “{source['title']}”. "
                                         f"Return the items whose headings start on pages 1 to {last - first} of this excerpt."},
            ]}])
        yield first, params


def usable(message, shape=Excerpt):
    """The parsed reply, or None when the reply cannot be used."""
    if message.stop_reason != "end_turn":
        return None
    text = next((b.text for b in reversed(message.content) if b.type == "text"), "")
    try:
        return shape.model_validate_json(text)
    except ValidationError:
        return None


def cost(usage, share=0.5):
    tokens = usage.input_tokens + 1.25 * (usage.cache_creation_input_tokens or 0) + 0.05 * (usage.cache_read_input_tokens or 0)
    return share * (tokens * PRICE_IN + usage.output_tokens * PRICE_OUT) / 1e6


def submit(client, limit, max_dollars, dry_run):
    todo = [s for s in load(SOURCES, []) if s["status"] == "new"]
    plan, chosen = [], []
    for source in sorted(todo, key=lambda s: s["listed"], reverse=True):
        parts = list(requests_for(source))
        if limit and plan and len(plan) + len(parts) > limit:
            continue
        chosen.append(source)
        plan += [(source["key"], first, params) for first, params in parts]
        if limit and len(plan) >= limit:
            break
    if not plan:
        print("Nothing new to read.")
        return False
    print(f"{len(chosen)} PDFs, {len(plan)} requests")
    if dry_run:
        return False
    sample = plan[:: max(1, len(plan) // 8)]
    counted = [client.messages.count_tokens(model=p["model"], system=p["system"], messages=p["messages"],
                                            thinking=p["thinking"], output_config=p["output_config"]).input_tokens
               for _, _, p in sample]
    each = sum(counted) / len(counted)
    estimate = 0.5 * len(plan) * (each * PRICE_IN + OUTPUT_GUESS * PRICE_OUT) / 1e6
    print(f"About {each:,.0f} input tokens per request. Estimated cost ${estimate:.2f}")
    if estimate > max_dollars:
        sys.exit(f"Stopped before spending: the estimate is above the limit of ${max_dollars:.2f}. "
                 "Raise the limit or read fewer PDFs.")
    ids = {f"r{i}": [key, first] for i, (key, first, _) in enumerate(plan)}
    batch = client.messages.batches.create(
        requests=[Request(custom_id=f"r{i}", params=params) for i, (_, _, params) in enumerate(plan)])
    save(PENDING, dict(id=batch.id, requests=ids))
    print("Sent batch", batch.id)
    return True


def wait(client, minutes, pending=PENDING):
    """True when the batch has ended within the given time."""
    batch_id = load(pending, None)["id"]
    stop = time.time() + minutes * 60
    while client.messages.batches.retrieve(batch_id).processing_status != "ended":
        if time.time() > stop:
            print("The batch is still running. The next run will collect it.")
            return False
        time.sleep(30)
    return True


def retry(client, params):
    """One direct attempt for a request that gave no usable reply in the batch."""
    with client.beta.messages.stream(**params, betas=["server-side-fallback-2026-07-01"], fallbacks="default") as stream:
        return stream.get_final_message()


def collect(client):
    pending = load(PENDING, None)
    sources = load(SOURCES, [])
    by_key = {s["key"]: s for s in sources}
    parts, spent, failed = {}, 0.0, []
    for result in client.messages.batches.results(pending["id"]):
        key, first = pending["requests"][result.custom_id]
        reply = None
        if result.result.type == "succeeded":
            spent += cost(result.result.message.usage)
            reply = usable(result.result.message)
        if reply is None:
            failed.append((key, first))
        else:
            parts.setdefault(key, {})[first] = reply
    for key, first in failed:
        params = dict(requests_for(by_key[key]))[first]
        try:
            message = retry(client, params)
        except anthropic.APIStatusError as error:
            print(f"Could not read {key} from page {first + 1}: {error.status_code} {error.message[:300]}")
            continue
        spent += cost(message.usage, 1.0)
        reply = usable(message)
        if reply:
            parts.setdefault(key, {})[first] = reply
    for key in sorted({k for k, _ in pending["requests"].values()}):
        expected = {f for k, f in pending["requests"].values() if k == key}
        got = parts.get(key, {})
        if set(got) != expected:
            print(f"{key}: incomplete, will be read again next time")
            continue
        items = []
        for first in sorted(got):
            for item in got[first].items:
                items.append(dict(item.model_dump(), page=first + item.page))
        dates = [got[f].meeting_date for f in sorted(got) if got[f].meeting_date]
        save(EXTRACTED / f"{key}.json", dict(
            key=key, model=MODEL, meeting_date=dates[0] if dates else None,
            adjournments=[a.model_dump() for f in sorted(got) for a in got[f].adjournments], items=items))
        by_key[key]["status"] = "read"
        print(f"{key}: {len(items)} items")
    save(SOURCES, sources)
    PENDING.unlink()
    count = len(pending["requests"])
    print(f"Cost of this run: ${spent:.2f} for {count} requests, {len(failed)} of them repeated")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="most requests to send (0 = everything new)")
    parser.add_argument("--max-dollars", type=float, default=5.0, help="stop if the estimate is higher")
    parser.add_argument("--wait-minutes", type=int, default=300)
    parser.add_argument("--dry-run", action="store_true", help="prepare the requests, send nothing")
    args = parser.parse_args()
    client = None if args.dry_run else anthropic.Anthropic()
    if PENDING.exists() and not args.dry_run or submit(client, args.limit, args.max_dollars, args.dry_run):
        if wait(client, args.wait_minutes):
            collect(client)


if __name__ == "__main__":
    main()
