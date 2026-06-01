#!/usr/bin/env python3
r"""
game_cleanup.py - separate re-downloadable game data from local progress.

Reads the claude-indexing catalog and splits game-related files into:

  * SAFE TO DELETE   - re-downloadable install/asset data (Steam steamapps\common,
                       Riot, Star Citizen, Epic, ...). Redundant copies on backup
                       drives can be deleted freely; current copies re-download
                       from the launcher.
  * KEEP / REVIEW    - things that DON'T re-download:
                         - local save/progress (My Games, Saved Games, *.sav, ...)
                           that may not be cloud-synced, and
                         - gameplay RECORDINGS (Overwolf / Outplayed clips).

Writes two path manifests under the report dir and prints a summary. It judges
re-downloadability by location, not by querying each game's cloud-save support,
so treat the KEEP/REVIEW list as "back this up before you wipe anything".

    python game_cleanup.py --main X            # main drive = current installs
    python game_cleanup.py --catalog D:\idx\catalog.csv

Standard library only. Suggests only - deletes nothing.
"""
from __future__ import annotations
import argparse, csv, datetime as dt, os, re, sys
from collections import defaultdict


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


def ym(t):
    try:
        return dt.datetime.fromtimestamp(t).strftime("%Y-%m")
    except Exception:
        return "?"


# a re-downloadable game install root, and the game folder right after it
GAME_ROOT = re.compile(
    r"(.*?(?:steamapps[\\/]+common|riot games|roberts space industries|epic games|"
    r"origin games|ea games|gog galaxy|battle\s?net|rockstar games|uplay|ubisoft)[\\/]+)"
    r"([^\\/]+)", re.I)
