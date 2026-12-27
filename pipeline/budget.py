"""Read PMC's budget book for 2026-27.

Codes, wards, page numbers and amounts are taken from the ruled tables in the PDF, never from an AI. Claude only
puts the Marathi wording of each row into English. check() compares the rows with the totals the book prints itself.

    python pipeline/budget.py --parse              read the tables and check the totals
    python pipeline/budget.py --limit 4            also translate, four requests only
"""
import argparse
import json
import re
import sys
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from typing import Optional

import anthropic
import pdfplumber
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pypdf import PdfReader

from common import DATA, PDFS, ROOT, load, save
from extract import MODEL, PRICE_IN, PRICE_OUT, TOPICS, Strict, cost, document, lists, usable, wait

URL = "https://webadmin.pmc.gov.in/sites/default/files/2026-04/2026-27%20PMC%20Budget%20SC.pdf"
PDF = PDFS / "budget_2026-27_SC.pdf"
BUDGET = DATA / "budget"
ENGLISH, PENDING = BUDGET / "english.json", BUDGET / "pending_batch.json"
CODE = re.compile(r"[A-Z]{2}\d{2}[A-Z]\w*(?:/[A-Z]+\d*-[\w+-]*)?[#+]?")
WORKS, WARD_OFFICE = range(105, 339), range(339, 432)       # work lists in rupees; ward office works in lakh
SUMMARIES = {339, 386, 397, 423}                            # these list ward offices, which have numbers of their own
WARDS = range(1, 42)                                        # Pune's wards since the 2026 election
PAGES = 2                                                   # pages with rows in one request


class Row(Strict):
    id: str
    en: str
    ward: Optional[str]
    places: list[str]
    topic: TOPICS
    unsure: Optional[str]


class Rows(Strict):
    rows: list[Row]


def number(cell):
    return float(cell.replace(",", "")) if re.fullmatch(r"-?[\d,]*\d(\.\d+)?", cell) else None


def tables(pages):
    """All table rows on some pages, as [page, cells]."""
    out = []
    with pdfplumber.open(PDF) as book:
        for n in pages:
            page = book.pages[n - 1]
            for table in page.extract_tables():
                out += [[n, [(c or "").replace("\n", " ").strip() for c in row]] for row in table]
            page.close()
    return out


def parse():
    if not PDF.exists():
        PDF.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(URL, PDF)
    total = len(PdfReader(PDF).pages)
    with ProcessPoolExecutor() as pool:
        found = sum(pool.map(tables, [range(i, min(i + 20, total + 1)) for i in range(1, total + 1, 20)]), [])
    rows, count = [], {}
    for page, cells in found:
        count[page] = count.get(page, 0) + 1
        code = next((c for c in cells if CODE.fullmatch(c.replace(" ", ""))), "")
        words = [c for c in cells if c != code and re.search(r"[ऀ-ॿ]|[A-Za-z]{4}", c)]
        numbers = [number(c) for c in cells]
        if not code and not words:
            continue
        rows.append(dict(id=f"{page}.{count[page]}", p=page, code=code.replace(" ", ""),
                         ward=cells[1] if page in WORKS or page in WARD_OFFICE and page not in SUMMARIES else "",
                         mr=max(words, key=len, default=""), n=numbers))
    return rows


def check(rows):
    """Add up every work list and every ward, and compare with the totals printed in the book."""
    good, bad, run, wards = 0, [], 0, {}
    for row in rows:
        last = row["n"][-1] or 0
        if row["p"] in WORKS and not 256 <= row["p"] <= 274:
            named = re.search(r"क्र\.\s*([A-Z]+\d*)\s*~?एकूण", row["mr"])
            if named:
                good, bad = (good + 1, bad) if abs(run - last) < 1 else (good, bad + [f"list {named[1]}: {last - run:,.0f}"])
                run = 0
            else:
                run += last
        if row["p"] in WARD_OFFICE and row["p"] not in SUMMARIES and row["ward"].isdigit():
            part = 0 if row["p"] < 386 else 1 if row["p"] < 397 else 2 if row["p"] < 423 else 3
            seen = wards.setdefault((part, row["ward"]), [0, None])
            if row["code"]:
                seen[0] += last
            elif row["mr"] and row["n"][-1] is not None:
                seen[1] = last
    for (part, ward), (mine, printed) in wards.items():
        if printed is not None:
            good, bad = (good + 1, bad) if abs(mine - printed) < 0.01 else (good, bad + [f"ward {ward}, part {part}"])
    print(f"{len(rows)} rows, {sum(bool(re.search(r'-\w', r['code'])) for r in rows)} works. "
          f"{good} printed totals match, {len(bad)} do not: {bad}")
    return not bad


def requests_for(rows, done):
    """Requests for the pages that still have rows without English."""
    reader = PdfReader(PDF)
    system = [{"type": "text", "text": (ROOT / "pipeline" / "budget_prompt.md").read_text("utf-8") + lists(),
               "cache_control": {"type": "ephemeral"}}]
    form = {"type": "json_schema", "schema": anthropic.transform_schema(Rows)}
    open_rows = [r for r in rows if r["mr"] and r["id"] not in done]
    pages = sorted({r["p"] for r in open_rows})
    for i in range(0, len(pages), PAGES):
        chosen = pages[i:i + PAGES]
        text = "\n".join(f"{r['id']} | {r['code'] or '-'} | {r['mr']}" for r in open_rows if r["p"] in chosen)
        yield MessageCreateParamsNonStreaming(
            model=MODEL, max_tokens=64000, system=system, thinking={"type": "adaptive"},
            output_config={"effort": "low", "format": form},
            messages=[{"role": "user", "content": [
                *(document(reader, p - 1, p) for p in chosen),
                {"type": "text", "text": f"These are pages {', '.join(map(str, chosen))} of the book. The number before "
                                         f"the dot in an id is the page.\n\nid | code | text layer\n{text}"}]}])


