# Anna's Archive Downloader

A small, resumable downloader for books listed in an Anna's Archive manifest.
It tries fast direct sources first and only falls back to the slow partner
servers when needed.

## Disclaimer

This project is provided **for educational and illustrative purposes only**.
It is not intended to encourage or facilitate copyright infringement, and the
authors do not condone piracy or the unauthorized distribution of copyrighted
works. The software does not host, store or distribute any content. Use it only
with material you are legally entitled to access, and comply with the laws of
your country and the terms of service of any site you interact with. You are
solely responsible for how you use this software.

## Features

- Source order: **Libgen.li → Anna's Archive Slow Partner Servers**.
- Also starts from a **wishlist of titles, authors and ISBNs**, resolving them to
  Anna's Archive md5s.
- Verifies the Anna's Archive md5 on every download.
- Resumes from a JSON state file, so interrupted runs can continue.
- CloakBrowser by default for Anna's Archive and wishlist searches, with
  DDoS-Guard handling.
- Optional FlareSolverr integration as an alternative transport.
- Optional Aria2 JSON-RPC downloads, visible in AriaNg, with CloakBrowser
  resolving links in batches: several Anna's Archive countdowns are waited out
  at the same time while Aria2 downloads in parallel.
- Automatic retry with exponential backoff when a download gets HTTP 429.
- English identifiers, messages and command-line options.

## Requirements

- Python 3.11+
- `curl` in `PATH`
- Node.js and the `cloakbrowser` module for the default Anna's Archive and
  wishlist transport, installed locally or globally with npm. The helper tries
  `$CLOAKBROWSER_MODULE`, then a local `cloakbrowser` package, then the global
  npm path `~/.npm-global/lib/node_modules/cloakbrowser/dist/index.js`.
- Optional, for FlareSolverr: a running FlareSolverr instance.
- Optional, for Aria2: a running Aria2 JSON-RPC endpoint.

## Manifest

The manifest is a CSV file with a header row.

| Data | Column |
| --- | --- |
| Title | `title` |
| Author | `author` |
| Format (optional) | `file_format` |
| md5 or Anna's Archive URL | `link_md5` (or `md5`) |

Example:

```csv
title,author,file_format,link_md5
The Left Hand of Darkness,Ursula K. Le Guin,epub,https://annas-archive.org/md5/0123456789abcdef0123456789abcdef
The Name of the Rose,Umberto Eco,pdf,0123456789abcdef0123456789abcdef
```

Column names are case-insensitive and common alternatives are accepted, including
the Italian names `titolo`, `autore`, `formato_file` and `formato`.

By default the script reads `manifest.csv` next to itself
(`download-anna-archive.py`). Use `--csv` to point to another file.

## Wishlist: titles, authors, ISBNs

`--wishlist` accepts a list of books without md5s. Each entry is searched on
Anna's Archive, the best match is chosen, and its md5 is passed to the normal
download pipeline. If both `--csv` and `--wishlist` are given, the two lists are
combined.

CSV or TSV example (column names are case-insensitive):

```csv
title,author,isbn,file_format,language
The Left Hand of Darkness,Ursula K. Le Guin,,epub,English
,,9780441478125,,
The Name of the Rose,Umberto Eco,9780151446476,,
```

Only `title`, `isbn` or `query` is required; the author improves matching.
`file_format` and `language` are optional filters: if no result matches them,
the entry stays unresolved.
`link_md5` (or `md5`) can also be added to skip the search for a known file,
and a `query` column performs a free-text search instead of title/author.
Goodreads and LibraryThing exports are recognized: `Title`, `Author`, `ISBN`
and `ISBN13` are mapped automatically, with `ISBN13` preferred. Italian column
names (`titolo`, `autore`, `lingua`, `formato`) work too, and a headerless CSV
is read positionally as title, author, ISBN, format, language.

Plain-text lists are also accepted, one book per line:

```text
# Title | Author | ISBN | format | language
The Left Hand of Darkness | Ursula K. Le Guin | | epub
9780441478125
The Name of the Rose — Umberto Eco
```

Fields can be separated by `|` or a tab; a bare ISBN and `ISBN: <value>` are
accepted. `#` starts a comment.

Resolve first, then review the generated manifest:

```bash
# Resolution uses CloakBrowser
python3 download-anna-archive.py \
  --wishlist books.csv --out ~/anna-archive --resolve-only

# The generated manifest needs no browser for Libgen.li
python3 download-anna-archive.py --csv ~/anna-archive/wishlist-resolved.csv \
  --out ~/anna-archive --libgen-only
```

Or resolve and download in one run:

```bash
# First pass: resolve the list and try Libgen.li
python3 download-anna-archive.py \
  --wishlist books.csv --out ~/anna-archive --libgen-only

# Later passes reuse the resolution cache
python3 download-anna-archive.py --wishlist books.csv --out ~/anna-archive \
  --anna-only --retry
```

Resolution uses the same transport as Anna's Archive downloads: CloakBrowser
by default, or FlareSolverr with `--flaresolverr`. With `--libgen-only` the
search still queries Anna's Archive to find the md5, while downloads stay
restricted to Libgen.li.

Resolution details:

- ISBN searches are the most reliable; title/author matches are fuzzy and
  low-confidence results are left unresolved instead of downloading the wrong
  book. The first page of results (up to 50 hits) is considered, so use a more
  specific title/author or the ISBN when a match is missing.
- Results are cached in `<out>/resolved.json`. Resolved entries are reused on
  later runs, including after an interrupted download.
- `<out>/wishlist-resolved.csv` is written after each resolution pass and is a
  valid `--csv` manifest. `<out>/wishlist-unresolved.csv` lists entries that
  need a better title, author or ISBN.
- `--retry` also retries cached unresolved entries; `--refresh-search` ignores
  the cache and searches every entry that needs a search again.
- If Anna's Archive shows a DDoS-Guard check that CloakBrowser cannot pass,
  complete it once in the CloakBrowser profile, or use `--flaresolverr`, then
  run the command again.

## Quick start

The recommended workflow is two passes, from the fastest source to the
slowest:

```bash
# 1. Direct Libgen.li downloads only
python3 download-anna-archive.py --csv manifest.csv --out ~/anna-archive --libgen-only

# 2. Anna's Archive for the rest
python3 download-anna-archive.py \
  --csv manifest.csv --out ~/anna-archive --anna-only --retry \
  --aria2 http://127.0.0.1:6800/jsonrpc --parallel 3 --max-size-mb 150
```

### Recommended generic command

For a normal run that tries Libgen.li first and falls back to Anna's Archive,
the ideal command is:

```bash
python3 download-anna-archive.py \
  --csv manifest.csv \
  --out ~/anna-archive \
  --retry --pause 2 \
  --aria2 http://127.0.0.1:6800/jsonrpc \
  --parallel 3 \
  --resolve-parallel 5 \
  --retry-429 3 --retry-429-wait 60
```

Replace `manifest.csv` and `~/anna-archive` with your own paths. The Aria2
secret is read from `ARIA2_RPC_SECRET`, `--aria2-secret-file` or
`~/.config/aria2/.env`; the Aria2 download directory defaults to
`~/Downloads/aria2`. Add `--max-size-mb N` if you want to skip large files.

The same passes work with `--wishlist` instead of `--csv`: the first run
resolves the titles/ISBNs and caches the matches, so later passes reuse them.

CloakBrowser is used by default. If FlareSolverr is running, add
`--flaresolverr http://127.0.0.1:8191` to the Anna's Archive pass to use it
instead.

Running without `--libgen-only` or `--anna-only` uses both sources in order.

## Main options

