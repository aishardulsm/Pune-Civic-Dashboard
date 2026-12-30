"""Step 3. Check what Claude returned against the PDFs, link repeats, and write index.html.

The checks use the digits in the PDF's own text layer. Claude reads the page images, so a number
that both agree on is very unlikely to be wrong. Anything that fails a check is listed in
data/review.md and marked on the website.
"""
import csv
import hashlib
import json
import re
import sys
from difflib import SequenceMatcher
from collections import Counter
from datetime import date

import pypdfium2

from claims import claims, mark
from common import CORRECTIONS, CROSSCHECKED, DATA, EXTRACTED, REVIEW, ROOT, SOURCES, START, VERIFIED, load
from fetch import pdf_path

DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
TITLE_DATE = re.compile(r"(?<!\d)(\d{1,2})[ ./_-]+(\d{1,2})[ ./_-]+(20)?(\d\d)(?!\d)")


SITE = ROOT / "site"
WORKS = DATA / "budget" / "works.json"          # written by budget.py
DRAFT = DATA / "budget" / "draft.json"          # written by draft.py
CHANGES = DATA / "budget" / "changes.json"
WARD_ORDER = "https://webadmin.pmc.gov.in/sites/default/files/circular/Ward%20distribution%20Circular%20Updated.pdf"
BUDGET_PDF = "https://webadmin.pmc.gov.in/sites/default/files/2026-04/2026-27%20PMC%20Budget%20SC.pdf"
DRAFT_PDF = "https://webadmin.pmc.gov.in/sites/default/files/2026-03/2026-27%20PMC%20Budget%20MC_0.pdf"
TOTALS = 156690000000, 139950000000              # the whole budget, and the whole draft
DETAIL = ("tm", "dt", "l", "f", "uq", "q")      # shown only on an item's own page
LINKING = ("ln", "ld", "rn", "rd")   # used here, not on the page


# ---------- checks ----------
def page_texts(source):
    pdf = pypdfium2.PdfDocument(pdf_path(source))
    return [page.get_textpage().get_text_range().translate(DIGITS) for page in pdf]


def numbers_in(text):
    text = re.sub(r"(?<=\d),(?=\d)", "", text).replace("=", ".")
    return {round(float(x), 2) for x in re.findall(r"\d+(?:\.\d+)?", text)}


