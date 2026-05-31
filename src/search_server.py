#!/usr/bin/env python3
r"""
search_server.py - local search backend for claude-data-migration.

Serves the generated report directory AND a small JSON search API backed by the
claude-indexing SQLite FTS5 index (``index.sqlite``). Standard library only.

    GET /                     -> report/index.html -> drive-report.html
    GET /api/info             -> { index, sqlite, exists, files }
    GET /api/search?q=...     -> { ok, fts, total, folders, truncated, note, tree }
    GET /api/files?q=...&dir= -> { ok, files:[{path,name,size,snippet}], total }

The ``tree`` is a nested folder tree (drives -> ... -> folders that contain
matches), each node annotated with the number of matching files beneath it.

Run:
    python search_server.py                 # index from %CDM_INDEX_DIR% / %SystemDrive%\index_out
    python search_server.py --index D:\idx --report ..\report --port 8787

Query syntax (translated to FTS5) - documented in the report's Search tab:
    a b        all terms (AND)      also  a & b   a + b   a AND b
    a | b      either (OR)          also  a OR b
    -b / NOT b exclude
    "a phrase" exact phrase
    pre*       prefix
    * / empty  everything (busiest folders; full tree on the Drive Map tab)
  Always case- and accent-insensitive; word stems are matched via the index.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

DIR_CAP = 4000          # max distinct match-folders returned for a query
MATCHALL_DIR_CAP = 2000  # max folders for the "*" / everything view
FILE_CAP = 500           # max files returned per folder
CHILD_CAP = 300          # max sub-folders serialized per tree node


# --------------------------------------------------------------------------
# Machine-independent index resolution (no hardcoded user paths)
# --------------------------------------------------------------------------
def default_index_dir() -> str:
    env = os.environ.get("CDM_INDEX_DIR")
    if env:
        return env
    sysdrive = os.environ.get("SystemDrive")          # Windows, e.g. "C:"
    if sysdrive:
        return os.path.join(sysdrive + os.sep, "index_out")
    return os.path.join(os.path.expanduser("~"), "index_out")  # cross-platform fallback


def ro_connect(sqlite_path: str) -> sqlite3.Connection:
    uri = "file:" + urllib.request.pathname2url(os.path.abspath(sqlite_path)) + "?mode=ro"
    return sqlite3.connect(uri, uri=True, check_same_thread=False)


# --------------------------------------------------------------------------
# Query translation: friendly syntax -> a valid FTS5 MATCH expression
# --------------------------------------------------------------------------
_TOK = re.compile(r'"[^"]*"|\S+')


def translate_query(q: str):
    """Return an FTS5 MATCH string, or None for 'match everything'."""
    q = (q or "").strip()
    if q in ("", "*"):
        return None
    terms = []          # list of (join_op, fts_value)
    pending = "AND"
    for tok in _TOK.findall(q):
        u = tok.upper()
        if tok in ("&", "+") or u == "AND":
            pending = "AND"; continue
        if tok == "|" or u == "OR":
            pending = "OR"; continue
        if u == "NOT":
            pending = "NOT"; continue
        neg = tok.startswith("-") and len(tok) > 1 and not tok.startswith('"')
        if neg:
            tok = tok[1:]; pending = "NOT"
        prefix = tok.endswith("*") and not tok.endswith('"')
        core = tok[:-1] if prefix else tok
        if len(core) >= 2 and core.startswith('"') and core.endswith('"'):
            core = core[1:-1]
        core = core.replace('"', " ").strip()
        if not core:
            pending = "AND"; continue
        val = '"' + core + '"' + ("*" if prefix else "")
        terms.append((pending, val))
        pending = "AND"
    if not terms:
        return None
    parts = [terms[0][1]]                # first term: no leading operator
    for op, val in terms[1:]:
        parts.append(op)
        parts.append(val)
    return " ".join(parts)


# --------------------------------------------------------------------------
# Folder-tree assembly from (dir, count, bytes) rows
# --------------------------------------------------------------------------
def build_tree(dir_rows):
    root = {"ch": {}}
    for dpath, c, b in dir_rows:
        node = root
        for part in (p for p in str(dpath).replace("/", "\\").split("\\") if p):
            ch = node["ch"].get(part)
            if ch is None:
                ch = {"c": 0, "b": 0, "ch": {}, "d": None}
                node["ch"][part] = ch
            ch["c"] += c
            ch["b"] += b
            node = ch
        node["d"] = dpath               # exact directory that holds direct matches
    return root


def serialize(children: dict):
    items = sorted(children.items(), key=lambda kv: kv[1]["c"], reverse=True)
    out = []
    for name, nd in items[:CHILD_CAP]:
        out.append({"n": name, "c": nd["c"], "b": nd["b"], "d": nd["d"],
                    "ch": serialize(nd["ch"]) if nd["ch"] else []})
    rest = items[CHILD_CAP:]
    if rest:
        out.append({"n": "(+%d more folders)" % len(rest),
                    "c": sum(v["c"] for _, v in rest),
                    "b": sum(v["b"] for _, v in rest), "d": None, "ch": []})
    return out


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------
class Handler(SimpleHTTPRequestHandler):
    sqlite_path = ""    # set in main()
    index_dir = ""

    def log_message(self, fmt, *args):
        pass            # quiet

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/"):
            try:
                return self._api(parsed)
            except BrokenPipeError:
                return
            except Exception as e:                       # never crash the server
                return self._json({"ok": False, "error": str(e)}, 500)
        return super().do_GET()

    # -- API ---------------------------------------------------------------
    def _api(self, parsed):
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        route = parsed.path

        if route == "/api/info":
            exists = os.path.isfile(self.sqlite_path)
            n = None
            if exists:
                try:
                    db = ro_connect(self.sqlite_path)
                    n = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                    db.close()
                except Exception:
                    n = None
            return self._json({"ok": True, "index": self.index_dir,
                               "sqlite": self.sqlite_path, "exists": exists, "files": n})

        if not os.path.isfile(self.sqlite_path):
            return self._json({"ok": False, "error":
                               "index.sqlite not found at %s - build it with claude-indexing "
                               "or pass --index." % self.sqlite_path}, 404)

        db = ro_connect(self.sqlite_path)
        try:
            if route == "/api/search":
                return self._search(db, params)
            if route == "/api/files":
                return self._files(db, params)
            return self._json({"ok": False, "error": "unknown endpoint"}, 404)
        finally:
            db.close()

    def _search(self, db, params):
        q = params.get("q", "")
        expr = translate_query(q)
        if expr is None:                                  # everything
            rows = db.execute(
                "SELECT dir, COUNT(*) c, COALESCE(SUM(size),0) b FROM files "
                "GROUP BY dir ORDER BY c DESC LIMIT ?", (MATCHALL_DIR_CAP,)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            cap, fts = MATCHALL_DIR_CAP, "* (everything)"
            note = "Showing the busiest folders. The Drive Map tab has the full tree."
        else:
            try:
                total = db.execute("SELECT COUNT(*) FROM fts WHERE fts MATCH ?", (expr,)).fetchone()[0]
                rows = db.execute(
                    "SELECT f.dir, COUNT(*) c, COALESCE(SUM(f.size),0) b "
                    "FROM fts JOIN files f ON f.id = fts.rowid WHERE fts MATCH ? "
                    "GROUP BY f.dir ORDER BY c DESC LIMIT ?", (expr, DIR_CAP)).fetchall()
            except sqlite3.OperationalError as e:
                return self._json({"ok": False, "error": "Could not parse that query (%s)." % e})
            cap, fts, note = DIR_CAP, expr, ""
        tree = serialize(build_tree(rows)["ch"])
        return self._json({"ok": True, "q": q, "fts": fts, "total": total,
                           "folders": len(rows), "truncated": len(rows) >= cap,
                           "note": note, "tree": tree})

    def _files(self, db, params):
        q = params.get("q", "")
        d = params.get("dir", "")
        expr = translate_query(q)
        if expr is None:
            rows = db.execute("SELECT path, name, size FROM files WHERE dir=? "
                              "ORDER BY size DESC LIMIT ?", (d, FILE_CAP)).fetchall()
            files = [{"path": p, "name": n, "size": s, "snippet": ""} for p, n, s in rows]
            total = db.execute("SELECT COUNT(*) FROM files WHERE dir=?", (d,)).fetchone()[0]
        else:
            rows = db.execute(
                "SELECT f.path, f.name, f.size, snippet(fts,2,'«','»',' … ',10) "
                "FROM fts JOIN files f ON f.id = fts.rowid WHERE fts MATCH ? AND f.dir=? "
                "ORDER BY bm25(fts) LIMIT ?", (expr, d, FILE_CAP)).fetchall()
            files = [{"path": p, "name": n, "size": s, "snippet": sn or ""} for p, n, s, sn in rows]
            total = db.execute("SELECT COUNT(*) FROM fts JOIN files f ON f.id = fts.rowid "
                               "WHERE fts MATCH ? AND f.dir=?", (expr, d)).fetchone()[0]
        return self._json({"ok": True, "files": files, "total": total})


def main(argv=None):
    ap = argparse.ArgumentParser(description="Local search server for claude-data-migration "
                                             "(serves the report + an FTS5 search API).")
    ap.add_argument("--index", default=default_index_dir(),
                    help="claude-indexing output dir holding index.sqlite "
                         "(default: %%CDM_INDEX_DIR%% or %%SystemDrive%%\\index_out)")
    ap.add_argument("--report", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "report"),
        help="directory of the generated report (served as the web root)")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (default loopback)")
    ap.add_argument("--port", type=int, default=8787, help="port (default 8787)")
    args = ap.parse_args(argv)

    Handler.index_dir = args.index
    Handler.sqlite_path = os.path.join(args.index, "index.sqlite")
    report = os.path.abspath(args.report)
    os.makedirs(report, exist_ok=True)

    def handler(*a, **k):
        return Handler(*a, directory=report, **k)

    httpd = ThreadingHTTPServer((args.host, args.port), handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"claude-data-migration search server")
    print(f"  index : {Handler.sqlite_path}  ({'found' if os.path.isfile(Handler.sqlite_path) else 'NOT FOUND'})")
    print(f"  report: {report}")
    print(f"  open  : {url}")
    print("  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
        httpd.server_close()


if __name__ == "__main__":
    main()
