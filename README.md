# claude-data-migration

Turns a [`claude-indexing`](https://github.com/danganhtu01/claude-indexing) catalog
into a **per-drive file-system map and statistics report** — the inventory step
before any drive consolidation / data migration. It answers, for every drive:
*how many files, how big, what types, in what language, modified when, and what
they're about* — and draws a collapsible **folder tree** annotated with file
counts and sizes.

It does **not** re-scan your disks. It reads the flat `catalog.csv` that
`claude-indexing` already produced (one row per file) in a single streaming pass,
so a full multi-terabyte estate reports in a few seconds.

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

The category/extension taxonomy is kept identical to `claude-indexing`'s
`extract.py`, so these numbers reconcile with that tool's own `analysis.md`.

## Requirements

Python **3.9+** — standard library only. No `pip install`, no pandas/numpy.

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

## Options

| Flag | Default | Meaning |
|---|---|---|
| `--catalog` | `%SystemDrive%\index_out\catalog.csv` | the `claude-indexing` catalog to read |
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
disks ──(claude-indexing: index-all-drives.ps1)──> C:\index_out\catalog.csv
                                                          │
                                  (claude-data-migration) ▼
                                              report\drive-report.html  +  summary.json
```

## Repo layout

```
src/drive_report.py   the whole tool (stdlib-only, streaming, self-contained HTML)
run.ps1               Windows convenience wrapper (path-independent)
report/               generated output (git-ignored; regenerate any time)
  drive-report.html     interactive report (per-drive trees + stats)
  summary.json          machine-readable per-drive summary
  drive-tree.txt        plain-text ASCII tree per drive
```

## License

MIT.