def amount_found(amount, numbers, text=""):
    """The agenda may print rupees, lakh (100,000), crore (10,000,000) or "1 crore 70 lakh"."""
    crore, lakh = int(amount // 1e7), round(amount % 1e7 / 1e5, 2)
    if crore and lakh and re.search(rf"(?<!\d){crore}\D{{1,14}}{lakh:g}(?!\d)", text):
        return True
    return any(round(v, 2) in numbers for v in (amount, amount / 1e5, amount / 1e7, float(int(amount))))


def check(item, pages):
    """Reasons why a person should look at this item."""
    first = item["page"] - 1
    if not 0 <= first < len(pages):
        return ["the page number is outside the PDF"]
    text = " ".join(pages[first:first + 3])
    near = numbers_in(text)
    why = []
    if item["number"] not in numbers_in(pages[first]):
        why.append(f"item number {item['number']} is not on page {item['page']}")
    if item["amount_rupees"] and not amount_found(item["amount_rupees"], near, text):
        why.append(f"amount {item['amount_rupees']:,.0f} is not in the PDF text")
    for ward in item["wards"]:
        if int(re.sub(r"\D", "", ward) or 0) not in near:
            why.append(f"ward {ward} is not in the PDF text")
    if item["letter_number"] and re.fullmatch(r"\d+", item["letter_number"]) and int(item["letter_number"]) not in near:
        why.append(f"letter number {item['letter_number']} is not in the PDF text")
    for side, name in (("from", "money taken away"), ("to", "money added")):
        rows = [line["amount_rupees"] for line in item["lines"] if line["direction"] == side]
        if item["kind"] == "transfer" and item["amount_rupees"] and rows and None not in rows:
            if abs(sum(rows) - item["amount_rupees"]) > 1000:
                why.append(f"the lines for {name} add up to {sum(rows):,.0f}, not {item['amount_rupees']:,.0f}")
    if not item["complete"]:
        why.append("the item runs past the pages that were read")
    if item["unsure"]:
        why.append("Claude was unsure: " + item["unsure"])
    return why


# ---------- reading ----------
def clean_wards(wards):
    good = []
    for ward in wards:
        m = re.fullmatch(r"(\d{1,2})\s*-?\s*([A-E]?)", ward.strip().upper())
        if m and 1 <= int(m[1]) <= 41:
            good.append(str(int(m[1])) + m[2])
    return list(dict.fromkeys(good))


def iso(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def title_date(title):
    m = TITLE_DATE.search(title)
    return iso(f"20{m[4]}-{int(m[2]):02d}-{int(m[1]):02d}") if m else None


def meeting_day(source, found, notes):
    printed, titled = iso(found["meeting_date"]), title_date(source["title"])
    if printed and titled and printed != titled:
        notes.append(f"- {source['key']}: the page says {printed}, PMC's title says {titled}. Used the page.")
    day = printed or titled
    # an agenda is listed close to its meeting, so a distant date is a misreading
    if not day or abs((date.fromisoformat(day) - date.fromisoformat(source["listed"])).days) > 45:
        notes.append(f"- {source['key']}: meeting date {day} looks wrong. Not shown on the site.")
        return None
    return day


def read_new(notes):
    """New records in the format the page uses, plus notices of adjourned meetings."""
    records, moved = {}, {}
    misprint, corrections = load(DATA / "misprints.json", {}), load(CORRECTIONS, {})
    listed = list(csv.DictReader(open(ROOT / "pipeline" / "corporators.csv", encoding="utf-8")))
    members = {r["name"] for r in listed}
    also = {other: r["name"] for r in listed for other in r["also"].split(";") if other}   # other printed names
    for source in load(SOURCES, []):
        path = EXTRACTED / f"{source['key']}.json"
        if source["status"] != "read" or not path.exists():
            continue
        found = load(path, None)
        for a in found["adjournments"]:
            if iso(a["meeting_date"]) and iso(a["adjourned_to"]):
                at = (source["body"], a["meeting_date"])
                moved[at] = max(moved.get(at, ""), a["adjourned_to"])   # some were adjourned twice
        if not found["items"]:
            continue
        day = meeting_day(source, found, notes)
        if not day:
            continue
        before = None
        try:
            pages = page_texts(source)
        except (OSError, RuntimeError) as error:
            notes.append(f"- {source['key']}: the PDF could not be opened for checking ({error}). Its items are left out.")
            continue
        for it in found["items"]:
            number = misprint.get(f"{source['key']}/{it['number']}") or it["overall_number"] or it["number"]
            urgent = it["overall_number"] is not None
            if before and number > before + 1:
                notes.append(f"- {source['key']}: numbers jump from {before} to {number}. Items may be missing.")
            before = number
            it["page"] = corrections.get(f"{source['body']}-{number}", {}).get("p", it["page"])
            why = check(it, pages)
            taken = [f"The agenda prints the name as {m}, taken here to be {also[m]}." for m in it["movers"] if m in also]
            it["movers"] = [also.get(m, m) for m in it["movers"]]
            why += [f"{m} is not in the list of members" for m in it["movers"] if m not in members]
            if why:
                notes.append(f"- {source['key']} item {number}, page {it['page']}: " + "; ".join(why))
            record = dict(
                b=source["body"], n=number, d=day, t=it["title"].strip(), c=it["topic"], k=it["kind"],
                s=it["summary"].strip(), pl=list(dict.fromkeys(it["places"]))[:15],
                w=clean_wards(it["wards"]), m=list(dict.fromkeys(it["movers"])),
                a=it["amount_rupees"], al=it["amount_label"] or "", v=it["organisation"] or "",
                ln=it["letter_number"], ld=iso(it["letter_date"]), off=iso(it["put_off_on"]),
                rn=it["committee_resolution_number"], rd=iso(it["committee_resolution_date"]),
                tm=it["title_marathi"], dt=it["details"],
                l=[dict(x=x["direction"], w=x["work"], d=next(iter(clean_wards([x["ward"] or ""])), ""),
                        a=x["amount_rupees"], c=x["budget_code"] or "") for x in it["lines"]],
                uq=" ".join(taken) or it["unsure"] or "",
                f=[[f["label"], f["value"]] for f in it["facts"]],
                chk=int(any("not in the PDF text" in w or "not on page" in w or "add up" in w for w in why)),
                at=dict(n=number, d=day, u=source["url"], p=it["page"], dk=int(urgent)))
            if it["old_ward_number"] and record["w"]:
                record["wn"] = (f"PMC's agenda says Ward {', '.join(record['w'])}. That does not fit the places named, "
                                "so it is probably an old ward number, and the item is not filed under that ward.")
                record["w"] = []
            if (source["body"], number) in records:
                notes.append(f"- {source['key']}: item {number} appears twice. Kept the first.")
                continue
            records[source["body"], number] = record
    return records, moved


# ---------- linking ----------
def same_matter(a, b):
    """Two agenda entries are the same matter when they rest on the same letter and amount."""
    if a["b"] != b["b"] or not a["ld"] or a["ld"] != b["ld"]:
        return False
    if a["a"] and b["a"] and abs(a["a"] - b["a"]) > 1000:
        return False
    if a["b"] == "GB" and a.get("rn") and b.get("rn") and a["rn"] != b["rn"]:
        return False
    if a["ln"] or b["ln"]:
        return a["ln"] == b["ln"]
    return bool(a["m"]) and set(a["m"]) == set(b["m"]) and set(a["w"]) == set(b["w"]) and a["a"] == b["a"]


def closest(new, options):
    """The one option that clearly resembles the new record most, or None."""
    words = lambda r: set(re.findall(r"[a-z]{4,}", (r["s"] + " " + r["v"]).lower()))
    mine = words(new)
    ranked = sorted(((len(mine & words(o)) / max(1, len(mine | words(o))) + (set(o["w"]) == set(new["w"])) * 0.2, i)
                     for i, o in enumerate(options)), reverse=True)
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.15:
        return None
    return options[ranked[0][1]]


def link(records, corrections, notes):
    """Join each record to the matter it continues, or start a new matter."""
    matters = []
    for _, new in sorted(records.items(), key=lambda kv: (kv[1]["d"], kv[1]["n"])):
        apart = corrections.get(f"{new['b']}-{new['n']}", {}).get("not", [])
        earlier = [m for m in matters if m["d"] < new["d"] and same_matter(m, new)
                   and not any(h["n"] in apart for h in m["h"])]
        history = []
        old = closest(new, earlier) if earlier else None
        if old:
            matters.remove(old)
            history = old["h"]
            history[-1]["off"] = new["off"] or history[-1]["d"]
        elif earlier:
            notes.append(f"- {new['b']} item {new['n']}: could continue any of items {', '.join(str(m['n']) for m in earlier)}. Not linked.")
        elif new["off"]:
            history = [dict(n=None, d=new["off"], off=new["off"])]
        matter = {k: v for k, v in new.items() if k not in ("at", "off")}
        matters.append(dict(matter, h=history + [new["at"]]))
    return matters


def same_firms(matters):
    """PMC prints a firm's name in several ways. Use one spelling, so that a firm has one page."""
    def plain(name):
        name = re.sub(r"^\s*(m/s\.?|messrs\.?|me\.)\s*", "", name.lower())
        name = re.sub(r"\b(private|pvt)\b\.?", "pvt", re.sub(r"\b(limited|ltd)\b\.?", "ltd", name))
        return re.sub(r"[^a-z0-9]+", "", name.replace("&", "and"))
    spellings = {}
    for m in matters:
        if m["v"]:
            spellings.setdefault(plain(m["v"]), Counter())[m["v"]] += 1
    for m in matters:
        if m["v"]:
            # the most frequent spelling, and rather "Shree Works" than "SHREE WORKS"
            m["v"] = max(spellings[plain(m["v"])].items(), key=lambda kv: (kv[1], not kv[0].isupper(), kv[0]))[0]


def join_bodies(matters):
    """Show on each committee item which General Body agendas took it up, and the reverse."""
    committee = {h["n"]: (m, h) for m in matters if m["b"] == "SC" for h in m["h"] if h["n"]}
    for m in matters:
        if m["b"] != "GB" or not m.get("rn") or not m.get("rd") or m["rd"] < START:
            continue
        m["sc"] = dict(n=m["rn"], d=m["rd"])
        source, seen = committee.get(m["rn"], (None, None))
        # the resolution carries the item's number; an adjourned meeting can be some weeks later
        if seen and 0 <= (date.fromisoformat(m["rd"]) - date.fromisoformat(seen["d"])).days <= 35:
            m["sc"]["ok"] = 1
            source.setdefault("g", []).append({k: m["h"][-1][k] for k in ("n", "d")})


def correct(matters, corrections):
    """Apply data/corrections.json, for example {"GB-594": {"p": 1, "v": "Creative Enterprises"}}. Keys are the
    short field names used in this file. "p" is the PDF page of that appearance; the rest belongs to the matter."""
    for m in matters:
        for seen in m["h"]:
            fix = corrections.get(f"{m['b']}-{seen['n']}", {})
            seen["p"] = fix.get("p", seen.get("p"))
            if seen is m["h"][-1]:
                m.update({k: v for k, v in fix.items() if k not in ("p", "not")})


def other_model(matters, notes):
    """Objections from the check by another company's model that nobody has settled yet."""
    keys = {s["url"]: s["key"] for s in load(SOURCES, [])}
    settled = load(DATA / "settled.json", {})
    for m in matters:
        seen, name = m["h"][-1], f"{m['b']}-{m['n']}"
        done = load(CROSSCHECKED / f"{keys[seen['u']]}.json", {}).get(str(m["n"]))
        if not done or done["mark"] != mark(claims(m, seen), seen["p"]):
            continue
        m["ck"] = 2
        problems = [p for p in done["problems"] if p["severity"] != "minor"]
        if problems and name not in settled:
            m["ck"] = 1
            m.setdefault("q", []).append("Two AI readings disagree about part of this item, so check the PDF.")
            notes += [f"- {name}, Gemini, {p['severity']}, {p['field']}: the site says “{p['site_says']}”. PDF: {p['pdf_says']}" for p in problems]


def second_reading(matters, notes):
    """Note on each item what the check against the PDF left open."""
    keys = {s["url"]: s["key"] for s in load(SOURCES, [])}
    checks, unchecked = {}, 0
    for m in matters:
        seen = m["h"][-1]
        key = keys[seen["u"]]
        if key not in checks:
            checks[key] = load(VERIFIED / f"{key}.json", {})
        done = checks[key].get(str(m["n"]))
        name = f"{m['b']} item {m['n']}"
        if not done or done["mark"] != mark(claims(m, seen), seen["p"]):
            unchecked += 1
            notes.append(f"- {name}: not yet checked against the PDF in a second reading.")
            continue
        m["ck"] = 1
        if done["private"]:
            notes.append(f"- {name}: may name a private person.")
        for p in done["problems"]:
            if p["severity"] != "minor":
                m.setdefault("q", []).append(p.get("reader_note") or f"The {p['field'].replace('_', ' ')} may not match the agenda, so check the PDF.")
                notes.append(f"- {name}, {p['severity']}, {p['field']}: the site says “{p['site_says']}”. PDF: {p['pdf_says']}")
    return unchecked


def funds(matters):
    """Budget transfers that cite a Standing Committee resolution, for the Analysis page. Each row is [item number,
    where the money stays, {ward: rupees gained or lost}]. "in": every ward named ends with what it had. "across":
    money goes from one ward to another. "": the agenda does not make it clear, because a line names no ward or an
    old number, or because the same work is printed under another ward. A transfer that a later resolution cancels, or
    that is on the agenda twice, is counted once."""
    passed = [m for m in matters if m["b"] == "GB" and m["k"] == "transfer" and m.get("sc") and m["m"]]
    cancelled = {int(n) for m in passed for n in re.findall(r"resolution (?:no\. )?(\d+) is being cancelled|no\. (\d+) is being cancelled",
                                                           m["dt"]) for n in n if n}
    alike = lambda a, b: SequenceMatcher(None, a["w"].lower(), b["w"].lower()).ratio() > 0.7

    def repeats(a, b):
        same = lambda x, y: (x["x"], x["d"][:2], x["a"], x["c"]) == (y["x"], y["d"][:2], y["a"], y["c"]) and alike(x, y)
        return set(a["m"]) & set(b["m"]) and len(a["l"]) == len(b["l"]) and all(map(same, a["l"], b["l"]))

    rows, left, twice, kept = [], [], [], []
    for m in sorted(passed, key=lambda m: m["n"]):
        if m["rn"] in cancelled or any(repeats(m, k) for k in kept):
            twice.append(m["n"])
            continue
        kept.append(m)
        sums = {x: sum(l["a"] or 0 for l in m["l"] if l["x"] == x) for x in ("from", "to")}
        if not m["a"] or any(abs(total - m["a"]) > m["a"] / 100 for total in sums.values()):
            left.append(m["n"])   # the agenda's own lines are more than 1% away from its total
            continue
        net = Counter()
        for line in m["l"]:
            net[re.sub(r"\D", "", line["d"])] += (line["a"] or 0) * (1 if line["x"] == "to" else -1)
        moved = {w: round(a) for w, a in net.items() if abs(a) > 1}
        renumbered = len(m["l"]) == 2 and alike(*m["l"])
        kind = "" if "" in net or m.get("wn") or moved and renumbered else "across" if moved else "in"
        rows.append([m["n"], kind, moved if kind == "across" else {}])
    return dict(rows=rows, left=left, twice=twice)


# ---------- budget ----------
def compare(works):
    """What the Standing Committee changed in the Commissioner's draft: [works, rupees in the draft, rupees now]."""
    draft, lines = load(DRAFT, {}), load(CHANGES, {})
    if not draft:
        return None
    kinds = {k: [0, 0, 0] for k in ("added", "raised", "reduced", "same")}
    added, new_topics, by15 = {}, {}, 0
    for w in works:
        before, now = draft.get(w["code"], [0])[0], w["rupees"]
        kind = "added" if not before else "same" if before == now else "raised" if now > before else "reduced"
        by15 += kind == "reduced" and abs(now - before * 0.85) <= 1
        for i, n in enumerate((1, before, now)):
            kinds[kind][i] += n
        if kind == "added":
            for group, key in ((added, w["ward"]), (new_topics, w["topic"])):
                count, rupees = group.get(key, (0, 0))
                group[key] = (count + 1, rupees + now)
    dropped = [w | dict(zip(("rupees", "page"), draft[w["code"]])) for w in lines["dropped"]]
    income = lines["income"]
    assert sum(x["rupees"] for x in income) == TOTALS[0] - TOTALS[1], "the added income does not explain the larger budget"
    assert sum(k[1] for k in kinds.values()) + sum(w["rupees"] for w in dropped) == sum(w[0] for w in draft.values())
    return dict(kinds=kinds, by15=by15, wards={k: v for k, v in added.items() if k}, topics=new_topics, dropped=dropped,
                income=income, count=len(draft), rupees=sum(w[0] for w in draft.values()), pdf=DRAFT_PDF)


def budget(matters):
    """The budgeted works for site/budget.json, and totals for the front page. Links works and agenda items by code."""
    works, draft = load(WORKS, []), load(DRAFT, {})
    by_code = {w["code"]: w for w in works}
    cited = {}
    for m in matters:
        for line in m["l"]:
            work = by_code.get(line["c"].replace(" ", ""))
            if work:
                line["b"] = work["rupees"]
                cited.setdefault(work["code"], []).append(f"{m['b']}-{m['n']}")
    topics = sorted({w["topic"] for w in works})
    rows = [[w["code"], w["work"], f"{w['ward'] or ''}{w['seat'] or ''}", topics.index(w["topic"]), w["rupees"], w["page"],
             w["note"] or "", [p for p in w["places"] if p not in w["work"]], list(dict.fromkeys(cited.get(w["code"], []))),
             *draft.get(w["code"], [])]
            for w in sorted(works, key=lambda w: (-w["rupees"], w["page"], w["code"]))]
    by_topic, by_ward = {}, {}
    for w in works:
        for group, key in ((by_topic, w["topic"]), (by_ward, w["ward"])):
            count, rupees = group.get(key, (0, 0))
            group[key] = (count + 1, rupees + w["rupees"])
    return rows, dict(topics=topics, by_topic=by_topic, wards={k: v for k, v in by_ward.items() if k}, count=len(works),
                      rupees=sum(w["rupees"] for w in works), pdf=BUDGET_PDF, draft=compare(works), totals=TOTALS)


# ---------- page ----------
def assemble():
    """Every matter as the website shows it, and the notes for a person."""
    notes = []
    corrections = load(CORRECTIONS, {})
    records, moved = read_new(notes)
    read = len(records)
    matters = link(records, corrections, notes)
    for m in matters:
        for h in m["h"]:
            if (m["b"], h["d"]) in moved:
                h["adj"] = moved[m["b"], h["d"]]
    correct(matters, corrections)
    same_firms(matters)
    join_bodies(matters)
    return matters, notes, read


def main():
    matters, notes, read = assemble()
    unchecked = second_reading(matters, notes)
    other_model(matters, notes)
    people, wards = [], {}
    for r in csv.DictReader(open(ROOT / "pipeline" / "corporators.csv", encoding="utf-8")):
        if r["seat"]:
            wards.setdefault(re.sub(r"\D", "", r["seat"]), []).append([r["seat"], r["name"], r["party"]])
        people.append([r["name"], r["seat"], r["party"], r["marathi"], r["official"], r["also"].replace(";", ", ")])
    listed = {p[0] for p in people}
    people += [[name, "", "", "", "", ""] for name in sorted({n for m in matters for n in m["m"]} - listed)]
    names = load(ROOT / "pipeline" / "ward_names.json", {})
    # ward office, population and area, from the Municipal Commissioner's order of 6 March 2026 (WARD_ORDER)
    facts = {r["ward"]: [r["office"], int(r["population"]), float(r["area_sqkm"])]
             for r in csv.DictReader(open(ROOT / "pipeline" / "wards.csv", encoding="utf-8"))}
    today = date.today()
    works, budget_totals = budget(matters)
    urls = list(dict.fromkeys(h["u"] for m in matters for h in m["h"] if h.get("u")))
    where = {u: i for i, u in enumerate(urls)}
    files, light = {}, []
    for m in matters:
        # the long texts and tables go in one file per body and month, loaded when an item is opened
        files.setdefault(f"{m['b']}-{m['d'][:7]}", {})[f"{m['b']}-{m['n']}"] = {k: m[k] for k in DETAIL if m.get(k)}
        slim = {k: v for k, v in m.items() if k not in DETAIL + LINKING and v not in (None, "", 0)}
        slim["h"] = [{k: where[v] if k == "u" else v for k, v in h.items() if v not in (None, 0) or k == "u"} for h in m["h"]]
        light.append(slim)
    files["budget"] = works
    SITE.mkdir(exist_ok=True)
    for old in SITE.glob("*.json"):
        old.unlink()
    for name, items in sorted(files.items()):
        (SITE / f"{name}.json").write_text(json.dumps(items, ensure_ascii=False, separators=(",", ":")), "utf-8")
    stamp = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:8]
    data = dict(matters=light, wards=[[k, v, wards.get(k, []), *facts[k]] for k, v in names.items()], ward_order=WARD_ORDER, people=people, urls=urls, budget=budget_totals, funds=funds(matters),
                unverified=unchecked, checked=f"{today.day} {today:%B %Y}", stamp=stamp,
                unread=sum(s["status"] == "new" for s in load(SOURCES, [])))
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = (ROOT / "pipeline" / "template.html").read_text("utf-8")
    if "/*DATA*/null" not in page:
        sys.exit("template.html has no place for the data")
    (ROOT / "index.html").write_text(page.replace("/*DATA*/null", blob), "utf-8")
    REVIEW.write_text("# To check by hand\n\n" + ("\n".join(notes) if notes else "Nothing was flagged.") + "\n", "utf-8")
    print(f"{len(matters)} matters ({read} items read), {unchecked} not checked yet, {len(notes)} notes in data/review.md")


if __name__ == "__main__":
    main()
