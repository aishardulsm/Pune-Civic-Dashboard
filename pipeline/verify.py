"""Step 4. Have Claude check everything the website shows against the PDF pages, in a separate reading.

The checker sees the PDF pages and the finished records, not how they were made. Its answers go in
data/verified/. An item is checked again only when what the site says about it changes. build.py marks
the items for which an error is still open.
"""
import argparse
import hashlib
import json
import sys
from typing import Literal, Optional

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pypdf import PdfReader

from build import assemble
from common import DATA, ROOT, SOURCES, VERIFIED, load, save
from extract import (EXTRA, MODEL, PAGES, PRICE_IN, PRICE_OUT, Strict, cost, document, lists, retry, usable, wait)
from fetch import pdf_path

PENDING = DATA / "pending_check.json"
OUTPUT_GUESS = 7000


class Problem(Strict):
    field: str
    site_says: str
    pdf_says: str
    correct_value: Optional[str]
    severity: Literal["wrong", "unclear", "minor"]


class Check(Strict):
    number: int
    page: Optional[int]
    names_private_person: bool
    problems: list[Problem]


class Report(Strict):
    checks: list[Check]
    missing_items: list[int]


def claims(matter, seen):
    """What the website says about one appearance of a matter, in words the checker can follow."""
    if seen is not matter["h"][-1]:
        return dict(number=seen["n"], same_matter_as=dict(
            headline=matter["t"], summary=matter["s"], amount_rupees=matter["a"], organisation=matter["v"]))
    record = dict(
        number=seen["n"], meeting_date=seen["d"], headline=matter["t"], marathi_subject=matter.get("tm"),
        summary=matter["s"], details=matter.get("dt"), type=matter["k"], topic=matter["c"],
        amount_rupees=matter["a"], amount_label=matter["al"], organisation=matter["v"], wards=matter["w"],
        ward_note=matter.get("wn"), proposed_by=matter["m"], places=matter.get("pl"),
        figures=[f"{label}: {value}" for label, value in matter.get("f") or []],
        lines=[dict(direction=x["x"], work=x["w"], ward=x["d"], amount_rupees=x["a"], budget_code=x["c"])
               for x in matter.get("l") or []])
    if matter.get("sc"):
        record["cites_committee_resolution"] = f"{matter['sc']['n']} of {matter['sc']['d']}"
    return {k: v for k, v in record.items() if v not in (None, "", [])}


