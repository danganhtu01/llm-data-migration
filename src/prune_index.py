#!/usr/bin/env python3
r"""
prune_index.py - reconcile a claude-indexing index with the live disk.

`claude-index --resume` adds/updates files but never removes ones you deleted
(pruning is its open TODO), so after a consolidation/cleanup the index still
lists deleted files as present. This prunes them from all three artifacts:
index.sqlite (files + fts), catalog.csv, and manifest.jsonl.

By default it prunes **whole folders that no longer exist** (fast: one dir check
per distinct directory) — which is exactly what happens when you delete game /
backup folders. Use --check-files for a slower, exact per-file existence check
(also catches individually-deleted files inside surviving folders).

    python prune_index.py                 # prune C:\index_out (dir-level), apply
    python prune_index.py --dry-run       # just report what would be pruned
    python prune_index.py --check-files   # exact per-file check (slower)

Standard library only. Re-run claude-index afterwards to fold in NEW files.
"""
from __future__ import annotations
import argparse, csv, json, os, sqlite3, sys, time


def default_index_dir():
    env = os.environ.get("CDM_INDEX_DIR")
    if env:
        return env
    sd = os.environ.get("SystemDrive")
    return os.path.join((sd + os.sep) if sd else os.path.expanduser("~"), "index_out")


def dir_of(path):
    p = path.replace("/", "\\")
    return p.rsplit("\\", 1)[0] if "\\" in p else p


def main(argv=None):
    ap = argparse.ArgumentParser(description="Prune index entries whose files no longer exist on disk.")
    ap.add_argument("--index", default=default_index_dir(), help="index dir (holds index.sqlite/catalog.csv)")
    ap.add_argument("--check-files", action="store_true",
                    help="exact per-file existence check (slower; default is per-folder)")
    ap.add_argument("--dry-run", action="store_true", help="report only; change nothing")
    args = ap.parse_args(argv)

    sqlite_path = os.path.join(args.index, "index.sqlite")
    csv_path = os.path.join(args.index, "catalog.csv")
    jsonl_path = os.path.join(args.index, "manifest.jsonl")
    if not os.path.isfile(sqlite_path):
        sys.exit(f"index.sqlite not found at {sqlite_path}")

    dir_alive = {}                     # dir -> bool (exists on disk)
    def dir_ok(d):
        v = dir_alive.get(d)
        if v is None:
            v = os.path.isdir(d); dir_alive[d] = v
        return v

    print(f"Scanning index {sqlite_path} against the live disk "
          f"({'per-file' if args.check_files else 'per-folder'} check)...", file=sys.stderr)
    db = sqlite3.connect(sqlite_path)
    t0 = time.time()
    dead_ids = []
    total = 0
    for fid, path, d in db.execute("SELECT id, path, dir FROM files"):
        total += 1
        alive = dir_ok(d or dir_of(path))
        if alive and args.check_files:
            alive = os.path.exists(path)
        if not alive:
            dead_ids.append(fid)
        if total % 200000 == 0:
            print(f"  ... checked {total:,}", file=sys.stderr)
    dead_dirs = sorted(d for d, ok in dir_alive.items() if not ok)
    print(f"\nIndex rows: {total:,}   gone: {len(dead_ids):,}   "
          f"surviving: {total - len(dead_ids):,}   ({time.time()-t0:.0f}s)", file=sys.stderr)
    print(f"Vanished folders: {len(dead_dirs):,}. Examples:", file=sys.stderr)
    for d in dead_dirs[:12]:
        print(f"   - {d}", file=sys.stderr)

    if args.dry_run:
        print("\n[dry-run] nothing changed.", file=sys.stderr)
        db.close()
        return
    if not dead_ids:
        print("Index already matches disk — nothing to prune.", file=sys.stderr)
        db.close()
        return

    # 1) SQLite: delete fts + files rows in batches
    print("\nPruning index.sqlite ...", file=sys.stderr)
    CH = 500
    for i in range(0, len(dead_ids), CH):
        chunk = dead_ids[i:i + CH]
        qs = ",".join("?" * len(chunk))
        db.execute(f"DELETE FROM fts WHERE rowid IN ({qs})", chunk)
        db.execute(f"DELETE FROM files WHERE id IN ({qs})", chunk)
        if i % 50000 == 0:
            db.commit()
            print(f"  ... deleted {i:,}/{len(dead_ids):,}", file=sys.stderr)
    db.commit()
    db.close()

    # 2) catalog.csv: rewrite, keeping rows whose folder still exists
    def keep_path(p):
        ok = dir_ok(dir_of(p))
        return ok and (not args.check_files or os.path.exists(p))

    if os.path.isfile(csv_path):
        print("Pruning catalog.csv ...", file=sys.stderr)
        tmp = csv_path + ".tmp"
        kept = dropped = 0
        csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as fin, \
                open(tmp, "w", encoding="utf-8-sig", newline="") as fout:
            r = csv.reader(fin); w = csv.writer(fout)
            hdr = next(r, None)
            if hdr:
                w.writerow(hdr)
            for row in r:
                if row and keep_path(row[0]):
                    w.writerow(row); kept += 1
                else:
                    dropped += 1
        os.replace(tmp, csv_path)
        print(f"  catalog.csv: kept {kept:,}, dropped {dropped:,}", file=sys.stderr)

    # 3) manifest.jsonl: rewrite, keeping surviving entries
    if os.path.isfile(jsonl_path):
        print("Pruning manifest.jsonl ...", file=sys.stderr)
        tmp = jsonl_path + ".tmp"
        kept = dropped = 0
        with open(jsonl_path, "r", encoding="utf-8") as fin, \
                open(tmp, "w", encoding="utf-8") as fout:
            for line in fin:
                line2 = line.strip()
                if not line2:
                    continue
                try:
                    obj = json.loads(line2)
                    p = obj.get("path", "")
                    d = obj.get("dir") or dir_of(p)
                    ok = dir_ok(d) and (not args.check_files or os.path.exists(p))
                except Exception:
                    ok = True            # keep unparseable lines rather than lose data
                if ok:
                    fout.write(line if line.endswith("\n") else line + "\n"); kept += 1
                else:
                    dropped += 1
        os.replace(tmp, jsonl_path)
        print(f"  manifest.jsonl: kept {kept:,}, dropped {dropped:,}", file=sys.stderr)

    print(f"\nDone. Pruned {len(dead_ids):,} stale entries across {len(dead_dirs):,} vanished folders.",
          file=sys.stderr)
    print("Note: index.sqlite keeps its size until VACUUM; run `claude-index analyze`/`--resume` next.",
          file=sys.stderr)


if __name__ == "__main__":
    main()