def translate(rows, limit, max_dollars, minutes):
    client, english = anthropic.Anthropic(), load(ENGLISH, {})
    for attempt in range(3):
        if not PENDING.exists():
            work = list(requests_for(rows, english))
            work = work[:: max(1, len(work) // limit)][:limit] if limit else work
            if not work:
                break
            sample = work[:: max(1, len(work) // 6)]
            each = sum(client.messages.count_tokens(**{k: p[k] for k in ("model", "system", "messages", "thinking",
                       "output_config")}).input_tokens for p in sample) / len(sample)
            guess = 0.5 * len(work) * (each * PRICE_IN + 9000 * PRICE_OUT) / 1e6
            print(f"{len(work)} requests, {each:,.0f} tokens in each, about ${guess:.2f}", flush=True)
            if guess > max_dollars:
                sys.exit(f"Stopped before spending: above the limit of ${max_dollars:.2f}.")
            batch = client.messages.batches.create(
                requests=[Request(custom_id=f"r{i}", params=p) for i, p in enumerate(work)])
            save(PENDING, dict(id=batch.id))
        if not wait(client, minutes, PENDING):
            return
        known, spent, failed = {r["id"] for r in rows}, 0, 0
        for result in client.messages.batches.results(load(PENDING, None)["id"]):
            if result.result.type != "succeeded":
                failed += 1
                print("Failed:", str(getattr(result.result, "error", result.result.type))[:300])
                continue
            spent += cost(result.result.message.usage)
            reply = usable(result.result.message, Rows)
            failed += reply is None
            for row in reply.rows if reply else []:
                if row.id in known:
                    english[row.id] = row.model_dump(exclude={"id"})
        PENDING.unlink()
        save(ENGLISH, english)
        print(f"{len(english)} rows in English, {failed} requests failed, ${spent:.2f}", flush=True)
        if limit or failed == len(work):
            break


def ward_of(row, printed):
    """Today's ward of a work, the seat and a note. `printed` is the ward Claude read in the row.

    The book mixes today's wards with those from before the 2026 election. Today's are used in the ward office lists,
    in the members' lists (their names start with S) and in the ward column of the road lists. Elsewhere the places
    named often lie in another ward, so those works are not tied to one."""
    named = re.match(r"(\d+)([A-D]?)", printed or "")
    ward, seat = (int(named[1]), named[2]) if named else (None, "")
    column = re.match(r"\d+", row["ward"])
    column = int(column[0]) if column else None
    if row["p"] in WARD_OFFICE and column:
        return column, seat, None
    if not ward:
        return None, "", None
    if ward not in WARDS or re.search(r"\bold ward", row["english"], re.I):
        return None, "", f"The book prints ward {ward}, an old ward number."
    members = row["code"].split("/")[-1].startswith("S")
    if (members and not column) or row["p"] <= 114 or (column == ward and row["p"] <= 168):
        return ward, seat, None
    return None, "", f"The book prints ward {ward}, which may be an old ward number."


def publish(rows):
    """Write the works, with everything the site or a spreadsheet needs."""
    english, works = load(ENGLISH, {}), []
    for row in rows:
        page = row["p"]
        if (page not in WORKS and page not in WARD_OFFICE) or page in SUMMARIES or 256 <= page <= 274:
            continue
        if not row["code"] or row["code"].endswith("-") or row["n"][-1] is None:     # headings of lists
            continue
        said = english[row["id"]]
        ward, seat, note = ward_of(row | {"english": said["en"]}, said["ward"])
        rupees = round(row["n"][-1] * (100000 if page in WARD_OFFICE else 1))
        works.append(dict(code=row["code"], work=said["en"], ward=ward, seat=seat or None, topic=said["topic"],
                          rupees=rupees, places=said["places"], page=page,
                          note="; ".join(filter(None, [note, said["unsure"]])) or None))
    save(BUDGET / "works.json", works)
    print(f"{len(works)} works, ₹{sum(w['rupees'] for w in works) / 1e7:,.1f} crore; "
          f"{sum(w['ward'] is not None for w in works)} name a ward, "
          f"₹{sum(w['rupees'] for w in works if w['ward']) / 1e7:,.1f} crore")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--parse", action="store_true", help="no AI: only read the tables and check them")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--max-dollars", type=float, default=40)
    parser.add_argument("--wait-minutes", type=int, default=300)
    args = parser.parse_args()
    rows = parse()
    if not check(rows):
        sys.exit("The tables were not read correctly.")
    if not args.parse:
        translate(rows, args.limit, args.max_dollars, args.wait_minutes)
    english = load(ENGLISH, {})
    if all(r["id"] in english for r in rows if r["mr"]):
        publish(rows)


if __name__ == "__main__":
    main()
