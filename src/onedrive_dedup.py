#!/usr/bin/env python3
r"""
onedrive_dedup.py - find local-drive files that are duplicated or superseded by
OneDrive, so you can consolidate to OneDrive (X:) and drop the stale local copies.

OneDrive's Files-On-Demand content is usually *online-only*, so it isn't in the
claude-indexing catalog. This walks OneDrive's **metadata only** (size + modified
time via os.stat — no download / no hydration), then compares it against a local
drive (read from the index) to classify every local file:

  * identical    - same name+size exists in OneDrive            -> redundant copy
  * older        - same name exists in OneDrive, NEWER there    -> superseded by OneDrive
  * newer-local  - same name in OneDrive, but the LOCAL is newer -> push local -> OneDrive
  * local-only   - not in OneDrive                              -> unique; keep on the drive

Results are grouped by local top-folder, with a recommendation, plus a manifest of
local files that are safe to delete once the OneDrive copy is confirmed.

    python onedrive_dedup.py --drive E:                 # E: vs %OneDrive%
    python onedrive_dedup.py --onedrive X:\OneDrive --drive E: --min-kb 8

Standard library only. Suggests only - deletes nothing.
"""
from __future__ import annotations
import argparse, os, sqlite3, sys, time
from collections import defaultdict

GENERIC = {"thumbs.db", "desktop.ini", ".ds_store", ".localized", "icon\r", "albumart.ini"}
DEVBK = ("backed up", "backup", "only copy", "dell inspiron", "xps15 ext", "ext backed",
         "image", "ghost", "clone")


def default_index_dir():
    env = os.environ.get("CDM_INDEX_DIR")
    if env:
        return env
    sd = os.environ.get("SystemDrive")
    return os.path.join((sd + os.sep) if sd else os.path.expanduser("~"), "index_out")


