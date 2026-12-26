"""Optional step. Have a different company's model, Google's Gemini, repeat the check against the PDFs.

Two readings by the same model can share a blind spot; a model from another maker is unlikely to have the
same one. It gets the same pages, records and instructions as verify.py. Its objections are never applied
by themselves: build.py lists them in data/review.md and puts a note on the item until someone settles them
in data/settled.json, for example {"SC-12": "Gemini misread 8 as 6; the page prints 8."}.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import verify
import verify_test
from common import CROSSCHECKED, load, save

BASE = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com")


def ask(model, params):
    """Send one verify.py request to Gemini. Returns (report or None, tokens in, tokens out)."""
    pdf, text = params["messages"][0]["content"]
    body = {
        "systemInstruction": {"parts": [{"text": params["system"][0]["text"]}]},
        "contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": "application/pdf", "data": pdf["source"]["data"]}}, {"text": text["text"]}]}],
        "generationConfig": {"responseFormat": {"text": {
            "mimeType": "APPLICATION_JSON", "schema": params["output_config"]["format"]["schema"]}}},
    }
    request = urllib.request.Request(
        f"{BASE}/v1beta/models/{model}:generateContent", json.dumps(body).encode(),
        {"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
    began = time.time()
    for wait in (15, 60, 120, 0):
        try:
            with urllib.request.urlopen(request, timeout=400) as reply:
                answer = json.load(reply)
            break
        except urllib.error.HTTPError as error:
            why = error.read().decode(errors="replace")
            why = " ".join(why.split())[:1500]
            print(f"{model} answered {error.code} after {time.time() - began:.0f} s: {why[:300]}", flush=True)
            if error.code not in (429, 500, 503) or not wait:
                print(f"Gemini refused a request: {error.code} {why}")
                return None, 0, 0
        except OSError as error:
            print(f"{model}: {error} after {time.time() - began:.0f} s", flush=True)
            if not wait:
                print(f"{model} could not be reached: {error}")
                return None, 0, 0
        time.sleep(wait)
    print(f"{model} took {time.time() - began:.0f} s", flush=True)
    used = answer.get("usageMetadata", {})
    spent = used.get("promptTokenCount", 0), used.get("candidatesTokenCount", 0) + used.get("thoughtsTokenCount", 0)
    try:
        parts = answer["candidates"][0]["content"]["parts"]
        return verify.Report.model_validate_json("".join(p.get("text", "") for p in parts if not p.get("thought"))), *spent
    except (KeyError, IndexError, ValueError) as error:
        print(f"Unusable answer: {str(error)[:200]}", flush=True)
        return None, *spent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="gemini-4-hydrogen")
    parser.add_argument("--limit", type=int, default=0, help="most requests to send (0 = everything unchecked)")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--test", type=int, default=0, help="requests with planted errors, to see how many it finds")
    parser.add_argument("--compare", default="", help="with --test: other models to test as well, separated by commas")
    args = parser.parse_args()
    if not os.environ.get("GEMINI_API_KEY"):
        print("No GEMINI_API_KEY, so the check by a second company's model is skipped.")
        return
    if args.test:
        trial = verify_test.prepare(args.test)
        models = [args.model, *filter(None, args.compare.split(","))]
        with ThreadPoolExecutor(args.workers * len(models)) as pool:
            answers = {m: [pool.submit(ask, m, w[0]) for w in trial] for m in models}
            for m in models:
                verify_test.score(m, trial, [a.result()[0] for a in answers[m]])
    if args.limit < 0:
        return
    work = verify.plan(folder=CROSSCHECKED)
    work = work[:: max(1, len(work) // args.limit)][:args.limit] if args.limit else work
    total_in = total_out = failed = items = 0
    with ThreadPoolExecutor(args.workers) as pool:
        for (key, first, start, marks, _), (report, into, out) in zip(work, pool.map(lambda w: ask(args.model, w[4]), work)):
            total_in, total_out = total_in + into, total_out + out
            if not report:
                failed += 1
                continue
            items += len(marks)
            verify.store(dict(key=key, start=start, marks=marks), report, CROSSCHECKED)
    if work and failed == len(work):
        sys.exit("Gemini answered none of the requests.")
    print(f"{args.model} checked {items} items in {len(work)} requests, {failed} failed, "
          f"{total_in:,} tokens in, {total_out:,} out")


if __name__ == "__main__":
    main()
