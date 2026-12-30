# Pune Civic Dashboard

Shows what Pune's Standing Committee and General Body were asked to decide, from PMC's published agendas. Unofficial.

## How it updates itself

`.github/workflows/update.yml` runs these steps:

1. `pipeline/fetch.py` asks PMC's website for agenda PDFs it has not seen yet.
2. `pipeline/extract.py` sends each new PDF to Claude, a few pages at a time, and stores one record per agenda item in `data/extracted/`.
3. `pipeline/build.py` compares numbers, wards and amounts with the PDF's own text, links matters that came back, and writes `index.html` and the detail files in `site/`. Anything doubtful goes in `data/review.md`. An item number that PMC misprinted can be corrected in `data/misprints.json`.
4. `pipeline/verify.py` has Claude compare everything the site shows with the PDF pages, in a separate reading that does not see how the text was made. Fixes go in `data/corrections.json` and are checked again. An open doubt becomes a note on the item's page.
5. `pipeline/crosscheck.py` repeats that check with Google's Gemini, if the repository secret `GEMINI_PMCDASHBOARD` exists. Its objections are listed for you and noted on the item's page, never applied by themselves. On Google's free plan each run stops at the daily limit and the next run goes on from there.
6. The job opens a pull request. **Nothing changes on the website until you merge it.**

## The budget

`pipeline/budget.py` reads PMC's budget book for 2026-27 once. Codes, wards and amounts come from the tables in the PDF and must add up to every total printed there. Claude writes the English and compares it with the pages in a second reading. The result is `data/budget/works.json`, which `build.py` puts on the site. Changing `data/budget_request.json` on a branch starts it. Next year's book needs new page ranges at the top of the script.

`pipeline/draft.py` reads the Municipal Commissioner's draft the same way, without AI, and writes `data/budget/draft.json`. `build.py` matches the two by budget code for the page "What the Standing Committee changed". Added income and dropped works are described in `data/budget/changes.json`.

## Wards

`pipeline/wards.csv` holds the ward office, population and area of the 41 wards, copied from the Municipal Commissioner's order of 6 March 2026 (`WARD_ORDER` in `build.py`). The populations add up to 34,81,359, the city's figure in the 2011 census. The Analysis page uses them for amounts per person. Letters A to E are corporators' seats, not areas.

## Setting it up

1. Settings > Secrets and variables > Actions > New repository secret: `CLAUDE_PMCDASHBOARD`, holding a Claude API key.
2. Settings > Actions > General > Workflow permissions: tick "Allow GitHub Actions to create and approve pull requests".
3. Actions > Update agendas > Run workflow. Leave the limit at 10 for a small test. The log shows the cost.
4. When the test looks right, run it again with limit 0 and a higher dollar limit to read every waiting agenda.
5. To let it run every morning, add the repository variable `AUTO_UPDATE` with the value `on` (same page as the secret, "Variables" tab).

## Changing things

- Instructions to Claude: `pipeline/prompt.md`
- Names and seats of corporators: `pipeline/corporators.csv`
- The page's design and wording: `pipeline/template.html` (never edit `index.html`, it is rebuilt)
- To have one PDF read again, set its `status` to `new` in `data/sources.json`.

`data/corrections.json` holds fixes found by the second reading. You can also add your own there; the names of the fields are at the top of `correct` in `pipeline/build.py`.

`pipeline/corporators.csv` holds the members. Seats, names and parties come from [PMC's list of elected members](https://www.pmc.gov.in/en/b/winning-candidate-list-2026), the ten nominated members from press reports of March 2026.

## Who moved funds

The section "Who moved funds" on the Analysis page is built by `funds` in `pipeline/build.py`. It counts budget transfers on General Body agendas that cite a Standing Committee resolution, by the corporators whose letter or motion the agenda names. A resolution shows that the Standing Committee passed the transfer. It does not show that the General Body approved it or that money was spent. A transfer that a later resolution cancels, or that is listed twice, is counted once. A transfer is left out when its lines are more than 1% away from its printed total.
