"""How good is the checker? Plant one error in some records and count how many it finds. Nothing is stored."""
import argparse
import csv
import json
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import anthropic

import verify
from common import ROOT, SOURCES, load
from extract import cost, retry, usable


def plant(claim, dice, names):
    """Change one fact of a record in a way that a slip would. Returns the kind of error."""
    options = [k for k in ("amount_rupees", "wards", "proposed_by", "meeting_date", "lines", "figures") if claim.get(k)]
    kind = dice.choice(options)
    if kind == "amount_rupees":
        claim[kind] = round(claim[kind] * dice.choice([10, 0.1, 1.1]), 2)
    elif kind == "wards":
        number = int("".join(c for c in claim[kind][0] if c.isdigit()))
        claim[kind] = [str(number % 41 + 1) + claim[kind][0].lstrip("0123456789"), *claim[kind][1:]]
    elif kind == "proposed_by":
        claim[kind] = [dice.choice([n for n in names if n not in claim[kind]]), *claim[kind][1:]]
    elif kind == "meeting_date":
        claim["summary"] += " The item was approved at this meeting."
        kind = "claim of approval"
    elif kind == "lines":
        row = dice.choice(claim[kind])
        row["amount_rupees"] = (row["amount_rupees"] or 100000) * 2
    else:
        i = dice.randrange(len(claim[kind]))
        claim[kind][i] = claim[kind][i].translate(str.maketrans("123456789", "234567891")) + ("" if any(c.isdigit() for c in claim[kind][i]) else " (12)")
    return kind


def prepare(count):
    """Real requests in which every second record holds one planted error: [(params, {item: kind of error})]."""
    dice, work = random.Random(26), []
    names = [r["name"] for r in csv.DictReader(open(ROOT / "pipeline" / "corporators.csv", encoding="utf-8"))]
    for *_, params in dice.sample(verify.plan(everything=True), count):
        text = params["messages"][0]["content"][1]
        intro, records = text["text"].split("\n\n", 1)
        records, planted = json.loads(records), {}
        for claim in records[::2]:
            if "same_matter_as" not in claim:
                planted[claim["number"]] = plant(claim, dice, names)
        text["text"] = intro + "\n\n" + json.dumps(records, ensure_ascii=False, indent=1)
        work.append((params, planted))
    return work


def score(who, work, reports):
    """Count the planted errors that were found, and the untouched records that were flagged."""
    made, found, calm, alarms = Counter(), Counter(), 0, 0
    for (_, planted), report in zip(work, reports):
        if not report:
            continue
        flagged = {c.number for c in report.checks if any(p.severity != "minor" for p in c.problems)}
        for number, kind in planted.items():
            made[kind] += 1
            found[kind] += number in flagged
            if number not in flagged:
                print(f"Missed: item {number}, {kind}")
        untouched = {c.number for c in report.checks} - set(planted)
        calm, alarms = calm + len(untouched), alarms + len(untouched & flagged)
    print(f"{who} found {sum(found.values())} of {sum(made.values())} planted errors ("
          + ", ".join(f"{k} {found[k]}/{made[k]}" for k in made) + f") and flagged {alarms} of {calm} untouched records")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=0)
    count = parser.parse_args().requests
    if not count:
        return
    client, work = anthropic.Anthropic(), prepare(count)
    with ThreadPoolExecutor(4) as pool:
        messages = list(pool.map(lambda w: retry(client, w[0]), work))
    score("Claude", work, [usable(m, verify.Report) for m in messages])
    print(f"Cost ${sum(cost(m.usage, 1.0) for m in messages):.2f}")


if __name__ == "__main__":
    main()