# user gameplay recordings (NOT re-downloadable)
RECORD = re.compile(r"overwolf|outplayed|\\captures?\\|\\(?:game ?)?recordings?\\|\\medal\b", re.I)
# local save / progress (may not be cloud-synced)
SAVE = re.compile(r"\\My Games\\|\\Saved Games\\|\\SaveGames?\\|\\Savegame\\", re.I)
SAVE_EXT = {".sav", ".rpgsave", ".ess", ".fos", ".sgd", ".dsav", ".bk2save"}
SAVE_SKIP = re.compile(r"webcache|\\cache\b|benchmark|crashreport|\\logs?\\|\\config\\", re.I)
BACKUP = re.compile(r"\bback\s?ups?\b|backed\s?up|only copy|migrated|\\os\\", re.I)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Separate re-downloadable game data from local progress.")
    ap.add_argument("--catalog", default=os.path.join(default_index_dir(), "catalog.csv"))
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "report"))
    ap.add_argument("--main", default="X", help="drive holding your current installs (default X)")
    ap.add_argument("--min-mb", type=float, default=50.0, help="ignore game folders smaller than this")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)
    if not os.path.isfile(args.catalog):
        sys.exit(f"catalog not found: {args.catalog}")
    MAIN = args.main.strip().upper().rstrip(":") + ":"

    games = defaultdict(lambda: {"b": 0, "c": 0, "mt": 0, "drive": "", "bk": False})
    saves = defaultdict(lambda: {"b": 0, "c": 0, "mt": 0})
    records = defaultdict(lambda: {"b": 0, "c": 0, "mt": 0})
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    seen = set()
    with open(args.catalog, encoding="utf-8", newline="") as fh:
        r = csv.reader(fh); next(r, None)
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
            try:
                mt = float(row[4]) if row[4] else 0
            except ValueError:
                mt = 0
            ext = (row[2] or "").lower()
            drive = path[:2].upper()

            # 1) local saves / progress (keep & review) -------------------------
            low = path.lower()
            is_save = SAVE.search(path) or (ext in SAVE_EXT and
                                            (GAME_ROOT.match(path) or "game" in low or "steam" in low))
            if is_save and not SAVE_SKIP.search(path):
                m = re.search(r"(.*\\(?:My Games|Saved Games|SaveGames?|Savegame)\\[^\\]+)", path, re.I)
                key = m.group(1) if m else os.path.dirname(path)
                s = saves[key]; s["b"] += size; s["c"] += 1; s["mt"] = max(s["mt"], mt)
                continue
            # 2) gameplay recordings (keep) -------------------------------------
            if RECORD.search(path):
                m = re.search(r"(.*\\(?:Overwolf[^\\]*|Outplayed|Captures?|Recordings?)(?:\\[^\\]+)?)", path, re.I)
                key = m.group(1) if m else os.path.dirname(path)
                rr = records[key]; rr["b"] += size; rr["c"] += 1; rr["mt"] = max(rr["mt"], mt)
                continue
            # 3) re-downloadable game install -----------------------------------
            g = GAME_ROOT.match(path)
            if g:
                gdir = (g.group(1) + g.group(2)).rstrip("\\/")
                e = games[gdir]
                e["b"] += size; e["c"] += 1; e["mt"] = max(e["mt"], mt); e["drive"] = drive
                if BACKUP.search(path):
                    e["bk"] = True
            if (i + 1) % 200000 == 0:
                print(f"  ... {i+1:,} rows", file=sys.stderr)

    minb = args.min_mb * 1024 * 1024
    glist = sorted(((v["b"], k, v) for k, v in games.items() if v["b"] >= minb), reverse=True)
    redundant = [(b, k, v) for b, k, v in glist if v["drive"] != MAIN]   # copies not on the main drive
    current = [(b, k, v) for b, k, v in glist if v["drive"] == MAIN]     # your live installs
    red_tot = sum(b for b, _, _ in redundant)
    cur_tot = sum(b for b, _, _ in current)

    os.makedirs(args.out, exist_ok=True)
    # --- manifest 1: safe to delete ---
    p1 = os.path.join(args.out, "safe-to-delete-games.txt")
    with open(p1, "w", encoding="utf-8") as f:
        f.write("SAFE TO DELETE — re-downloadable game data (verify, then delete the folder)\n")
        f.write("Generated by claude-data-migration/game_cleanup.py. Deletes nothing itself.\n\n")
        f.write(f"== REDUNDANT duplicate game copies NOT on {MAIN} — delete freely "
                f"(re-download to {MAIN} if ever needed). Total {hs(red_tot)} ==\n")
        for b, k, v in redundant:
            f.write(f"{hs(b):>10}  {ym(v['mt'])}  {k}\n")
        f.write(f"\n== CURRENT installs on {MAIN} — re-download any time; only delete to free space, "
                f"and prefer the launcher's Uninstall so Steam/Riot/RSI cloud saves stay intact. "
                f"Total {hs(cur_tot)} ==\n")
        for b, k, v in current:
            f.write(f"{hs(b):>10}  {ym(v['mt'])}  {k}\n")
    # --- manifest 2: keep / review ---
    p2 = os.path.join(args.out, "game-progress-REVIEW.txt")
    slist = sorted(((v["b"], k, v) for k, v in saves.items()), reverse=True)
    rlist = sorted(((v["b"], k, v) for k, v in records.items() if v["b"] >= minb), reverse=True)
    with open(p2, "w", encoding="utf-8") as f:
        f.write("KEEP / REVIEW — does NOT re-download. Back up before wiping anything above.\n\n")
        f.write("== Local save / progress (may not be cloud-synced) ==\n")
        for b, k, v in slist:
            f.write(f"{hs(b):>10}  {ym(v['mt'])}  {v['c']:>4} files  {k}\n")
        f.write(f"\n== Gameplay RECORDINGS (your clips — not re-downloadable) ==\n")
        for b, k, v in rlist:
            f.write(f"{hs(b):>10}  {ym(v['mt'])}  {v['c']:>4} files  {k}\n")

    # --- console digest ---
    print(f"\nSAFE TO DELETE (re-downloadable):  redundant copies {hs(red_tot)}  +  "
          f"current installs {hs(cur_tot)}", file=sys.stderr)
    print(f"  -> full paths: {p1}", file=sys.stderr)
    print(f"\nTop redundant duplicate game copies (delete freely):", file=sys.stderr)
    for b, k, v in redundant[:15]:
        print(f"  {hs(b):>10}  {ym(v['mt'])}  {k}", file=sys.stderr)
    print(f"\nKEEP / REVIEW (does NOT re-download)  -> {p2}", file=sys.stderr)
    print("  local saves/progress:", file=sys.stderr)
    for b, k, v in slist[:10]:
        print(f"    {hs(b):>10}  {ym(v['mt'])}  {k}", file=sys.stderr)
    print("  gameplay recordings:", file=sys.stderr)
    for b, k, v in rlist[:6]:
        print(f"    {hs(b):>10}  {ym(v['mt'])}  {k}", file=sys.stderr)


if __name__ == "__main__":
    main()
