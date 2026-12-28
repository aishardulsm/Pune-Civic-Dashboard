"""Compare the Municipal Commissioner's draft budget with the Standing Committee's edition, work by work.

No AI: works are matched by their budget code. Every list and ward total printed in the draft must match first.
The result is data/budget/draft.json. The few lines that exist in one edition only and need English wording
(works that were dropped, income that was added) are in data/budget/changes.json.

    python pipeline/draft.py
"""
import re
import sys
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat

from pypdf import PdfReader

from budget import BUDGET, CODE, number, tables
from common import PDFS, load, save

URL = "https://webadmin.pmc.gov.in/sites/default/files/2026-03/2026-27%20PMC%20Budget%20MC_0.pdf"
PDF = PDFS / "budget_2026-27_MC.pdf"
LISTS = [*range(103, 148), *range(167, 191)]     # work lists in rupees; the pages between are special funds
WARD_OFFICE = range(191, 284)                    # ward office works in lakh
PARTS = (191, 238, 249, 275)                     # pages that open a part, and list ward offices instead of wards


def amount(cells):
    """The last cell. Once, long wording runs into the amount, so letters stand between its digits."""
    last = cells[-1]
    mixed = re.search(r"[ऀ-ॿ]", last) and re.fullmatch(r"\d{1,2}(,\d\d)*,\d{3}", re.sub(r"[^\d,]", "", last))
    return number(mixed[0] if mixed else last)


def read():
    if not PDF.exists():
        PDF.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(URL, PDF)
    pages = [*LISTS, *(p for p in WARD_OFFICE if p not in PARTS)]
    assert len(PdfReader(PDF).pages) == 292, "PMC has replaced the file"
    with ProcessPoolExecutor() as pool:
        rows = sum(pool.map(tables, [pages[i:i + 10] for i in range(0, len(pages), 10)], repeat(PDF)), [])
    works, good, bad, run, wards = {}, 0, [], 0, {}
    for page, cells in rows:
        code = next((c.replace(" ", "") for c in cells if CODE.fullmatch(c.replace(" ", ""))), "")
        value, words = amount(cells) if code else number(cells[-1]), max(cells, key=len)
        if page in LISTS:
            total = re.search(r"क्र\.\s*([A-Z]+\d*)\s*~?एकूण", words)
            if total:
                good, bad = (good + 1, bad) if abs(run - (value or 0)) < 1 else (good, [*bad, (page, total[1], run, value)])
                run = 0
                continue
            run += value or 0
        elif cells[1].isdigit():
            ward = wards.setdefault((sum(page > p for p in PARTS), cells[1]), [0, None])
            if code:
                ward[0] += value or 0
            elif value is not None:
                ward[1] = value
        if code and not code.endswith("-") and value is not None:
            assert code not in works, code
            works[code] = [round(value * (100000 if page in WARD_OFFICE else 1)), page]
    for key, (mine, printed) in wards.items():
        if printed is not None:
            good, bad = (good + 1, bad) if abs(mine - printed) < 0.01 else (good, [*bad, (key, mine, printed)])
    print(f"{len(works)} works, ₹{sum(w[0] for w in works.values()) / 1e7:,.1f} crore. "
          f"{good} printed totals match, {len(bad)} do not: {bad}")
    if bad:
        sys.exit("The tables were not read correctly.")
    return works


def main():
    works, final = read(), {w["code"] for w in load(BUDGET / "works.json", [])}
    dropped = {w["code"] for w in load(BUDGET / "changes.json", {"dropped": []})["dropped"]}
    if dropped != works.keys() - final:
        sys.exit(f"changes.json must describe the dropped works: {sorted(works.keys() - final)}")
    save(BUDGET / "draft.json", works)


if __name__ == "__main__":
    main()