| Option | Meaning |
| --- | --- |
| `--csv PATH` | Manifest file (default: `manifest.csv` next to the script). |
| `--wishlist PATH` | List of titles/authors/ISBNs to resolve before downloading. |
| `--out DIR` | Destination directory (default: `~/Downloads/anna-archive`). |
| `--from N` | Start from manifest row N (1-based). |
| `--limit N` | Download at most N files (0 = all). |
| `--pause SEC` | Pause between books and wishlist searches (default: 3). |
| `--server-attempts N` | Slow Partner Servers to try per book (default: 3). |
| `--verify-wait SEC` | Maximum time to get past DDoS-Guard (default: 300). |
| `--libgen-only` | Only Libgen.li. Missing books stay pending for a later pass. |
| `--anna-only` | Only Anna's Archive. |
| `--links-only` | Extract links without downloading. |
| `--retry` | Retry books previously marked as failed, and unresolved wishlist entries. |
| `--retry-429 N` | Retry a download that gets HTTP 429 (default: 3; 0 disables). |
| `--retry-429-wait SEC` | Initial 429 backoff, doubled each retry (default: 60, capped at 900). |
| `--resolve-only` | Resolve `--wishlist` and write the manifest without downloading. |
| `--refresh-search` | Search every wishlist entry again, ignoring the cache. |
| `--flaresolverr URL` | Use FlareSolverr instead of CloakBrowser. |
| `--cloakbrowser` | Use CloakBrowser (default); cannot be combined with `--flaresolverr`. |
| `--aria2 URL` | Send downloads to Aria2 over JSON-RPC. |
| `--aria2-secret SECRET` | Aria2 RPC token. |
| `--aria2-secret-file PATH` | `.env` file containing `ARIA2_RPC_SECRET`. |
| `--aria2-dir DIR` | Host directory mapped to Aria2's `/downloads`. |
| `--aria2-container-dir DIR` | Download directory as seen inside the container. |
| `--aria2-timeout SEC` | Overall Aria2 download timeout (0 = none). |
| `--parallel N` | Keep up to N Aria2 downloads in flight (default: 3). |
| `--resolve-parallel N` | Wait for up to N Anna's Archive countdowns at the same time (default: same as `--parallel`). |
| `--max-size-mb MB` | Skip files larger than N MB (0 = no limit). |

`--libgen-only` and `--anna-only` are mutually exclusive.

## Configuration

Every default can be overridden with an environment variable, so the script
does not need editing on another machine:

| Variable | Meaning |
| --- | --- |
| `ANNA_MANIFEST` | Default manifest path. |
| `ANNA_OUT` | Default destination directory. |
| `ANNA_CLOAK_PROFILE` | CloakBrowser persistent profile directory. |
| `ANNA_BASE` | Anna's Archive base URL. |
| `ANNA_LIBGEN_MIRRORS` | Comma-separated Libgen mirrors to try. |
| `ANNA_USER_AGENT` | User-Agent used for HTTP requests. |
| `NODE_BIN` | Node.js executable used by the CloakBrowser helper. |
| `CURL_BIN` | Curl executable used for HTTP requests. |
| `CLOAKBROWSER_MODULE` | Explicit path or package name for the CloakBrowser module. |
| `ARIA2_RPC_SECRET` | Aria2 RPC secret. |
| `ARIA2_SECRET_FILE` | `.env` file containing `ARIA2_RPC_SECRET`. |
| `ARIA2_DIR` | Host directory mapped to Aria2's `/downloads`. |
| `ARIA2_CONTAINER_DIR` | Download directory as seen inside the Aria2 container. |

Defaults are platform-aware: the CloakBrowser profile uses the corresponding
cache directory on macOS, Windows or Linux.

## Installation

The two scripts are self-contained and have no hardcoded paths. Clone the
repository, or copy both files into the same directory:

```bash
git clone https://github.com/sphoneix22/anna-archive-bulk-downloader.git
cd anna-archive-bulk-downloader
```

Keep the two scripts together: the Python script loads
`download-anna-cloak.mjs` from its own directory.

1. Install Python 3.11+ and `curl`; add the optional tools you need.
2. Put the manifest in the repository directory as `manifest.csv`, or set
   `ANNA_MANIFEST` / pass `--csv`. Alternatively pass `--wishlist` with titles,
   authors or ISBNs.
3. Choose the destination with `--out` or `ANNA_OUT`.
4. Run the two passes: `--libgen-only`, then `--anna-only`.
5. If a site changes domain or mirror, override `ANNA_BASE` or
   `ANNA_LIBGEN_MIRRORS` instead of editing the code.
6. Optional tools are configured through the environment variables above.

## Aria2

When `--aria2` is set, Aria2 receives the resolved URL and downloads the file
into its staging directory. The script then verifies the md5 and moves the file
to `--out`. Link resolution is batched: CloakBrowser opens up to
`--resolve-parallel N` Slow Partner pages at once, so their countdowns run
concurrently instead of one after another, and keeps a few resolved links ready.
As soon as a download slot is free the next link is queued. `--parallel N`
controls how many downloads stay in flight. If the browser is blocked or the
daily limit is reached, the script stops resolving new links, lets the
downloads already queued finish, and exits.