def mark(claim, page):
    return hashlib.sha256(json.dumps([claim, page], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def open_checks(everything=False):
    """Claims per PDF that were never checked, or have changed since: {key: [(page, claim, mark)]}."""
    by_url = {s["url"]: s["key"] for s in load(SOURCES, [])}
    todo = {}
    for matter in assemble()[0]:
        for seen in matter["h"]:
            key = by_url.get(seen.get("u"))
            if not key:
                continue
            claim = claims(matter, seen)
            done = load(VERIFIED / f"{key}.json", {}).get(str(seen["n"]))
            if everything or not done or done["mark"] != mark(claim, seen["p"]):
                todo.setdefault(key, []).append((seen["p"], claim, mark(claim, seen["p"])))
    return todo


def requests_for(source, rows):
    reader = PdfReader(pdf_path(source))
    total = len(reader.pages)
    system = [{"type": "text", "text": (ROOT / "pipeline" / "verify_prompt.md").read_text("utf-8") + lists(),
               "cache_control": {"type": "ephemeral"}}]
    schema = {"type": "json_schema", "schema": anthropic.transform_schema(Report)}
    for first in range(0, total, PAGES):
        last = min(first + PAGES, total)
        mine = [(claim, sign) for page, claim, sign in sorted(rows, key=lambda r: (r[0], r[1]["number"])) if first < page <= last]
        if not mine:
            continue
        # one page before, because a heading may stand at the foot of the page before the one we link to
        start = max(0, first - 1)
        body = "Standing Committee" if source["body"] == "SC" else "General Body"
        params = MessageCreateParamsNonStreaming(
            model=MODEL, max_tokens=48000, system=system, thinking={"type": "adaptive"},
            output_config={"effort": "high", "format": schema},
            messages=[{"role": "user", "content": [
                document(reader, start, min(last + EXTRA, total)),
                {"type": "text", "text": f"{body} agenda. Cover pages {first - start + 1} to {last - start} of this excerpt. "
                                         "The website's records:\n\n" + json.dumps([c for c, _ in mine], ensure_ascii=False, indent=1)},
            ]}])
        yield first, start, {str(c["number"]): sign for c, sign in mine}, params


def plan(everything=False):
    sources = {s["key"]: s for s in load(SOURCES, [])}
    return [(key, *request) for key, rows in sorted(open_checks(everything).items()) for request in requests_for(sources[key], rows)]


def submit(client, limit, max_dollars, dry_run):
    work = plan()
    work = work[:: max(1, len(work) // limit)][:limit] if limit else work
    if not work:
        print("Everything on the site has been checked already.")
        return False
    print(f"{len(work)} requests, {sum(len(marks) for _, _, _, marks, _ in work)} items to check")
    if dry_run:
        return False
    sample = [p for *_, p in work[:: max(1, len(work) // 8)]]
    counted = [client.messages.count_tokens(model=p["model"], system=p["system"], messages=p["messages"],
                                            thinking=p["thinking"], output_config=p["output_config"]).input_tokens for p in sample]
    each = sum(counted) / len(counted)
    estimate = 0.5 * len(work) * (each * PRICE_IN + OUTPUT_GUESS * PRICE_OUT) / 1e6
    print(f"About {each:,.0f} input tokens per request. Estimated cost ${estimate:.2f}")
    if estimate > max_dollars:
        sys.exit(f"Stopped before spending: the estimate is above the limit of ${max_dollars:.2f}.")
    batch = client.messages.batches.create(
        requests=[Request(custom_id=f"r{i}", params=params) for i, (*_, params) in enumerate(work)])
    save(PENDING, dict(id=batch.id, requests={f"r{i}": dict(key=k, first=f, start=s, marks=m)
                                              for i, (k, f, s, m, _) in enumerate(work)}))
    print("Sent batch", batch.id)
    return True


def store(request, report):
    path = VERIFIED / f"{request['key']}.json"
    done = load(path, {})
    for check in report.checks:
        sign = request["marks"].get(str(check.number))
        if sign:
            done[str(check.number)] = dict(
                mark=sign, page=request["start"] + check.page if check.page else None,
                private=check.names_private_person, problems=[p.model_dump() for p in check.problems])
    done["missing"] = sorted(set(done.get("missing", [])) | set(report.missing_items))
    save(path, dict(sorted(done.items(), key=lambda kv: (not kv[0].isdigit(), int(kv[0]) if kv[0].isdigit() else 0))))
    return len(set(request["marks"]) - {str(c.number) for c in report.checks})


def collect(client):
    pending = load(PENDING, None)
    spent, failed, skipped = 0.0, [], 0
    for result in client.messages.batches.results(pending["id"]):
        request, report = pending["requests"][result.custom_id], None
        if result.result.type == "succeeded":
            spent += cost(result.result.message.usage)
            report = usable(result.result.message, Report)
        if report:
            skipped += store(request, report)
        else:
            failed.append(request)
    if failed:
        again = {(key, first): params for key, first, _, _, params in plan()}
        for request in failed:
            params = again.get((request["key"], request["first"]))
            if not params:
                continue
            try:
                message = retry(client, params)
            except anthropic.APIStatusError as error:
                print(f"Could not check {request['key']} from page {request['first'] + 1}: {error.status_code}")
                continue
            spent += cost(message.usage, 1.0)
            report = usable(message, Report)
            if report:
                skipped += store(request, report)
    PENDING.unlink()
    print(f"Cost of this check: ${spent:.2f} for {len(pending['requests'])} requests, {len(failed)} repeated, "
          f"{skipped} items without an answer")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="most requests to send (0 = everything unchecked)")
    parser.add_argument("--max-dollars", type=float, default=5.0)
    parser.add_argument("--wait-minutes", type=int, default=300)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    client = None if args.dry_run else anthropic.Anthropic()
    if PENDING.exists() and not args.dry_run or submit(client, args.limit, args.max_dollars, args.dry_run):
        if wait(client, args.wait_minutes, PENDING):
            collect(client)


if __name__ == "__main__":
    main()
