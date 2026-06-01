#!/usr/bin/env python3
r"""
consolidate.py - drive-consolidation planner for claude-data-migration.

Uses the claude-indexing catalog (catalog.csv) to suggest how to consolidate
folders that are scattered across drives:

  * finds **topics** (distinctive folder names) that live on more than one drive,
    with each drive's size, file count and *last-modified* date;
  * classifies every big folder by recency (the index's modified-time is the
    "have you used it lately" proxy - the catalog has no access time):
      - **active**  (modified within --active-months)  -> suggest the MAIN drive (X by default)
      - **stale**   (untouched for >= --stale-months)   -> suggest the ARCHIVE drive
  * flags redundant **backup** copies (folders living inside a Backup/"only copy"
    path) so you keep one and drop the rest.

It only *suggests* - it never moves or deletes anything. Output: a Markdown plan.

    python consolidate.py                      # main=X archive=S (defaults), $CDM_INDEX_DIR catalog
    python consolidate.py --main X --archive S --active-months 12 --stale-months 36

Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict

# --- machine-independent catalog resolution (same rule as the rest of the project) ---
def default_index_dir() -> str:
    env = os.environ.get("CDM_INDEX_DIR")
    if env:
        return env
    sysdrive = os.environ.get("SystemDrive")
    if sysdrive:
        return os.path.join(sysdrive + os.sep, "index_out")
    return os.path.join(os.path.expanduser("~"), "index_out")


# --- name normalisation / topic extraction ---------------------------------
def fold(s: str) -> str:
    s = s.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


_YEAR = re.compile(r"\b(19|20)\d{2}\b")
_DATE = re.compile(r"\d{1,2}[-_.]\d{1,2}[-_.]\d{2,4}")
_VER = re.compile(r"\bv?\d+(?:\.\d+)+\b")
_LEADNUM = re.compile(r"^\s*\d+\s+")


def norm(s: str) -> str:
    s = fold(s).lower()
    s = _YEAR.sub(" ", s)
    s = _DATE.sub(" ", s)
    s = _VER.sub(" ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = _LEADNUM.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


# folder segments that are containers, not topics
WRAP = {
    "users", "danga", "dang anh tu", "tu", "public", "default", "default user", "all users",
    "appdata", "roaming", "local", "locallow", "program files", "program files x86",
    "programdata", "windows", "winsxs", "recycle bin", "system volume information",
    "msocache", "recovery", "intel", "perflogs", "nvidia", "amd", "drivers",
    "onedrive", "seagate", "os", "sap xep", "steam", "steamapps", "common", "steamlibrary",
    "program", "programs", "new xps", "documents and settings", "config msi",
}
BACKUP = re.compile(r"\bback\s?ups?\b|backed\s?up|\bonly copy\b|\bmigrated\b|\bclone of\b", re.I)

# system/app-data paths and game installs: counted in drive totals but excluded from
# the personal/work topic analysis (you don't "consolidate" AppData or reinstallable games).
SYSTEM_SEG = {"appdata", "program files", "program files x86", "programdata", "windows",
              "winsxs", "recycle bin", "system volume information", "msocache", "recovery",
              "perflogs", "windows old", "config.msi", "installer", "packages", "windowsapps"}
GAME_SEG = {"steamlibrary", "steamapps", "riot games", "roberts space industries", "epic games",
            "origin games", "ea games", "ubisoft", "battle net", "gog galaxy", "rockstar games",
            "overwolf", "overwolf video", "outplayed", "blizzard", "wargaming net", "valorant",
            "league of legends"}
# generic names that are not useful "topics"
GENERIC = {
    "", "data", "content", "contents", "images", "image", "img", "cache", "cache2", "temp",
    "tmp", "misc", "new folder", "documents", "document", "pictures", "picture", "music",
    "videos", "video", "downloads", "desktop", "bin", "obj", "node modules", "src", "lib",
    "libs", "assets", "resources", "locales", "logs", "log", "config", "configs", "backup",
    "backups", "files", "file", "folder", "stuff", "other", "others", "test", "tests",
    "build", "dist", "output", "screenshots", "saved", "save", "profiles", "webcache",
    "shadercache", "paks", "content paks", "textures", "sound", "sounds", "fonts", "icons",
    "scripts", "plugins", "plugin", "mods", "maps", "levels", "shared", "global", "system",
    "system32", "x64", "x86", "win64", "win32", "release", "debug", "cache storage",
}


def is_wrapper(seg: str) -> bool:
    n = norm(seg)
    if n in WRAP:
        return True
    if BACKUP.search(seg):
        return True
    nn = n.replace(" ", "")
    if nn.isdigit():
        return True
    if re.fullmatch(r"[0-9a-f]{12,}", nn):     # guid / hash
        return True
    return False


def distinctive(nk: str) -> bool:
    return bool(nk) and len(nk) >= 3 and nk not in GENERIC and not nk.replace(" ", "").isdigit()


# --- recency ----------------------------------------------------------------
def clamp_ts(ts: float, asof_epoch: float):
    if not ts:
        return None
    if ts < 631152000 or ts > asof_epoch + 400 * 86400:   # <1990 or >asof+~13mo
        return None
    return ts


def hsize(b: float) -> str:
    b = float(b)
    for u in ("B", "KB", "MB", "GB", "TB", "PB"):
        if b < 1024 or u == "PB":
            return f"{b:.1f} {u}"
        b /= 1024
    return f"{b:.1f} PB"


def ymd(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m") if ts else "—"


# --- per (key,drive) accumulator -------------------------------------------
def newcell():
    return {"b": 0, "c": 0, "mt": None, "bk": False, "sample": ""}


def upd(cell, size, ts, in_bk, path):
    cell["b"] += size
    cell["c"] += 1
    if ts and (cell["mt"] is None or ts > cell["mt"]):
        cell["mt"] = ts
    if in_bk:
        cell["bk"] = True
    if not cell["sample"]:
        cell["sample"] = path


def main(argv=None):
    ap = argparse.ArgumentParser(description="Suggest how to consolidate scattered folders across drives.")
    ap.add_argument("--catalog", default=os.path.join(default_index_dir(), "catalog.csv"))
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "report", "consolidation-plan.md"))
    ap.add_argument("--main", default="X", help="main / active-work drive letter (default X)")
    ap.add_argument("--archive", default="S", help="archive / cold-storage drive letter (default S)")
    ap.add_argument("--active-months", type=int, default=12, help="modified within N months = active")
    ap.add_argument("--stale-months", type=int, default=36, help="untouched for >= N months = stale")
    ap.add_argument("--min-mb", type=float, default=200.0, help="ignore topics/areas smaller than this")
    ap.add_argument("--asof", default="", help="reference 'now' YYYY-MM-DD (default: today)")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    if not os.path.isfile(args.catalog):
        sys.exit(f"catalog not found: {args.catalog} (build it with claude-indexing or pass --catalog)")
    asof = dt.datetime.strptime(args.asof, "%Y-%m-%d") if args.asof else dt.datetime.now()
    asof_epoch = asof.timestamp()
    active_cut = asof_epoch - args.active_months * 30.44 * 86400
    stale_cut = asof_epoch - args.stale_months * 30.44 * 86400
    MAIN = args.main.strip().upper().rstrip(":") + ":"
    ARCH = args.archive.strip().upper().rstrip(":") + ":"
    min_b = args.min_mb * 1024 * 1024

    # aggregations
    area = defaultdict(newcell)          # (drive, area_name) -> cell   (first non-wrapper seg per file)
    area_repr = {}                       # (drive, normkey) -> original area name ; area keyed by (drive, normkey)
    seg = defaultdict(newcell)           # (normkey, drive) -> cell     (every distinctive segment)
    seg_repr = defaultdict(Counter)      # normkey -> Counter(original names)
    drive_tot = defaultdict(lambda: {"b": 0, "c": 0, "act": 0, "stale": 0, "mid": 0, "unk": 0, "mt": None})
    games_tot = defaultdict(lambda: {"b": 0, "c": 0, "act": 0, "stale": 0, "mt": None})

    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    seen = set()
    with open(args.catalog, encoding="utf-8", newline="") as fh:
        r = csv.reader(fh)
        next(r, None)
        for i, row in enumerate(r):
            if args.limit and i >= args.limit:
                break
            if len(row) < 8:
                continue
            path = row[0]
            if path in seen:
                continue
            seen.add(path)
            try:
                size = int(row[3]) if row[3] else 0
            except ValueError:
                size = 0
            ts = clamp_ts(float(row[4]) if row[4] else 0.0, asof_epoch)
            p = path.replace("/", "\\")
            parts = p.split("\\")
            if len(parts) < 2:
                continue
            drive = parts[0].upper()
            dirs = parts[1:-1]

            dt_tot = drive_tot[drive]
            dt_tot["b"] += size
            dt_tot["c"] += 1
            if ts and (dt_tot["mt"] is None or ts > dt_tot["mt"]):
                dt_tot["mt"] = ts
            if ts is None:
                dt_tot["unk"] += size
            elif ts >= active_cut:
                dt_tot["act"] += size
            elif ts < stale_cut:
                dt_tot["stale"] += size
            else:
                dt_tot["mid"] += size

            segn = [norm(s) for s in dirs]
            if any(s in GAME_SEG for s in segn):          # reinstallable games -> own bucket
                g = games_tot[drive]; g["b"] += size; g["c"] += 1
                if ts and (g["mt"] is None or ts > g["mt"]): g["mt"] = ts
                if ts and ts >= active_cut: g["act"] += size
                elif ts and ts < stale_cut: g["stale"] += size
                continue
            if any(s in SYSTEM_SEG for s in segn):         # AppData / Program Files / Windows -> ignore
                continue

            # first non-wrapper segment = the "area"; note if it sits inside a backup
            passed_bk = False
            area_name = None
            distinct_segs = []
            for s in dirs:
                w = is_wrapper(s)
                if not w:
                    nk = norm(s)
                    if area_name is None:
                        area_name = s
                    if distinctive(nk) and len(distinct_segs) < 5:
                        distinct_segs.append((nk, s))
                elif BACKUP.search(s):
                    passed_bk = True
            if area_name is not None:
                ak = (drive, norm(area_name))
                upd(area[ak], size, ts, passed_bk, path)
                area_repr.setdefault(ak, area_name)
            for nk, orig in distinct_segs:
                upd(seg[(nk, drive)], size, ts, passed_bk, path)
                seg_repr[nk][orig] += 1
            if (i + 1) % 200000 == 0:
                print(f"  ... {i+1:,} rows", file=sys.stderr)

    # ---- assemble cross-drive topics (a distinctive seg on >= 2 drives) ----
    topics = defaultdict(dict)           # normkey -> {drive: cell}
    for (nk, drive), cell in seg.items():
        topics[nk][drive] = cell
    cross = []
    for nk, bydrive in topics.items():
        if len(bydrive) < 2:
            continue
        tot = sum(c["b"] for c in bydrive.values())
        if tot < min_b:
            continue
        mt = max((c["mt"] for c in bydrive.values() if c["mt"]), default=None)
        cross.append((tot, nk, mt, bydrive))
    cross.sort(reverse=True, key=lambda x: x[0])

    # de-duplicate near-identical parent/child topics by name containment (keep the biggest)
    kept = []
    seen_names = []
    for tot, nk, mt, bydrive in cross:
        if any((nk in k or k in nk) and abs(len(nk) - len(k)) <= 3 for k in seen_names):
            continue
        seen_names.append(nk)
        kept.append((tot, nk, mt, bydrive))

    def action(bydrive):
        here = sorted(bydrive)
        primary = max(bydrive, key=lambda d: bydrive[d]["b"])    # judge by the copy that holds the data
        mt = bydrive[primary]["mt"]
        if mt is None:
            return "REVIEW — no reliable date on the main copy."
        if mt >= active_cut:
            target, label = MAIN, "active → keep on"
        elif mt < stale_cut:
            target, label = ARCH, "stale → archive on"
        else:
            return f"REVIEW — main copy modified {ymd(mt)} (between active & stale); decide {MAIN} vs {ARCH}."
        if target in here:
            others = [d for d in here if d != target]
            tail = f"; delete the redundant copies on {', '.join(others)}" if others else ""
            return f"{label} **{target}** (already there){tail}."
        return f"{label} **{target}** — move the {primary} copy there, then delete the rest."

    # ---- areas: big single-drive ones that look misplaced -------------------
    area_rows = []
    for (drive, nk), cell in area.items():
        area_rows.append((cell["b"], drive, area_repr[(drive, nk)], cell))
    area_rows.sort(reverse=True, key=lambda x: x[0])
    stale_misplaced = [a for a in area_rows
                       if a[0] >= min_b and a[3]["mt"] and a[3]["mt"] < stale_cut and a[1] != ARCH][:25]
    active_misplaced = [a for a in area_rows
                        if a[0] >= min_b and a[3]["mt"] and a[3]["mt"] >= active_cut and a[1] != MAIN][:25]

    # ---- write the plan -----------------------------------------------------
    L = []
    L.append(f"# Drive consolidation plan")
    L.append(f"*Generated {asof.strftime('%Y-%m-%d')} from `{args.catalog}`. "
             f"Main (active) drive = **{MAIN}**, archive (cold) drive = **{ARCH}**. "
             f"Active = modified within **{args.active_months} months**; "
             f"stale = untouched for **{args.stale_months}+ months**. "
             f"Recency uses the index's **last-modified** time (no access time is recorded). "
             f"Only folders >= **{args.min_mb:.0f} MB** are shown. "
             f"**Suggestions only — verify before moving/deleting; never delete the only copy.***")
    L.append("")

    L.append("## Drives at a glance")
    L.append("| Drive | Files | Size | Last modified | Active | Stale | Notes |")
    L.append("|---|--:|--:|:--:|--:|--:|---|")
    for d in sorted(drive_tot, key=lambda x: drive_tot[x]["b"], reverse=True):
        t = drive_tot[d]
        ap_ = 100 * t["act"] / t["b"] if t["b"] else 0
        sp = 100 * t["stale"] / t["b"] if t["b"] else 0
        note = ("MAIN (active)" if d == MAIN else "ARCHIVE (cold)" if d == ARCH else "")
        L.append(f"| {d} | {t['c']:,} | {hsize(t['b'])} | {ymd(t['mt'])} | {ap_:.0f}% | {sp:.0f}% | {note} |")
    L.append("")

    g_total = sum(g["b"] for g in games_tot.values())
    if g_total:
        L.append("## Reinstallable games & launchers (handle separately)")
        L.append(f"*Games re-download for free, so don't migrate them — keep the copy you actually play on "
                 f"**{MAIN}** and delete old copies elsewhere to reclaim space. ~{hsize(g_total)} of games "
                 f"is indexed across the drives:*")
        L.append("")
        L.append("| Drive | Games size | Last updated | Suggestion |")
        L.append("|---|--:|:--:|---|")
        for d in sorted(games_tot, key=lambda x: games_tot[x]["b"], reverse=True):
            g = games_tot[d]
            if g["b"] < min_b:
                continue
            sug = f"keep on {MAIN} (where you play)" if d == MAIN else f"old copy — **delete to reclaim {hsize(g['b'])}**"
            L.append(f"| {d} | {hsize(g['b'])} | {ymd(g['mt'])} | {sug} |")
        L.append("")

    L.append("## A. Topics that live on more than one drive — pick ONE home")
    L.append(f"*{len(kept)} topics span >=2 drives. Each row: where it lives now, then the suggested target. "
             f"`[backup]` = that copy sits inside a Backup/'only copy' path (a redundant archival copy).*")
    L.append("")
    for tot, nk, mt, bydrive in kept[:30]:
        name = seg_repr[nk].most_common(1)[0][0]
        where = []
        for d in sorted(bydrive, key=lambda x: bydrive[x]["b"], reverse=True):
            c = bydrive[d]
            where.append(f"{d} {hsize(c['b'])} ({c['c']:,} files, mod {ymd(c['mt'])})"
                         + (" `[backup]`" if c["bk"] else ""))
        L.append(f"- **{name}** — total {hsize(tot)} across {len(bydrive)} drives:  "
                 + "  ·  ".join(where))
        L.append(f"  → {action(bydrive)}")
    L.append("")

    L.append(f"## B. Big STALE folders not on the archive ({ARCH}) — suggest archiving")
    L.append("| Folder (area) | Drive | Size | Last modified |")
    L.append("|---|:--:|--:|:--:|")
    for b, d, name, cell in stale_misplaced:
        L.append(f"| {name}{' `[backup]`' if cell['bk'] else ''} | {d} | {hsize(b)} | {ymd(cell['mt'])} |")
    L.append("")

    L.append(f"## C. Big ACTIVE folders not on the main drive ({MAIN}) — suggest moving to {MAIN}")
    L.append("| Folder (area) | Drive | Size | Last modified |")
    L.append("|---|:--:|--:|:--:|")
    for b, d, name, cell in active_misplaced:
        L.append(f"| {name}{' `[backup]`' if cell['bk'] else ''} | {d} | {hsize(b)} | {ymd(cell['mt'])} |")
    L.append("")

    L.append("## Caveats")
    L.append("- **Recency = last-modified** from the index (no access-time is captured); a file you only "
             "*read* often still looks old. Treat stale/active as a strong hint, not gospel.")
    L.append("- **Free space** per drive is unknown to the index — confirm the target has room before moving.")
    L.append("- Topic matching is by **distinctive folder name**; double-check a couple before bulk-moving, "
             "and use the report's **Search tab** to see exactly where a specific topic lives.")
    L.append("- This plan **moves nothing**. Keep at least one verified copy of anything you delete.")
    L.append("")

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L))

    print(f"OK  wrote {args.out}", file=sys.stderr)
    print(f"    {len(kept)} cross-drive topics, {len(stale_misplaced)} stale-misplaced, "
          f"{len(active_misplaced)} active-misplaced areas", file=sys.stderr)
    # brief console digest
    print("\nDrives:", file=sys.stderr)
    for d in sorted(drive_tot, key=lambda x: drive_tot[x]["b"], reverse=True):
        t = drive_tot[d]
        print(f"  {d}  {hsize(t['b']):>10}  {t['c']:>9,} files  last-mod {ymd(t['mt'])}  "
              f"active {100*t['act']/t['b'] if t['b'] else 0:.0f}%  stale {100*t['stale']/t['b'] if t['b'] else 0:.0f}%",
              file=sys.stderr)


if __name__ == "__main__":
    main()
