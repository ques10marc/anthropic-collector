# AnthropiCollector

A small "git scraping" repository. A scheduled GitHub Action fetches a short
list of public Anthropic pages twice a day, at 7:47 AM and 7:47 PM US Central
time, and commits them, so the git history records every change to those pages.

**Unofficial.** This project is not affiliated with, endorsed by, or sponsored
by Anthropic. The content of the collected pages belongs to its owners; this
repository only keeps copies so that changes can be tracked.

## How it works

- `sources.tsv` lists what to collect.
- `collect.py` (Python standard library only) fetches each source and writes it
  under `pages/`, byte for byte.
- `.github/workflows/collect.yml` runs the tests and then `collect.py` twice a
  day, at 7:47 AM and 7:47 PM US Central time (and on demand), and commits
  `pages/` only if something changed. If one source fails, the other pages are
  still committed and the run is marked failed.

## sources.tsv

A tab-separated file with a header line and one line per page:

| Column | Meaning |
|---|---|
| `path` | Where to save the page, relative to the output folder (no absolute paths, no `..`). |
| `url` | The page to fetch (`http` or `https`). |
| `compare` | When a new fetch replaces the stored file: `exact` always replaces it; `nextjs` leaves it alone if the two copies match once the per-request CSP nonce and the places where Next.js splits its page data into script chunks are ignored. Stored files are always the exact bytes the server sent, byte for byte. |
| `marker` | Text that must appear in the page. A response without it, such as a bot-challenge page, is rejected and any existing file is left untouched. |

A page is written only for an HTTP 200 response with a non-empty body under
10 MB that contains the marker. Failures are reported on stderr, one line per
source, and the exit status is 1 if any source failed.

## Running locally

```
python3 collect.py                    # writes into ./pages/...
python3 collect.py --out /some/folder # write somewhere else
python3 collect.py --sources my.tsv   # use another sources file
python3 -m unittest discover -s tests # run the tests
python3 scripts/scan.py               # check tracked files and commits for leaks
```

`scripts/scan.py` also reads optional local patterns from
`.git/info/identity-patterns` (one per line, never tracked). Those identity
patterns skip `pages/` (collected third-party text); the built-in secret
patterns still check every file.

## Follow the changes

Every collection is a commit. Subscribe to the commits feed:

https://github.com/ques10marc/anthropic-collector/commits/main.atom
