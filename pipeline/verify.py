"""Step 4. Have Claude check everything the website shows against the PDF pages, in a separate reading.

The checker sees the PDF pages and the finished records, not how they were made. Its answers go in
data/verified/. Corrections it can give go in data/corrections.json, and the corrected item is checked
again. An item is otherwise checked again only when what the site says about it changes. build.py puts
a note on every item for which a doubt remains.
"""
import argparse
import csv
import difflib
import json
import sys
from typing import Literal, Optional, get_args

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pypdf import PdfReader

from build import assemble, clean_wards
from claims import claims, mark
from common import CORRECTIONS, DATA, ROOT, SOURCES, VERIFIED, load, save
from extract import (EXTRA, MODEL, PAGES, PRICE_IN, PRICE_OUT, TOPICS, Strict, cost, document, lists, retry, usable, wait)
from fetch import pdf_path

PENDING = DATA / "pending_check.json"
OUTPUT_GUESS = 3500
ROUNDS = 3        # check, correct, check the corrected items again


class Problem(Strict):
    field: str
    site_says: str
    pdf_says: str
    correct_value: Optional[str]
    severity: Literal["wrong", "unclear", "minor"]
    reader_note: Optional[str]


class Check(Strict):
    number: int
    page: Optional[int]
    names_private_person: bool
    problems: list[Problem]


class Report(Strict):
    checks: list[Check]
    missing_items: list[int]


def open_checks(everything=False, folder=VERIFIED):
    """Claims per PDF that were never checked, or have changed since: {key: [(page, claim, mark)]}."""
    by_url = {s["url"]: s["key"] for s in load(SOURCES, [])}
    todo = {}
    for matter in assemble()[0]:
        for seen in matter["h"]:
            key = by_url.get(seen.get("u"))
            if not key:
                continue
            claim = claims(matter, seen)
            done = load(folder / f"{key}.json", {}).get(str(seen["n"]))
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


def plan(everything=False, folder=VERIFIED):
    sources = {s["key"]: s for s in load(SOURCES, [])}
    return [(key, *request) for key, rows in sorted(open_checks(everything, folder).items()) for request in requests_for(sources[key], rows)]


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


def store(request, report, folder=VERIFIED):
    path = folder / f"{request['key']}.json"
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
                print(f"Could not check {request['key']} from page {request['first'] + 1}: {error.status_code} {error.message[:300]}")
                continue
            spent += cost(message.usage, 1.0)
            report = usable(message, Report)
            if report:
                skipped += store(request, report)
    PENDING.unlink()
    print(f"Cost of this check: ${spent:.2f} for {len(pending['requests'])} requests, {len(failed)} repeated, "
          f"{skipped} items without an answer")


FIELDS = dict(headline="t", marathi_subject="tm", summary="s", details="dt", amount_label="al", organisation="v",
              ward_note="wn", reading_note="uq", topic="c", amount_rupees="a", wards="w", proposed_by="m", places="pl", figures="f", lines="l")


def nearest(rows, text, words, same=lambda row: True):
    """Position of the row that the checker means, or None when that is not clear. Tables often hold
    two rows with the same words, so rows that look alike are told apart by `same`, or left alone."""
    scores = [difflib.SequenceMatcher(None, text.lower(), words(row).lower()).ratio() for row in rows]
    alike = [i for i, score in enumerate(scores) if score > 0.6 and score > max(scores) - 0.1]
    if len(alike) > 1:
        alike = [i for i in alike if same(rows[i])]
    return alike[0] if len(alike) == 1 else None


def fixed(matter, problem, members):
    """The short field name and its corrected value, or None when it cannot be applied safely."""
    name, value = FIELDS.get(problem["field"].split("[")[0].split(".")[0]), problem["correct_value"]
    if not name or value is None:
        return None
    if name in ("t", "tm", "s", "dt", "al", "v", "wn", "uq"):
        return name, value.strip()
    if name == "c":
        return (name, value) if value in get_args(TOPICS) else None
    if name == "a":
        digits = value.replace(",", "").replace("₹", "").strip()
        return (name, float(digits)) if digits.replace(".", "", 1).isdigit() else None
    if name in ("w", "m", "pl"):
        try:
            values = json.loads(value)
        except ValueError:
            values = value.split(",")
        values = [str(v).strip() for v in (values if isinstance(values, list) else [values]) if str(v).strip()]
        if name == "w":
            return name, clean_wards(values)
        # officials are not movers
        return name, [v for v in values if v in members] if name == "m" else values
    rows = [row for row in matter[name]]
    if name == "f":
        label, _, text = value.partition(": ")
        i = nearest(rows, problem["site_says"], lambda r: f"{r[0]}: {r[1]}")
        if i is None or not text:
            return None
        return name, rows[:i] + [[label, text]] + rows[i + 1:]
    try:
        new = json.loads(value)
        row = dict(x=new["direction"], w=new["work"], d=next(iter(clean_wards([new.get("ward") or ""])), ""),
                   a=new.get("amount_rupees"), c=new.get("budget_code") or "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    i = nearest(rows, row["x"] + row["w"], lambda r: r["x"] + r["w"],
                lambda r: (r["x"], r["d"], r["a"]) == (row["x"], row["d"], row["a"]))
    return None if i is None else (name, rows[:i] + [row] + rows[i + 1:])


def apply_corrections():
    """Turn the checker's corrected values into data/corrections.json. Returns how many items changed."""
    by_url = {s["url"]: s["key"] for s in load(SOURCES, [])}
    members = {r["name"] for r in csv.DictReader(open(ROOT / "pipeline" / "corporators.csv", encoding="utf-8"))}
    corrections, checks, changed = load(CORRECTIONS, {}), {}, set()
    for matter in assemble()[0]:
        latest = f"{matter['b']}-{matter['n']}"
        for seen in matter["h"]:
            key = by_url.get(seen.get("u"))
            if key not in checks:
                checks[key] = load(VERIFIED / f"{key}.json", {})
            done = checks[key].get(str(seen["n"]))
            if not done or done["mark"] != mark(claims(matter, seen), seen["p"]):
                continue
            here = f"{matter['b']}-{seen['n']}"
            if done["page"] and done["page"] != seen["p"]:
                corrections.setdefault(here, {})["p"] = done["page"]
                changed.add(here)
            for problem in done["problems"]:
                if problem["field"] == "same_matter_as":
                    if problem["severity"] == "wrong":
                        apart = corrections.setdefault(latest, {}).setdefault("not", [])
                        apart += [seen["n"]] if seen["n"] not in apart else []
                        changed.add(latest)
                    continue
                fix = fixed(matter, problem, members) if seen is matter["h"][-1] else None
                if fix and matter.get(fix[0]) != fix[1]:
                    matter[fix[0]] = fix[1]          # so that a second corrected row keeps the first
                    corrections.setdefault(latest, {})[fix[0]] = fix[1]
                    changed.add(latest)
    save(CORRECTIONS, corrections)
    print(f"Corrected {len(changed)} items")
    return len(changed)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="most requests to send (0 = everything unchecked)")
    parser.add_argument("--max-dollars", type=float, default=5.0)
    parser.add_argument("--wait-minutes", type=int, default=300)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    client = None if args.dry_run else anthropic.Anthropic()
    for _ in range(ROUNDS):
        if PENDING.exists() and not args.dry_run or submit(client, args.limit, args.max_dollars, args.dry_run):
            if not wait(client, args.wait_minutes, PENDING):
                return
            collect(client)
        if args.dry_run or args.limit or not apply_corrections():
            return


if __name__ == "__main__":
    main()
