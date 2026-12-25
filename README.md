# llm-data-migration

> **Stopped: no work on the code since 1 June 2026.** It is kept for its history and has no successor.

Turns a [`claude-indexing`](https://github.com/danganhtu01/claude-indexing) catalog
into a **per-drive file-system map and statistics report** — the inventory step
before any drive consolidation / data migration. It answers, for every drive:
*how many files, how big, what types, in what language, modified when, and what
they're about* — and draws a collapsible **folder tree** annotated with file
counts and sizes.

It does **not** re-scan your disks. It reads the flat `catalog.csv` that
`claude-indexing` already produced (one row per file) in a single streaming pass,
so a full multi-terabyte estate reports in a few seconds.

A bundled local **search server** adds a **Search** tab: full-text search over the
`claude-indexing` index, with every folder that contains the terms drawn as a
navigable tree (see [Search](#search)).

## What the report contains

A single self-contained `drive-report.html` (no external assets, opens offline) with:

- **All-drives summary** — drive count, file count, total size, language mix, type mix.
- **Per drive:**
  - headline tiles — files, total size, folders, distinct file types, and
    **min / mean / median / 90th-percentile / max** file size;
  - **file types by category** (document, spreadsheet, pdf, image, email, video,
    audio, code, data, archive, …) by both count and size;
  - **"What's on this drive"** — the top-level folders with size, file count and
    dominant content category (the *regarding-what* view);
  - **top extensions**, **language mix** (English / Vietnamese / mixed), and the
    **extraction method** the indexer used per file;
  - a **files-by-year-modified** histogram;
  - the **largest files**;
  - a **collapsible file-system tree** (folders to a configurable depth, each
    annotated with files · size · % of drive), with expand/collapse-all and a
    live folder filter.
- A machine-readable `summary.json` and a plain-text **`drive-tree.txt`** (a
  readable, pasteable/diff-able ASCII tree per drive) alongside it.

The report is **tabbed**: **🗺 Drive Map** (everything above — fully self-contained,
works offline by just opening the file) and **🔎 Search** (interactive; needs the
local search server — see [Search](#search)).

The category/extension taxonomy is kept identical to `claude-indexing`'s
`extract.py`, so these numbers reconcile with that tool's own `analysis.md`.

## Requirements

Python **3.9+** — standard library only. No `pip install`, no pandas/numpy.

**Machine-independent:** nothing is hardcoded to one machine. The index location
resolves from `$CDM_INDEX_DIR`, else `%SystemDrive%\index_out` (Windows), else
`~/index_out`; override per run with `--catalog` / `--index`. The `.ps1` wrappers
resolve the repo from their own location.

## Quick start

```powershell
# Windows — uses %SystemDrive%\index_out\catalog.csv by default
.\run.ps1

# or call the script directly
python src\drive_report.py
```

```bash
# any OS
python src/drive_report.py --catalog /path/to/catalog.csv --out report
```

Open `report/drive-report.html` in any browser.

## Search

The **Search** tab runs live full-text search over the **names, paths and
extracted/OCR'd content** of every indexed file, using the `claude-indexing`
**SQLite FTS5** index (`index.sqlite`). Because that database is multi-GB, search
needs a tiny bundled local server (stdlib only) — the static HTML can't query it
alone:

```powershell
.\serve.ps1                      # serves the report + search API; prints a URL
# or: python src\search_server.py --index <dir> --port 8787
```

Open the printed `http://127.0.0.1:8787/`, click **Search**, type a query, and the
matches are drawn as a **folder tree of every folder that contains the terms**.
Expand a folder and click **files** to list its matching files (with content
snippets and a copy-path button for Explorer). The **Drive Map** tab keeps working
offline without the server.

**Query syntax** (also documented in the tab):

| Type | Finds |
|---|---|
| `wind tunnel` | both words — AND (also `wind & tunnel`, `wind + tunnel`, `wind AND tunnel`) |
| `aerodium \| ifly` | either — OR (also `aerodium OR ifly`) |
| `tunnel -steam` | `tunnel` but not `steam` (also `tunnel NOT steam`) |
| `"vertical wind tunnel"` | the exact phrase |
| `aerodi*` | prefix / starts-with |
| `*` or empty | everything (busiest folders; full tree on the Drive Map tab) |

Searches are always **case-insensitive** and **accent-insensitive**
(`ngan hang` matches `ngân hàng`); **word stems** are matched via the index, so
`launder` also finds `laundering` / `laundered`.

## Consolidate

`consolidate.py` reads the catalog and suggests how to **consolidate folders that
are scattered across drives** onto a single home, judging each topic by its
last-modified recency:

```powershell
python src\consolidate.py --main X --archive S
#   --active-months 12   --stale-months 36   --min-mb 200   --asof YYYY-MM-DD
```

It writes `report\consolidation-plan.md`:

- **reinstallable games/launchers** are listed separately — keep the copy you play
  on the main drive, delete old copies elsewhere;
- **topics that live on >1 drive** get one suggested home — **active → main drive**,
  **stale → archive drive** — with redundant/`[backup]` copies flagged for deletion;
- big **stale** folders to archive, and big **active** folders to pull onto the main drive.

Recency uses **last-modified** (the index has no access time), and recommendations
are judged by the *largest* copy of each topic. **Suggestions only — it never moves
or deletes anything.**

`game_cleanup.py` goes deeper on games — it separates **re-downloadable** install
data (Steam `steamapps\common`, Riot, Star Citizen, Epic, …) from things that do
**not** re-download: local **saves/progress** (`My Games`, `Saved Games`, `*.sav`)
and gameplay **recordings** (Overwolf / Outplayed clips). Writes
`report\safe-to-delete-games.txt` (redundant copies + current installs) and
`report\game-progress-REVIEW.txt` (back these up first):

```powershell
python src\game_cleanup.py --main X
```

## Reconcile the index after you delete/move things

`claude-indexing --resume` only *adds/updates* files — it never removes ones you
deleted. After acting on a plan, **`prune_index.py`** reconciles the index to the
live disk: it drops entries whose folders no longer exist and rewrites
`index.sqlite` + `catalog.csv` + `manifest.jsonl`, so the report reflects reality.

```powershell
python src\prune_index.py --dry-run     # preview what would be pruned
python src\prune_index.py               # apply (per-folder check; fast)
python src\prune_index.py --check-files # exact per-file check (slower)
```

Then re-run `claude-index analyze` / `index … --resume` to fold in new files and
re-generate this project's reports.

## Options

| Flag | Default | Meaning |
|---|---|---|
| `--catalog` | `$CDM_INDEX_DIR` / `%SystemDrive%\index_out\catalog.csv` | the `claude-indexing` catalog to read |
| `--out` | `<repo>/report` | output directory for the HTML + JSON |
| `--tree-depth` | `4` | folder levels shown below each drive root |
| `--top-children` | `20` | max sub-folders per folder (by size); the rest roll up |
| `--max-nodes` | `2500` | tree-node budget per drive (keeps the HTML light) |
| `--top-ext` | `20` | extensions listed per drive |
| `--top-largest` | `20` | largest files listed per drive |
| `--no-dedup` | off | keep duplicate paths (a `--resume` index run can append repeats) |
| `--limit N` | all | read only the first N rows (quick test) |

> The catalog is append-only, so an interrupted/resumed index run can leave a few
> duplicate rows. By default they are de-duplicated by path so counts are exact;
> the report footnotes how many were removed.

## How it fits the workflow

```
disks ──(claude-indexing: index-all-drives.ps1)──> %SystemDrive%\index_out\
                                                       ├─ catalog.csv ─┐
                                                       └─ index.sqlite │
                                  (llm-data-migration)              ▼
   drive_report.py  ─→  report\{drive-report.html, summary.json, drive-tree.txt}   (Drive Map tab)
   search_server.py ─→  serves the report + /api/search over index.sqlite          (Search tab)
```

## Repo layout

```
src/drive_report.py    report generator (stdlib-only, streaming, self-contained HTML w/ tabs)
src/search_server.py   local search backend: serves the report + FTS5 /api/search,/api/files
src/consolidate.py     consolidation planner: suggests cross-drive topic moves (archive vs main)
src/game_cleanup.py    games: separate re-downloadable installs from local saves/recordings
src/prune_index.py     reconcile the index to disk after deletes/moves (prune vanished entries)
src/onedrive_dedup.py  find local files duplicated/superseded by OneDrive (consolidate to X)
run.ps1                generate the report (path-independent wrapper)
serve.ps1              start the search server (path-independent wrapper)
report/                generated output (git-ignored; regenerate any time)
  drive-report.html      interactive report — Drive Map + Search tabs
  summary.json           machine-readable per-drive summary
  drive-tree.txt         plain-text ASCII tree per drive
  consolidation-plan.md  suggested folder moves across drives
```

## License

MIT.