def hs(b):
    b = float(b or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or u == "TB":
            return f"{b:.1f} {u}"
        b /= 1024


def walk_onedrive(root):
    ns = set()          # (name_lower, size)
    name_mt = {}        # name_lower -> newest mtime in OneDrive
    n = 0
    tot = 0
    for dirpath, dirs, files in os.walk(root):
        for f in files:
            try:
                st = os.stat(os.path.join(dirpath, f))   # metadata only; no content read
            except OSError:
                continue
            nl = f.lower()
            sz = st.st_size
            mt = st.st_mtime
            ns.add((nl, sz))
            if mt > name_mt.get(nl, 0):
                name_mt[nl] = mt
            n += 1
            tot += sz
    return ns, name_mt, n, tot


def topfolder(path):
    parts = path.split("\\")
    if len(parts) >= 3:
        return parts[0] + "\\" + parts[1]
    return path


def is_devbackup(label):
    t = label.lower()
    return any(w in t for w in DEVBK)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Find local files duplicated/superseded by OneDrive.")
    ap.add_argument("--onedrive", default=os.environ.get("OneDrive") or r"X:\OneDrive")
    ap.add_argument("--index", default=default_index_dir())
    ap.add_argument("--drive", default="E:", help="local drive to compare (default E:)")
    ap.add_argument("--min-kb", type=float, default=8.0, help="ignore files smaller than this")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "report"))
    args = ap.parse_args(argv)

    sqlite_path = os.path.join(args.index, "index.sqlite")
    if not os.path.isfile(sqlite_path):
        sys.exit(f"index.sqlite not found at {sqlite_path}")
    if not os.path.isdir(args.onedrive):
        sys.exit(f"OneDrive folder not found: {args.onedrive}")
    drive = args.drive.upper().rstrip(":") + ":"
    minb = args.min_kb * 1024

    print(f"Walking OneDrive metadata at {args.onedrive} (no download)...", file=sys.stderr)
    t0 = time.time()
    ns, name_mt, odn, odtot = walk_onedrive(args.onedrive)
    print(f"  OneDrive: {odn:,} files, {hs(odtot)}  ({time.time()-t0:.0f}s)", file=sys.stderr)

    db = sqlite3.connect("file:%s?mode=ro" % sqlite_path.replace('\\', '/'), uri=True)
    agg = defaultdict(lambda: {"tot": 0, "c": 0, "ident": 0, "older": 0, "newer": 0, "only": 0})
    redundant = []     # (size, path) identical or older -> safe to drop after consolidating to OneDrive
    for path, name, size, mtime in db.execute(
            "SELECT path, name, size, mtime FROM files WHERE drive=?", (drive,)):
        nl = (name or "").lower()
        if nl in GENERIC or (size or 0) < minb:
            continue
        a = agg[topfolder(path)]
        a["tot"] += size; a["c"] += 1
        mtime = mtime or 0
        if (nl, size) in ns:
            a["ident"] += size; redundant.append((size, path, "identical"))
        elif nl in name_mt:
            if name_mt[nl] > mtime + 120:
                a["older"] += size; redundant.append((size, path, "older"))
            elif mtime > name_mt[nl] + 120:
                a["newer"] += size
            else:
                a["ident"] += size; redundant.append((size, path, "same"))
        else:
            a["only"] += size
    db.close()

    rows = sorted(agg.items(), key=lambda kv: kv[1]["tot"], reverse=True)

    def rec(label, a):
        if is_devbackup(label):
            return "DEVICE BACKUP -> move to S: (per policy); not a doc-consolidation target"
        dup = a["ident"] + a["older"]
        if a["tot"] <= 0:
            return "-"
        if dup / a["tot"] >= 0.6:
            return "CONSOLIDATE TO X: -> OneDrive already has this (newer/identical); delete the E copy after verifying"
        if a["only"] / a["tot"] >= 0.6:
            return "KEEP ON E: -> mostly unique (not in OneDrive)"
        if a["newer"] / a["tot"] >= 0.4:
            return "PUSH TO X: -> E has newer versions; upload to OneDrive, then drop from E"
        return "MIXED -> review (some in OneDrive, some unique)"

    print(f"\n{drive} top folders vs OneDrive  (ident=exact dupe, OneDrive-newer, E-newer, E-only):\n")
    print(f"{'total':>9}  {'inOD':>6} {'ODnew':>6} {'Enew':>6} {'Eonly':>6}  folder / recommendation")
    grand = {"tot": 0, "ident": 0, "older": 0, "newer": 0, "only": 0}
    for label, a in rows[:30]:
        for k in grand:
            grand[k] += a[k]
        pc = lambda x: f"{100*x/a['tot']:.0f}%" if a["tot"] else "-"
        print(f"{hs(a['tot']):>9}  {pc(a['ident']):>6} {pc(a['older']):>6} {pc(a['newer']):>6} {pc(a['only']):>6}  {label}")
        print(f"{'':>9}  -> {rec(label, a)}")

    redundant.sort(reverse=True)
    red_tot = sum(s for s, _, _ in redundant)
    os.makedirs(args.out, exist_ok=True)
    man = os.path.join(args.out, f"onedrive-redundant-{drive[0]}.txt")
    with open(man, "w", encoding="utf-8") as f:
        f.write(f"{drive} files that are IDENTICAL or OLDER than their OneDrive copy "
                f"(safe to delete once you confirm OneDrive has them). Total {hs(red_tot)}.\n")
        f.write("Generated by claude-data-migration/onedrive_dedup.py. Deletes nothing.\n\n")
        for s, p, why in redundant:
            f.write(f"{hs(s):>10}  {why:9}  {p}\n")

    print(f"\nSUMMARY ({drive}):  in-OneDrive(identical) {hs(grand['ident'])}  +  "
          f"OneDrive-newer {hs(grand['older'])}  =  {hs(grand['ident']+grand['older'])} redundant on {drive}")
    print(f"  E-newer (push to OneDrive): {hs(grand['newer'])}   ·   {drive}-only (keep): {hs(grand['only'])}")
    print(f"  redundant-file manifest -> {man}")


if __name__ == "__main__":
    main()
