"""Step 1. Ask PMC's website which agendas exist and note the new ones."""
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime

from common import BODIES, PDFS, SOURCES, START, key_for, load, save

LIST = "https://webadmin.pmc.gov.in/api/listing-api/committee_decisions"
HEADERS = {"User-Agent": "Mozilla/5.0 (civic agenda reader)"}


def get(url, tries=5):
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=90) as r:
                return r.read()
        except OSError:  # PMC's server often resets connections
            if attempt == tries - 1:
                raise
            time.sleep(3 * (attempt + 1))


def listing(body):
    """Entries published since START, newest first. The site lists newest entries first."""
    page = 1
    while True:
        q = urllib.parse.urlencode(dict(page_no=page, limit=16, sort_by="", status="", lang="en",
                                        slug=BODIES[body], vocabulary="name_of_the_committee"))
        reply = json.loads(get(f"{LIST}?{q}"))
        dates = []
        for node in reply["data"]["nodes"]:
            listed = datetime.strptime(node["display_date"], "%d %B %Y").strftime("%Y-%m-%d")
            dates.append(listed)
            if listed >= START and (node["file"] or "").lower().endswith(".pdf"):
                yield dict(body=body, title=node["title"].strip(), listed=listed, url=node["file"])
        # one very old date can be a typing error, so stop only when a whole page is old
        if page >= reply["meta"]["total_pages"] or (dates and max(dates) < START):
            return
        page += 1


def pdf_path(source):
    """Local copy of a PDF, downloaded if needed."""
    path = PDFS / f"{source['key']}.pdf"
    if not path.exists():
        data = get(source["url"])
        if not data.startswith(b"%PDF"):
            raise RuntimeError(f"not a PDF: {source['url']}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return path


def main():
    known = load(SOURCES, [])
    urls = {s["url"] for s in known}
    new = []
    for body in BODIES:
        for entry in listing(body):
            if entry["url"] not in urls:
                urls.add(entry["url"])
                new.append(dict(entry, key=key_for(body, entry["url"]), status="new"))
    save(SOURCES, sorted(known + new, key=lambda s: (s["listed"], s["key"])))
    print(f"{len(new)} new agenda PDFs, {len(known) + len(new)} known")
    for s in new:
        print("  ", s["body"], s["listed"], s["title"])


if __name__ == "__main__":
    main()