`--resolve-parallel` defaults to the value of `--parallel`. It only affects
CloakBrowser: FlareSolverr and `--libgen-only` keep resolving one link at a
time.

A download that gets HTTP 429 is not marked as failed immediately: the job is
removed from Aria2, kept as `retry429`, and restarted after 60s, 120s, 240s
(capped at 15 minutes). New starts pause during the backoff so the server is
not hammered further. After `--retry-429` retries the book is marked
`unavailable`; `--retry-429 0` disables the behaviour. If the partner server
limits simultaneous downloads, keep `--parallel` at 3: retrying while more
connections are already active usually gets another 429.

The RPC secret is read, in order, from:

1. `--aria2-secret`
2. `ARIA2_RPC_SECRET`
3. `--aria2-secret-file`, then `ARIA2_SECRET_FILE`
   (default: `~/.config/aria2/.env`)

The host directory comes from `--aria2-dir`, then `ARIA2_DIR` (default:
`~/Downloads/aria2`). It must match the directory mounted as `/downloads`
inside the Aria2 container (`--aria2-container-dir`, then
`ARIA2_CONTAINER_DIR`, default `/downloads`).

## State and resume

State is stored in `<out>/state.json`. Each entry records the md5, title,
status, resulting file, source, size and md5 verification result.

Wishlist resolution uses separate files in `<out>`:

| File | Meaning |
| --- | --- |
| `resolved.json` | Search cache, keyed by title/author/ISBN/query/format/language. |
| `wishlist-resolved.csv` | Resolved entries; a valid manifest for `--csv`. |
| `wishlist-unresolved.csv` | Entries that need a better query (only when needed). |
| `search-debug.html` | Last unparsable search page, useful if the site markup changes. |

Statuses:

| Status | Meaning |
| --- | --- |
| `ok` | Downloaded and present. |
| `link` | Link extracted with `--links-only`; no file is expected. |
| `downloading` | Queued in Aria2; retried on the next run if still present. |
| `retry429` | HTTP 429 from the partner server; waiting for the automatic retry. Retried on the next run if still present. |
| `unavailable` | No source had the file; the note names the reason (for example “only Z-Library”). Skipped unless `--retry` is used. |
| `limit` | Download limit reached; retried on the next run. |
| `blocked` | Browser/DDoS-Guard check failed; run again after completing it. |
| `missing_libgen` | Not on Libgen.li; left for a later pass. |

## CloakBrowser profile and FlareSolverr

- CloakBrowser profile directory: `ANNA_CLOAK_PROFILE`, or the platform cache
  directory (`~/Library/Caches/anna-archive` on macOS,
  `%LOCALAPPDATA%\anna-archive` on Windows, `$XDG_CACHE_HOME/anna-archive` on
  Linux), subdirectory `cloak-profile`.
- With `--flaresolverr URL` the script uses the FlareSolverr service instead
  of starting CloakBrowser.

The helper writes progress to `<out>/cloak-progress.log` and prints it to
stderr as well.

## How downloads are validated

- Aria2 is configured with the expected md5 checksum.
- Curl downloads are hashed locally with md5 and retried on mismatch; a bad
  partial file is removed before the next attempt.
- `validate_file` rejects HTML error pages and format mismatches for
  `epub`, `pdf`, `djvu` and `azw3`.
- Output names are sanitized as `<author> - <title>.<ext>`; colliding names
  overwrite each other.

## Development checks

```bash
python3 -m py_compile download-anna-archive.py
node --check download-anna-cloak.mjs
python3 download-anna-archive.py --help
```

There is no test framework or build step. The script uses only the Python
standard library plus `curl`; Node.js, CloakBrowser, FlareSolverr and Aria2
are optional external tools.

## Files

| File | Purpose |
| --- | --- |
| `download-anna-archive.py` | Main downloader and CLI. |
| `download-anna-cloak.mjs` | CloakBrowser helper: resolves signed links or fetches search pages and writes JSON. |
| `README.md` | This document. |
| `LICENSE` | GNU General Public License v3.0 text. |
| `.gitignore` | Files excluded from version control. |

## License

Copyright (C) 2026 sphoneix22.

This project is released under the GNU General Public License v3.0 only
(`GPL-3.0-only`). See [LICENSE](LICENSE) for the full text.
