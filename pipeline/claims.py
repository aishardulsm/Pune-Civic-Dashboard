"""What the website says about an item, in the form that the checker compares with the PDF."""
import hashlib
import json


def claims(matter, seen):
    if seen is not matter["h"][-1]:
        return dict(number=seen["n"], same_matter_as=dict(
            headline=matter["t"], summary=matter["s"], amount_rupees=matter["a"], organisation=matter["v"]))
    record = dict(
        number=seen["n"], meeting_date=seen["d"], headline=matter["t"], marathi_subject=matter["tm"],
        summary=matter["s"], details=matter["dt"], type=matter["k"], topic=matter["c"],
        amount_rupees=matter["a"], amount_label=matter["al"], organisation=matter["v"], wards=matter["w"],
        ward_note=matter.get("wn"), proposed_by=matter["m"], places=matter["pl"],
        figures=[f"{label}: {value}" for label, value in matter["f"]],
        lines=[dict(direction=x["x"], work=x["w"], ward=x["d"], amount_rupees=x["a"], budget_code=x["c"]) for x in matter["l"]])
    if matter["uq"]:
        record["reading_note"] = matter["uq"]
    if matter.get("sc"):
        record["cites_committee_resolution"] = f"{matter['sc']['n']} of {matter['sc']['d']}"
    return {k: v for k, v in record.items() if v not in (None, "", [])}


def mark(claim, page):
    """Changes whenever the website would say something else about the item."""
    return hashlib.sha256(json.dumps([claim, page], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
