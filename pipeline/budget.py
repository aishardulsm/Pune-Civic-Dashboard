"""Read PMC's budget book for 2026-27.

Codes, wards, page numbers and amounts are taken from the ruled tables in the PDF, never from an AI. Claude only
puts the Marathi wording of each row into English. check() compares the rows with the totals the book prints itself.

    python pipeline/budget.py --parse              read the tables and check the totals
    python pipeline/budget.py --limit 4            also translate, four requests only
    python pipeline/budget.py --check              also compare the English with the pages in a second reading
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
CHECKED, PENDING_CHECK = BUDGET / "checked.json", BUDGET / "pending_check.json"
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


class Fix(Strict):
    id: str
    problem: str
    en: str
    ward: Optional[str]


class Fixes(Strict):
    fixes: list[Fix]


def number(cell):
    return float(cell.replace(",", "")) if re.fullmatch(r"-?[\d,]*\d(\.\d+)?", cell) else None


def tables(pages, pdf=PDF):
    """All table rows on some pages, as [page, cells]."""
    out = []
    with pdfplumber.open(pdf) as book:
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


def request(reader, prompt, shape, pages, text):
    system = [{"type": "text", "text": (ROOT / "pipeline" / prompt).read_text("utf-8") + lists(),
               "cache_control": {"type": "ephemeral"}}]
    return MessageCreateParamsNonStreaming(
        model=MODEL, max_tokens=64000, system=system, thinking={"type": "adaptive"},
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": anthropic.transform_schema(shape)}},
        messages=[{"role": "user", "content": [
            *(document(reader, p - 1, p) for p in pages),
            {"type": "text", "text": f"These are pages {', '.join(map(str, pages))} of the book. The number before "
                                     f"the dot in an id is the page.\n\n{text}"}]}])


def in_pairs(rows):
    """The rows of PAGES pages at a time."""
    pages = sorted({r["p"] for r in rows})
    for i in range(0, len(pages), PAGES):
        chosen = pages[i:i + PAGES]
        yield chosen, [r for r in rows if r["p"] in chosen]


def requests_for(rows, done):
    """Requests for the pages that still have rows without English."""
    reader = PdfReader(PDF)
    for pages, some in in_pairs([r for r in rows if r["mr"] and r["id"] not in done]):
        yield request(reader, "budget_prompt.md", Rows, pages, "id | code | text layer\n" + "\n".join(
            f"{r['id']} | {r['code'] or '-'} | {r['mr']}" for r in some))


def replies(client, work, shape, pending, max_dollars, minutes, output):
    """Send the requests as a batch, or collect the one that is running. Yields (custom id, reply or None)."""
    if not pending.exists():
        sample = [p for _, p in work[:: max(1, len(work) // 6)]]
        each = sum(client.messages.count_tokens(**{k: p[k] for k in ("model", "system", "messages", "thinking",
                   "output_config")}).input_tokens for p in sample) / len(sample)
        guess = 0.5 * len(work) * (each * PRICE_IN + output * PRICE_OUT) / 1e6
        print(f"{len(work)} requests, {each:,.0f} tokens in each, about ${guess:.2f}", flush=True)
        if guess > max_dollars:
            sys.exit(f"Stopped before spending: above the limit of ${max_dollars:.2f}.")
        batch = client.messages.batches.create(requests=[Request(custom_id=i, params=p) for i, p in work])
        save(pending, dict(id=batch.id))
    if not wait(client, minutes, pending):
        sys.exit(0)
    spent = 0
    for result in client.messages.batches.results(load(pending, None)["id"]):
        if result.result.type != "succeeded":
            print("Failed:", str(getattr(result.result, "error", result.result.type))[:300])
            yield result.custom_id, None
            continue
        spent += cost(result.result.message.usage)
        yield result.custom_id, usable(result.result.message, shape)
    pending.unlink()
    print(f"Cost: ${spent:.2f}", flush=True)


def translate(rows, limit, max_dollars, minutes):
    client, english, known = anthropic.Anthropic(), load(ENGLISH, {}), {r["id"] for r in rows}
    for attempt in range(3):
        work = [(f"r{i}", p) for i, p in enumerate(requests_for(rows, english))]
        work = work[:: max(1, len(work) // limit)][:limit] if limit else work
        if not work and not PENDING.exists():
            break
        failed = 0
        for _, reply in replies(client, work, Rows, PENDING, max_dollars, minutes, 9000):
            failed += reply is None
            english.update({r.id: r.model_dump(exclude={"id"}) for r in (reply.rows if reply else []) if r.id in known})
        save(ENGLISH, english)
        print(f"{len(english)} rows in English, {failed} requests failed", flush=True)
        if limit:
            break


def is_work(row):
    page = row["p"]
    listed = (page in WORKS and not 256 <= page <= 274) or (page in WARD_OFFICE and page not in SUMMARIES)
    return listed and row["code"] and not row["code"].endswith("-") and row["n"][-1] is not None


def as_shown(row, said):
    return f"{row['id']} | {row['code']} | {said['ward'] or '-'} | {said['topic']} | {said['en']}"


def second_reading(rows, max_dollars, minutes):
    """Compare the English of every work with the page. Also plant errors in a few copies, to test the checker."""
    client, english, checked = anthropic.Anthropic(), load(ENGLISH, {}), load(CHECKED, {"fixes": {}, "pages": []})
    works, reader = [r for r in rows if is_work(r) and r["p"] not in checked["pages"]], PdfReader(PDF)
    if not works:
        return
    head, work, pages_of, planted = "id | code | ward | subject | English\n", [], {}, {}
    pairs = list(in_pairs(works))
    for i, (pages, some) in enumerate(pairs):
        pages_of[f"c{i}"] = pages
        work.append((f"c{i}", request(reader, "budget_check_prompt.md", Fixes, pages,
                                      head + "\n".join(as_shown(r, english[r["id"]]) for r in some))))
    everywhere = sorted({p for r in works for p in english[r["id"]]["places"]})
    for i, (pages, some) in enumerate(pairs[5:: max(1, len(pairs) // 8)][:8]):
        lines, hidden = [], set()
        for k, r in enumerate(some):
            said, place = dict(english[r["id"]]), next(iter(english[r["id"]]["places"]), None)
            if k % 9 == 4 and place and place in said["en"]:
                said["en"] = said["en"].replace(place, everywhere[(k * 997 + i * 131) % len(everywhere)])
                hidden.add(r["id"])
            lines.append(as_shown(r, said))
        planted[f"t{i}"] = hidden
        work.append((f"t{i}", request(reader, "budget_check_prompt.md", Fixes, pages, head + "\n".join(lines))))
    known, caught = {r["id"] for r in works}, 0
    for name, reply in replies(client, work, Fixes, PENDING_CHECK, max_dollars, minutes, 3000):
        if reply is None:
            planted.pop(name, None)
        elif name in planted:
            caught += len(planted[name] & {f.id for f in reply.fixes})
        else:
            checked["pages"] += pages_of[name]
            checked["fixes"].update({f.id: f.model_dump(exclude={"id"}) for f in reply.fixes if f.id in known})
    save(CHECKED, checked)
    print(f"{len(checked['pages'])} pages checked, {len(checked['fixes'])} remarks. "
          f"Test: {caught} of {sum(map(len, planted.values()))} planted errors found.")


def ward_of(row, printed):
    """Today's ward of a work, the seat and a note. `printed` is the ward Claude read in the row.

    The book mixes today's wards with those from before the 2026 election. Today's are used in the ward office lists,
    in the members' lists (their names start with S) and in the ward column of the road lists. Elsewhere the places
    named often lie in another ward, so those works are not tied to one."""
    named = re.match(r"(\d+)([A-E]?)", printed or "")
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
    english, checked, works = load(ENGLISH, {}), load(CHECKED, {"fixes": {}, "pages": []}), []
    for row in filter(is_work, rows):
        page, said = row["p"], english[row["id"]]
        fix = checked["fixes"].get(row["id"])
        if fix and fix["en"] != said["en"]:      # the other fixes repeat the ward column, which ward_of() reads itself
            said = said | {"en": fix["en"], "ward": fix["ward"], "unsure": None,
                           "places": [p for p in said["places"] if p in fix["en"]]}
        ward, seat, note = ward_of(row | {"english": said["en"]}, said["ward"])
        rupees = round(row["n"][-1] * (100000 if page in WARD_OFFICE else 1))
        works.append(dict(code=row["code"], work=said["en"].rstrip(" :"), ward=ward, seat=seat or None, topic=said["topic"],
                          rupees=rupees, places=said["places"], page=page,
                          note=" ".join(filter(None, [note, said["unsure"]])) or None))
    save(BUDGET / "works.json", works)
    print(f"{len(works)} works, ₹{sum(w['rupees'] for w in works) / 1e7:,.1f} crore; "
          f"{sum(w['ward'] is not None for w in works)} name a ward, "
          f"₹{sum(w['rupees'] for w in works if w['ward']) / 1e7:,.1f} crore")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--parse", action="store_true", help="no AI: only read the tables and check them")
    parser.add_argument("--check", action="store_true", help="also compare the English with the pages")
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
        if args.check:
            second_reading(rows, args.max_dollars, args.wait_minutes)
        publish(rows)


if __name__ == "__main__":
    main()
