#!/usr/bin/env python3
r"""
drive_report.py - Per-drive file-system tree + statistics report generator.

Consumes the flat catalog produced by `claude-indexing`
(``catalog.csv`` with columns ``path,name,ext,size,mtime,lang,method,ocr_used,chars``)
in a single streaming pass and emits a self-contained, interactive HTML report
(plus a machine-readable ``summary.json``). No database load, no second index
build - we reuse the work `claude-indexing` already did.

Per drive the report shows:
  * a collapsible file-system TREE (folders annotated with file count + size + %),
  * headline stats: file count, total / min / max / mean / median / p90 size,
    distinct extensions, distinct folders,
  * file types by CATEGORY and by EXTENSION,
  * LANGUAGE mix (English / Vietnamese / mixed / undetermined),
  * EXTRACTION-METHOD mix (how `claude-indexing` read each file),
  * a MODIFIED-YEAR histogram,
  * the LARGEST files, and
  * a "WHAT'S ON THIS DRIVE" breakdown of the top-level folders
    (count, size, dominant content category) - i.e. what the files are about.

Pure standard library => runs on any Python 3.9+ with no pip install.

Usage:
    python drive_report.py --catalog C:\index_out\catalog.csv --out report
    python drive_report.py            # uses the defaults below

Part of the `claude-data-migration` project. See README.md.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import sys
from array import array
from collections import Counter, defaultdict


def default_index_dir() -> str:
    """Machine-independent claude-indexing output dir (holds catalog.csv / index.sqlite).
    Order: $CDM_INDEX_DIR -> %SystemDrive%\\index_out (Windows) -> ~/index_out."""
    env = os.environ.get("CDM_INDEX_DIR")
    if env:
        return env
    sysdrive = os.environ.get("SystemDrive")
    if sysdrive:
        return os.path.join(sysdrive + os.sep, "index_out")
    return os.path.join(os.path.expanduser("~"), "index_out")

# ---------------------------------------------------------------------------
# Content taxonomy - kept byte-for-byte identical to
# claude-indexing/src/claude_index/extract.py so the category/extension numbers
# in this report reconcile exactly with claude-index's own analysis.md.
# ---------------------------------------------------------------------------
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
CODE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".h", ".cpp", ".cs",
             ".go", ".rs", ".rb", ".php", ".sql", ".sh", ".ps1", ".bat", ".r", ".css", ".scss"}

CATEGORY: dict[str, str] = {}
for _e in (".doc", ".docx", ".odt", ".rtf", ".pages"):           CATEGORY[_e] = "document"
for _e in (".xls", ".xlsx", ".xlsm", ".ods", ".csv", ".tsv"):    CATEGORY[_e] = "spreadsheet"
for _e in (".ppt", ".pptx", ".odp", ".key"):                     CATEGORY[_e] = "presentation"
CATEGORY[".pdf"] = "pdf"
for _e in (".eml", ".wdseml", ".emlx", ".msg"):                  CATEGORY[_e] = "email"
for _e in IMAGE_EXTS:                                            CATEGORY[_e] = "image"
for _e in (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"):     CATEGORY[_e] = "audio"
for _e in (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv"):      CATEGORY[_e] = "video"
for _e in (".zip", ".rar", ".7z", ".tar", ".gz", ".bz2"):        CATEGORY[_e] = "archive"
for _e in CODE_EXTS:                                             CATEGORY[_e] = "code"
for _e in (".txt", ".md", ".markdown", ".log", ".srt", ".vtt"):  CATEGORY[_e] = "text"
for _e in (".json", ".xml", ".yaml", ".yml", ".db", ".sqlite", ".parquet"): CATEGORY[_e] = "data"

CAT_ORDER = ["document", "spreadsheet", "presentation", "pdf", "email", "image",
             "audio", "video", "archive", "code", "text", "data", "other"]
CAT_COLOR = {
    "document": "#4f8cff", "spreadsheet": "#27ae60", "presentation": "#e67e22",
    "pdf": "#e74c3c", "email": "#9b59b6", "image": "#16a3a3", "audio": "#f1c40f",
    "video": "#e84393", "archive": "#e08e3c", "code": "#00b894", "text": "#74b9ff",
    "data": "#a29bfe", "other": "#7a8290",
}


def category_for(ext: str) -> str:
    return CATEGORY.get(ext.lower(), "other")


def method_group(m: str) -> str:
    """Collapse raw extraction methods into the same buckets analyze.py uses."""
    if not m:
        return "name-only"
    if m.startswith("error"):
        return "error"
    if m in ("docx", "xlsx", "pptx"):
        return "office"
    if m.startswith("pdf"):
        return "pdf"
    if m in ("ocr", "email", "text"):
        return m
    return "name-only"


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def hsize(b: float) -> str:
    b = float(b)
    for u in ("B", "KB", "MB", "GB", "TB", "PB"):
        if b < 1024 or u == "PB":
            return f"{b:.1f} {u}"
        b /= 1024
    return f"{b:.1f} PB"


def commafy(n: int) -> str:
    return f"{n:,}"


def esc(s: str) -> str:
    return html.escape(str(s), quote=True)


def safe_year(mtime: float):
    try:
        y = dt.datetime.fromtimestamp(mtime).year
        if 1970 <= y <= 2100:
            return y
    except (OSError, OverflowError, ValueError):
        pass
    return None


# ---------------------------------------------------------------------------
# Per-drive accumulator
# ---------------------------------------------------------------------------
class Drive:
    def __init__(self, name: str, tree_depth: int, top_largest: int):
        self.name = name
        self.tree_depth = tree_depth
        self.top_largest = top_largest
        self.n = 0
        self.bytes = 0
        self.min = None
        self.max = 0
        self.sizes = array("q")          # every file size, for median / p90
        self.ext_c = Counter(); self.ext_b = Counter()
        self.cat_c = Counter(); self.cat_b = Counter()
        self.lang_c = Counter()
        self.meth_c = Counter()
        self.year_c = Counter()
        self.ocr_used = 0
        self.folders = set()             # distinct parent directories
        self.tree = {"c": 0, "b": 0, "ch": {}}   # nested folder tree (to tree_depth)
        self.top1_c = Counter()          # depth-1 folder -> file count
        self.top1_b = Counter()          # depth-1 folder -> bytes
        self.top1_cat = defaultdict(Counter)     # depth-1 folder -> category counts
        self._largest = []               # list of (size, path); trimmed periodically

    def add(self, path, ext, size, lang, method, ocr, parts):
        self.n += 1
        self.bytes += size
        self.max = size if size > self.max else self.max
        self.min = size if (self.min is None or size < self.min) else self.min
        self.sizes.append(size)
        cat = category_for(ext)
        self.ext_c[ext or "(noext)"] += 1; self.ext_b[ext or "(noext)"] += size
        self.cat_c[cat] += 1; self.cat_b[cat] += size
        self.lang_c[lang or "und"] += 1
        self.meth_c[method_group(method)] += 1
        if ocr:
            self.ocr_used += 1
        # year is tallied in the stream loop (needs mtime); directory chain below drive root:
        dirs = parts[1:-1]               # parts[0] == drive, parts[-1] == filename
        if dirs:
            self.folders.add("\\".join(parts[:-1]))
            top = dirs[0]
            self.top1_c[top] += 1; self.top1_b[top] += size; self.top1_cat[top][cat] += 1
        else:
            self.top1_c["(drive root)"] += 1; self.top1_b["(drive root)"] += size
            self.top1_cat["(drive root)"][cat] += 1
        node = self.tree
        node["c"] += 1; node["b"] += size
        for name in dirs[: self.tree_depth]:
            ch = node["ch"].get(name)
            if ch is None:
                ch = {"c": 0, "b": 0, "ch": {}}
                node["ch"][name] = ch
            ch["c"] += 1; ch["b"] += size
            node = ch
        # largest-files heap kept small
        lg = self._largest
        lg.append((size, path))
        if len(lg) > self.top_largest * 4:
            lg.sort(reverse=True)
            del lg[self.top_largest:]

    def largest(self):
        self._largest.sort(reverse=True)
        return self._largest[: self.top_largest]

    def stats(self):
        s = sorted(self.sizes)
        n = len(s)
        median = s[n // 2] if n else 0
        p90 = s[min(n - 1, int(0.9 * n))] if n else 0
        mean = self.bytes / n if n else 0
        return {
            "files": self.n, "bytes": self.bytes, "min": self.min or 0, "max": self.max,
            "mean": mean, "median": median, "p90": p90,
            "exts": len(self.ext_c), "folders": len(self.folders),
        }


# ---------------------------------------------------------------------------
# Stream the catalog
# ---------------------------------------------------------------------------
def drive_of(path: str) -> str:
    if len(path) >= 2 and path[1] == ":":
        return path[:2].upper()
    p = path.replace("/", "\\")
    return (p.split("\\", 1)[0] or "?").upper()


def load(catalog: str, tree_depth: int, top_largest: int, limit: int | None, dedup: bool = True):
    drives: dict[str, Drive] = {}
    bad = 0
    dups = 0
    seen: set[str] = set()           # de-dup repeated paths from claude-index --resume appends
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    with open(catalog, "r", encoding="utf-8", newline="") as fh:
        rdr = csv.reader(fh)
        header = next(rdr, None)
        for i, row in enumerate(rdr):
            if limit and i >= limit:
                break
            if len(row) < 8:
                bad += 1
                continue
            path, name, ext, size, mtime, lang, method, ocr = row[:8]
            if dedup:
                if path in seen:
                    dups += 1
                    continue
                seen.add(path)
            try:
                size = int(size) if size else 0
            except ValueError:
                size = 0
            p = path.replace("/", "\\")
            parts = p.split("\\")
            dv = drive_of(p)
            d = drives.get(dv)
            if d is None:
                d = drives[dv] = Drive(dv, tree_depth, top_largest)
            ocr_b = ocr in ("1", "True", "true")
            d.add(path, ext, size, lang, method, ocr_b, parts)
            try:
                mt = float(mtime) if mtime else 0.0
            except ValueError:
                mt = 0.0
            y = safe_year(mt) if mt else None
            if y:
                d.year_c[y] += 1
            if (i + 1) % 100000 == 0:
                print(f"  ... {i + 1:,} rows", file=sys.stderr)
    return drives, bad, dups


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------
def bar(pct: float, color: str = "#4f8cff") -> str:
    w = max(0.0, min(100.0, pct))
    return (f'<span class="bar"><span class="fill" '
            f'style="width:{w:.2f}%;background:{color}"></span></span>')


def cat_bars(c_counts: Counter, c_bytes: Counter, total_files: int, total_bytes: int) -> str:
    rows = []
    for cat in CAT_ORDER:
        cnt = c_counts.get(cat, 0)
        if not cnt:
            continue
        b = c_bytes.get(cat, 0)
        pf = 100.0 * cnt / total_files if total_files else 0
        pb = 100.0 * b / total_bytes if total_bytes else 0
        rows.append(
            f"<tr><td class='k'><span class='dot' style='background:{CAT_COLOR[cat]}'></span>{cat}</td>"
            f"<td class='num'>{commafy(cnt)}</td><td class='barcell'>{bar(pf, CAT_COLOR[cat])}<span class='pct'>{pf:.1f}%</span></td>"
            f"<td class='num'>{hsize(b)}</td><td class='barcell'>{bar(pb, CAT_COLOR[cat])}<span class='pct'>{pb:.1f}%</span></td></tr>")
    return ("<table class='cat'><thead><tr><th>category</th><th class='num'>files</th>"
            "<th>by count</th><th class='num'>size</th><th>by size</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table>")


def ext_table(ext_c: Counter, ext_b: Counter, total_files: int, total_bytes: int, top: int) -> str:
    rows = []
    for e, cnt in ext_c.most_common(top):
        b = ext_b.get(e, 0)
        pf = 100.0 * cnt / total_files if total_files else 0
        pb = 100.0 * b / total_bytes if total_bytes else 0
        rows.append(f"<tr><td class='mono'>{esc(e)}</td><td class='num'>{commafy(cnt)}</td>"
                    f"<td class='num'>{pf:.1f}%</td><td class='num'>{hsize(b)}</td><td class='num'>{pb:.1f}%</td></tr>")
    return ("<table class='ext'><thead><tr><th>ext</th><th class='num'>files</th><th class='num'>%files</th>"
            "<th class='num'>size</th><th class='num'>%size</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def simple_bars(counts: Counter, total: int, palette=None) -> str:
    rows = []
    for k, v in counts.most_common():
        p = 100.0 * v / total if total else 0
        color = (palette or {}).get(k, "#4f8cff")
        rows.append(f"<tr><td class='k'>{esc(k)}</td><td class='num'>{commafy(v)}</td>"
                    f"<td class='barcell'>{bar(p, color)}<span class='pct'>{p:.1f}%</span></td></tr>")
    return "<table class='mini'><tbody>" + "".join(rows) + "</tbody></table>"


def year_hist(year_c: Counter) -> str:
    if not year_c:
        return "<p class='muted'>no dated files</p>"
    years = sorted(year_c)
    lo, hi = years[0], years[-1]
    mx = max(year_c.values())
    cells = []
    for y in range(lo, hi + 1):
        v = year_c.get(y, 0)
        h = int(4 + 56 * (v / mx)) if mx else 4
        cells.append(f"<div class='yc' title='{y}: {commafy(v)} files'>"
                     f"<div class='yb' style='height:{h}px'></div><div class='yl'>{str(y)[2:]}</div></div>")
    return "<div class='years'>" + "".join(cells) + "</div>"


def whats_on(drive: Drive, top: int = 14) -> str:
    rows = []
    for folder, b in drive.top1_b.most_common(top):
        cnt = drive.top1_c[folder]
        cat = drive.top1_cat[folder].most_common(1)
        domcat = cat[0][0] if cat else "-"
        pb = 100.0 * b / drive.bytes if drive.bytes else 0
        rows.append(
            f"<tr><td class='mono'>{esc(folder)}</td><td class='num'>{commafy(cnt)}</td>"
            f"<td class='num'>{hsize(b)}</td><td class='barcell'>{bar(pb, '#4f8cff')}<span class='pct'>{pb:.1f}%</span></td>"
            f"<td><span class='dot' style='background:{CAT_COLOR.get(domcat,'#7a8290')}'></span>{domcat}</td></tr>")
    return ("<table class='whats'><thead><tr><th>top-level folder</th><th class='num'>files</th>"
            "<th class='num'>size</th><th>share of drive</th><th>mostly</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table>")


def render_node(name, node, levels_left, drive_bytes, budget) -> str:
    files = node["c"]; size = node["b"]; ch = node["ch"]
    pct = 100.0 * size / drive_bytes if drive_bytes else 0
    label = (f"<span class='fn'>{esc(name)}</span> <span class='meta'>{commafy(files)} files "
             f"&middot; {hsize(size)} &middot; {pct:.1f}%</span>")
    barhtml = bar(pct)
    if not ch or levels_left <= 0 or budget["n"] <= 0:
        return f"<li class='leaf'>{label}{barhtml}</li>"
    items = sorted(ch.items(), key=lambda kv: kv[1]["b"], reverse=True)
    shown = items[: budget["topk"]]
    rest = items[budget["topk"]:]
    inner = []
    for cn, cnode in shown:
        if budget["n"] <= 0:
            inner.append("<li class='more'>[tree budget reached - remaining folders collapsed]</li>")
            break
        budget["n"] -= 1
        inner.append(render_node(cn, cnode, levels_left - 1, drive_bytes, budget))
    all_child_c = sum(c["c"] for _, c in items)
    if rest:
        rc = sum(c["c"] for _, c in rest); rb = sum(c["b"] for _, c in rest)
        inner.append(f"<li class='more'>(+{commafy(len(rest))} more folders &middot; "
                     f"{commafy(rc)} files &middot; {hsize(rb)})</li>")
    resid = files - all_child_c
    if resid > 0:
        inner.append(f"<li class='more'>&middot; {commafy(resid)} files directly here / deeper than shown</li>")
    return (f"<li><details><summary>{label}{barhtml}</summary>"
            f"<ul>{''.join(inner)}</ul></details></li>")


def render_tree(drive: Drive, levels: int, topk: int, max_nodes: int) -> str:
    budget = {"n": max_nodes, "topk": topk}
    items = sorted(drive.tree["ch"].items(), key=lambda kv: kv[1]["b"], reverse=True)
    inner = []
    for cn, cnode in items[:topk]:
        if budget["n"] <= 0:
            break
        budget["n"] -= 1
        inner.append(render_node(cn, cnode, levels - 1, drive.bytes, budget))
    rest = items[topk:]
    if rest:
        rc = sum(c["c"] for _, c in rest); rb = sum(c["b"] for _, c in rest)
        inner.append(f"<li class='more'>(+{commafy(len(rest))} more top folders &middot; "
                     f"{commafy(rc)} files &middot; {hsize(rb)})</li>")
    root_label = (f"<span class='fn'><b>{esc(drive.name)}\\</b></span> "
                  f"<span class='meta'>{commafy(drive.tree['c'])} files &middot; {hsize(drive.tree['b'])}</span>")
    return (f"<ul class='tree'><li><details open><summary>{root_label}</summary>"
            f"<ul>{''.join(inner)}</ul></details></li></ul>")


def stat_tiles(st: dict) -> str:
    tiles = [
        ("Files", commafy(st["files"])),
        ("Total size", hsize(st["bytes"])),
        ("Folders", commafy(st["folders"])),
        ("File types", commafy(st["exts"])),
        ("Mean size", hsize(st["mean"])),
        ("Median size", hsize(st["median"])),
        ("90th pct size", hsize(st["p90"])),
        ("Largest file", hsize(st["max"])),
    ]
    return "<div class='tiles'>" + "".join(
        f"<div class='tile'><div class='tv'>{v}</div><div class='tl'>{k}</div></div>" for k, v in tiles
    ) + "</div>"


def largest_table(drive: Drive) -> str:
    rows = []
    for size, path in drive.largest():
        rows.append(f"<tr><td class='num'>{hsize(size)}</td><td class='mono path'>{esc(path)}</td></tr>")
    return ("<table class='largest'><thead><tr><th class='num'>size</th><th>path</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table>")


PAGE_JS = r'''
/* ---- tab switching ---- */
document.querySelectorAll('.tab').forEach(function(btn){
  btn.addEventListener('click', function(){
    document.querySelectorAll('.tab').forEach(function(b){ b.classList.remove('active'); });
    btn.classList.add('active');
    var pane = btn.getAttribute('data-pane');
    document.querySelectorAll('.pane').forEach(function(p){ p.hidden = (p.id !== pane); });
    var nav = document.getElementById('map-nav'); if(nav){ nav.style.display = (pane === 'pane-map') ? '' : 'none'; }
    if(pane === 'pane-search'){ var qi = document.getElementById('q'); if(qi){ qi.focus(); } }
  });
});

/* ---- search tab (queries the local search_server FTS5 API) ---- */
(function(){
  var FILE = (location.protocol === 'file:');
  function hsize(b){ b = Number(b)||0; var u=['B','KB','MB','GB','TB','PB'], i=0;
    while(b>=1024 && i<u.length-1){ b/=1024; i++; } return b.toFixed(1)+' '+u[i]; }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g, function(c){
    return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'})[c]; }); }
  function hi(sn){ return esc(sn).split('«').join('<mark>').split('»').join('</mark>'); }
  window.cdmCopy = function(btn, text){
    try{ if(navigator.clipboard){ navigator.clipboard.writeText(text); } }catch(e){}
    var old = btn.getAttribute('data-l') || btn.textContent;
    btn.setAttribute('data-l', old); btn.textContent = 'copied'; btn.classList.add('ok');
    setTimeout(function(){ btn.textContent = old; btn.classList.remove('ok'); }, 1000);
  };
  var statusEl, resultsEl, lastQ = '';

  function makeNode(node){
    var li = document.createElement('li');
    var hasKids = node.ch && node.ch.length;
    var label = '<span class="fn">'+esc(node.n)+'</span> <span class="meta">'+Number(node.c).toLocaleString()+' matches · '+hsize(node.b)+'</span>';
    if(node.d){
      label += ' <button class="cp" onclick="event.stopPropagation();cdmCopy(this,this.dataset.p)" data-p="'+esc(node.d)+'">copy</button>'
            +  ' <button class="cp filesbtn" data-d="'+esc(node.d)+'">files</button>';
    }
    if(!hasKids && !node.d){ li.className = 'leaf'; li.innerHTML = label; return li; }
    var det = document.createElement('details');
    var sm = document.createElement('summary'); sm.innerHTML = label; det.appendChild(sm);
    var ul = document.createElement('ul');
    (node.ch||[]).forEach(function(ch){ ul.appendChild(makeNode(ch)); });
    det.appendChild(ul);
    if(node.d){ var box = document.createElement('div'); box.className = 'sfiles'; box.hidden = true; box.setAttribute('data-loaded',''); det.appendChild(box); }
    li.appendChild(det);
    return li;
  }

  function loadFiles(btn){
    var dir = btn.getAttribute('data-d');
    var det = btn.closest('details');
    var box = det ? det.querySelector(':scope > .sfiles') : null;
    if(!box){ return; }
    if(box.getAttribute('data-loaded') === '1'){ box.hidden = !box.hidden; return; }
    box.hidden = false; box.setAttribute('data-loaded','1'); box.textContent = 'loading…';
    fetch('/api/files?q='+encodeURIComponent(lastQ)+'&dir='+encodeURIComponent(dir))
      .then(function(r){ return r.json(); })
      .then(function(d){
        if(!d.ok){ box.textContent = d.error || 'error'; return; }
        box.innerHTML = '';
        var hdr = document.createElement('div'); hdr.className = 'muted small';
        hdr.textContent = Number(d.total).toLocaleString()+' matching file'+(d.total===1?'':'s')+(d.files.length<d.total?' (showing '+d.files.length+')':'');
        box.appendChild(hdr);
        d.files.forEach(function(f){
          var el = document.createElement('div'); el.className = 'sfile';
          el.innerHTML = '<span class="fn">'+esc(f.name)+'</span> <span class="meta">'+hsize(f.size)+'</span>'
            + ' <button class="cp" onclick="cdmCopy(this,this.dataset.p)" data-p="'+esc(f.path)+'">copy path</button>'
            + (f.snippet ? '<div class="snip">'+hi(f.snippet)+'</div>' : '')
            + '<div class="spath">'+esc(f.path)+'</div>';
          box.appendChild(el);
        });
      })
      .catch(function(e){ box.textContent = 'error: '+e; });
  }

  function render(data){
    resultsEl.innerHTML = '';
    var head = document.createElement('div'); head.className = 'muted small'; head.style.margin = '8px 0 12px';
    head.innerHTML = '<b>'+Number(data.total).toLocaleString()+'</b> matching file'+(data.total===1?'':'s')+' in <b>'+Number(data.folders).toLocaleString()+'</b> folder'+(data.folders===1?'':'s')
      + (data.truncated ? ' · showing top '+Number(data.folders).toLocaleString() : '')
      + (data.note ? ' · '+esc(data.note) : '')
      + ' · query: <span class="ex">'+esc(data.fts)+'</span>';
    resultsEl.appendChild(head);
    if(!data.tree || !data.tree.length){ var none = document.createElement('div'); none.className = 'snotice'; none.textContent = 'No matches.'; resultsEl.appendChild(none); return; }
    var ul = document.createElement('ul');
    data.tree.forEach(function(n){ var li = makeNode(n); var dt = li.querySelector(':scope>details'); if(dt){ dt.open = true; } ul.appendChild(li); });
    resultsEl.appendChild(ul);
    resultsEl.querySelectorAll('.filesbtn').forEach(function(b){
      b.addEventListener('click', function(ev){ ev.preventDefault(); ev.stopPropagation(); loadFiles(b); });
    });
  }

  function run(){
    var q = document.getElementById('q').value; lastQ = q;
    statusEl.textContent = 'searching…'; resultsEl.innerHTML = '';
    fetch('/api/search?q='+encodeURIComponent(q))
      .then(function(r){ return r.json(); })
      .then(function(d){ statusEl.textContent = ''; if(!d.ok){ resultsEl.innerHTML = '<div class="snotice">'+esc(d.error||'error')+'</div>'; return; } render(d); })
      .catch(function(e){ statusEl.textContent = ''; resultsEl.innerHTML = '<div class="snotice">Request failed: '+esc(e)+' — is the search server running?</div>'; });
  }

  function init(){
    statusEl = document.getElementById('search-status'); resultsEl = document.getElementById('search-results');
    var go = document.getElementById('go'), qi = document.getElementById('q');
    if(!resultsEl){ return; }
    if(FILE){
      resultsEl.innerHTML = '<div class="snotice">The <b>Search</b> tab needs the local search server (it queries the index live).<br>'
        + 'Start it, then open the URL it prints:<br><br>&nbsp;&nbsp;<code>python src\\search_server.py</code>&nbsp; (or <code>.\\serve.ps1</code>)<br><br>'
        + 'The <b>Drive Map</b> tab works offline without it.</div>';
      if(go){ go.disabled = true; } if(qi){ qi.disabled = true; }
      return;
    }
    if(go){ go.addEventListener('click', run); }
    if(qi){ qi.addEventListener('keydown', function(e){ if(e.key === 'Enter'){ run(); } }); }
  }
  if(document.readyState === 'loading'){ document.addEventListener('DOMContentLoaded', init); } else { init(); }
})();
'''


def render_html(drives: dict, args, generated: str, bad_rows: int, dup_rows: int) -> str:
    order = sorted(drives.values(), key=lambda d: d.bytes, reverse=True)
    g_files = sum(d.n for d in order)
    g_bytes = sum(d.bytes for d in order)
    g_folders = sum(len(d.folders) for d in order)
    g_cat_c = Counter(); g_cat_b = Counter(); g_lang = Counter()
    for d in order:
        g_cat_c.update(d.cat_c); g_cat_b.update(d.cat_b); g_lang.update(d.lang_c)

    nav = " ".join(f"<a href='#drv-{esc(d.name[0])}'>{esc(d.name)}</a>" for d in order)
    overall_tiles = "<div class='tiles big'>" + "".join(
        f"<div class='tile'><div class='tv'>{v}</div><div class='tl'>{k}</div></div>" for k, v in [
            ("Drives", str(len(order))), ("Files", commafy(g_files)),
            ("Total size", hsize(g_bytes)), ("Folders", commafy(g_folders)),
        ]) + "</div>"

    sections = []
    for d in order:
        st = d.stats()
        share = 100.0 * d.bytes / g_bytes if g_bytes else 0
        sections.append(f"""
<section class="drive" id="drv-{esc(d.name[0])}">
  <div class="dhead">
    <h2>{esc(d.name)}\\ <span class="dshare">{share:.1f}% of all data</span></h2>
    <div class="dctrl">
      <input type="text" class="filter" placeholder="filter folders in {esc(d.name)} tree..."
             oninput="filterTree(this,'tree-{esc(d.name[0])}')">
      <button onclick="setAll('tree-{esc(d.name[0])}',true)">expand all</button>
      <button onclick="setAll('tree-{esc(d.name[0])}',false)">collapse all</button>
    </div>
  </div>
  {stat_tiles(st)}
  <div class="grid2">
    <div class="panel"><h3>File types by category</h3>{cat_bars(d.cat_c, d.cat_b, d.n, d.bytes)}</div>
    <div class="panel"><h3>What's on this drive <span class='muted'>(top-level folders)</span></h3>{whats_on(d)}</div>
  </div>
  <div class="grid3">
    <div class="panel"><h3>Top extensions</h3>{ext_table(d.ext_c, d.ext_b, d.n, d.bytes, args.top_ext)}</div>
    <div class="panel"><h3>Language mix</h3>{simple_bars(d.lang_c, d.n, {'en':'#4f8cff','vi':'#e74c3c','mixed':'#9b59b6','und':'#7a8290'})}
        <h3 style="margin-top:14px">How it was read</h3>{simple_bars(d.meth_c, d.n)}</div>
    <div class="panel"><h3>Files by year modified</h3>{year_hist(d.year_c)}</div>
  </div>
  <div class="panel"><h3>Largest files</h3>{largest_table(d)}</div>
  <div class="panel treepanel"><h3>File-system tree <span class='muted'>(folders to depth {args.tree_depth}, top {args.top_children} per folder by size)</span></h3>
     <div id="tree-{esc(d.name[0])}">{render_tree(d, args.tree_depth, args.top_children, args.max_nodes)}</div>
  </div>
</section>""")

    caveat = (f"<p class='muted small'>Generated from <code>{esc(args.catalog)}</code> "
              f"({commafy(g_files)} unique indexed files). Reflects what <b>claude-indexing</b> walked; "
              f"some app caches / system dirs were skipped at index time. "
              + (f"{commafy(dup_rows)} duplicate rows (from index --resume appends) de-duplicated. " if dup_rows else "")
              + (f"{commafy(bad_rows)} malformed catalog rows skipped. " if bad_rows else "")
              + f"Sizes are on-disk logical bytes. Built by <b>claude-data-migration</b>.</p>")

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Drive Map &amp; Statistics - claude-data-migration</title>
<style>
:root{{--bg:#0f1419;--panel:#171c24;--panel2:#1d242e;--line:#2a323d;--txt:#e6edf3;
  --muted:#8b97a5;--accent:#4f8cff;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--txt);
  font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}}
a{{color:var(--accent);text-decoration:none}} a:hover{{text-decoration:underline}}
header{{padding:26px 28px 14px;border-bottom:1px solid var(--line);position:sticky;top:0;
  background:linear-gradient(180deg,#0f1419,#0f1419f0);backdrop-filter:blur(4px);z-index:5}}
h1{{margin:0 0 4px;font-size:22px}} h2{{font-size:19px;margin:0}} h3{{font-size:13px;
  text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:0 0 10px}}
.wrap{{padding:22px 28px;max-width:1500px;margin:0 auto}}
.nav{{margin-top:10px;font-size:13px;color:var(--muted)}} .nav a{{margin-right:12px;font-weight:600}}
.muted{{color:var(--muted)}} .small{{font-size:12px}} code{{background:#0c0f14;padding:1px 5px;border-radius:4px}}
.tiles{{display:grid;grid-template-columns:repeat(8,1fr);gap:10px;margin:16px 0}}
.tiles.big{{grid-template-columns:repeat(4,1fr);max-width:760px}}
@media(max-width:1100px){{.tiles{{grid-template-columns:repeat(4,1fr)}}}}
.tile{{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}}
.tv{{font-size:18px;font-weight:700}} .tl{{font-size:11px;color:var(--muted);margin-top:2px}}
.drive{{margin:34px 0;padding-top:8px;border-top:1px solid var(--line)}}
.dhead{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}}
.dshare{{font-size:13px;color:var(--muted);font-weight:400;margin-left:8px}}
.dctrl{{display:flex;gap:8px;align-items:center}}
.filter{{background:var(--panel2);border:1px solid var(--line);color:var(--txt);border-radius:7px;
  padding:6px 10px;width:240px;font-size:12px}}
button{{background:var(--panel2);border:1px solid var(--line);color:var(--txt);border-radius:7px;
  padding:6px 10px;font-size:12px;cursor:pointer}} button:hover{{border-color:var(--accent)}}
.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:14px 0}}
.grid3{{display:grid;grid-template-columns:1fr 1fr 1fr;gap:14px;margin:14px 0}}
@media(max-width:1000px){{.grid2,.grid3{{grid-template-columns:1fr}}}}
.panel{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line);vertical-align:middle}}
th{{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.03em}}
td.num,th.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
.mono{{font-family:ui-monospace,"Cascadia Code",Consolas,monospace;font-size:12px}}
.path{{word-break:break-all;color:#c4cdd6}}
.dot{{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:7px;vertical-align:middle}}
.bar{{display:inline-block;width:90px;height:8px;background:#0c0f14;border-radius:4px;overflow:hidden;
  vertical-align:middle;margin-right:6px}}
.bar .fill{{display:block;height:100%}}
.barcell{{white-space:nowrap}} .pct{{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}}
.cat td.k,.mini td.k{{white-space:nowrap}}
.years{{display:flex;align-items:flex-end;gap:3px;height:84px;overflow-x:auto}}
.yc{{display:flex;flex-direction:column;align-items:center;justify-content:flex-end;min-width:16px}}
.yb{{width:12px;background:linear-gradient(180deg,#4f8cff,#2c5fb3);border-radius:2px 2px 0 0}}
.yl{{font-size:9px;color:var(--muted);margin-top:3px}}
.treepanel ul{{list-style:none;margin:0;padding-left:16px}}
.tree{{padding-left:0 !important}}
.tree li{{margin:1px 0;border-left:1px solid var(--line);padding-left:10px}}
.tree>li{{border-left:none;padding-left:0}}
details>summary{{cursor:pointer;padding:2px 4px;border-radius:6px;list-style:none}}
details>summary::-webkit-details-marker{{display:none}}
details>summary:before{{content:"\\25B8";color:var(--muted);display:inline-block;width:14px;
  transition:transform .12s}}
details[open]>summary:before{{transform:rotate(90deg)}}
summary:hover{{background:var(--panel2)}}
.leaf{{padding:2px 4px 2px 18px}} .leaf:before{{content:"";}}
.fn{{font-weight:600}} .meta{{color:var(--muted);font-size:12px;margin-left:4px}}
.more{{color:var(--muted);font-size:12px;padding:2px 4px 2px 18px;font-style:italic}}
.hide{{display:none !important}}
footer{{padding:18px 28px 40px;color:var(--muted);font-size:12px;border-top:1px solid var(--line)}}
.tabbar{{display:flex;gap:6px;margin-top:12px}}
.tab{{font-size:13px;font-weight:600;padding:8px 16px;border-radius:9px 9px 0 0;
  border:1px solid var(--line);border-bottom:none;background:var(--panel);color:var(--muted)}}
.tab.active{{background:var(--panel2);border-color:var(--accent);color:#fff}}
.pane[hidden]{{display:none}}
.searchbar{{display:flex;gap:8px;margin:14px 0}}
.searchbar input{{flex:1;background:var(--panel2);border:1px solid var(--line);color:var(--txt);
  border-radius:9px;padding:11px 13px;font-size:15px}}
.searchbar input:focus{{outline:none;border-color:var(--accent)}}
#go{{padding:11px 22px;font-size:14px;font-weight:600;background:var(--accent);
  border-color:var(--accent);color:#fff;border-radius:9px}}
#search-results ul{{list-style:none;margin:0;padding-left:16px}}
#search-results>ul{{padding-left:0}}
#search-results li{{margin:1px 0;border-left:1px solid var(--line);padding-left:10px}}
#search-results>ul>li{{border-left:none;padding-left:0}}
.sfiles{{margin:4px 0 10px 18px;padding:6px 0 6px 12px;border-left:2px solid var(--accent)}}
.sfile{{padding:5px 0;border-bottom:1px solid var(--line)}}
.snip{{color:var(--muted);font-size:12px;margin:2px 0;word-break:break-word}}
.snip mark{{background:transparent;color:var(--accent);font-weight:700}}
.spath{{color:#7f8b99;font-size:11px;word-break:break-all}}
.cp{{font-size:10px;padding:2px 8px;margin-left:6px;color:var(--muted)}}
.cp.ok{{color:#2ecc71;border-color:#2ecc71}}
.help-tbl{{margin-top:6px}} .help-tbl td{{padding:5px 10px;font-size:13px}}
.help-tbl td:first-child{{white-space:nowrap;width:1%}}
.ex{{font-family:ui-monospace,Consolas,monospace;background:#0c0f14;padding:1px 7px;
  border-radius:4px;color:#cfe0ff;white-space:nowrap}}
.snotice{{padding:16px 18px;border:1px dashed var(--line);border-radius:10px;color:var(--muted)}}
.snotice code{{color:#cfe0ff}}
</style></head>
<body>
<header>
  <h1>Drive Map &amp; Statistics</h1>
  <div class="muted small">File-system tree, analytics &amp; full-text search across all indexed drives &middot; generated {esc(generated)}</div>
  <div class="tabbar">
    <button class="tab active" data-pane="pane-map">&#128506; Drive Map</button>
    <button class="tab" data-pane="pane-search">&#128269; Search</button>
  </div>
  <div class="nav" id="map-nav"><b>Jump to drive:</b> {nav}</div>
</header>
<div id="pane-map" class="pane">
<div class="wrap">
  <section>
    <h2>All drives</h2>
    {overall_tiles}
    <div class="grid2">
      <div class="panel"><h3>File types across everything (by category)</h3>{cat_bars(g_cat_c, g_cat_b, g_files, g_bytes)}</div>
      <div class="panel"><h3>Language mix across everything</h3>{simple_bars(g_lang, g_files, {'en':'#4f8cff','vi':'#e74c3c','mixed':'#9b59b6','und':'#7a8290'})}</div>
    </div>
    {caveat}
  </section>
  {''.join(sections)}
</div>
<footer>claude-data-migration &middot; per-drive report built in one streaming pass over the
  claude-indexing catalog &middot; pure-stdlib Python, self-contained HTML.</footer>
</div><!-- /pane-map -->
<div id="pane-search" class="pane" hidden>
<div class="wrap">
  <h2>Search the index</h2>
  <div class="muted small">Full-text search over file <b>names</b>, <b>paths</b> and extracted/OCR'd <b>content</b> of every indexed file (powered by the claude-indexing SQLite FTS5 index). Matches are drawn as a folder tree you can expand to navigate.</div>
  <div class="searchbar">
    <input id="q" type="text" autocomplete="off" spellcheck="false"
      placeholder="search terms…   e.g.   wind tunnel   ·   aerodi*   ·   &quot;vertical wind tunnel&quot;   ·   invoice + 2024">
    <button id="go">Search</button>
  </div>
  <div id="search-status" class="muted small"></div>
  <div id="search-results"></div>
  <details class="panel" open style="margin-top:18px">
    <summary><b>How to search</b></summary>
    <table class="help-tbl"><tbody>
      <tr><td><span class="ex">wind tunnel</span></td><td>both words required (AND) — same as <span class="ex">wind &amp; tunnel</span>, <span class="ex">wind + tunnel</span>, <span class="ex">wind AND tunnel</span></td></tr>
      <tr><td><span class="ex">aerodium | ifly</span></td><td>either word (OR) — same as <span class="ex">aerodium OR ifly</span></td></tr>
      <tr><td><span class="ex">tunnel -steam</span></td><td>has <b>tunnel</b> but <b>not</b> steam — same as <span class="ex">tunnel NOT steam</span></td></tr>
      <tr><td><span class="ex">"vertical wind tunnel"</span></td><td>the <b>exact phrase</b> (use quotation marks)</td></tr>
      <tr><td><span class="ex">aerodi*</span></td><td><b>prefix / starts-with</b> — matches aerodi<i>um</i>, aerodi<i>ve</i>, …</td></tr>
      <tr><td><span class="ex">*</span> &nbsp;or empty</td><td><b>everything</b> — the busiest folders (the full tree lives on the <b>Drive Map</b> tab)</td></tr>
    </tbody></table>
    <p class="muted small" style="margin:8px 10px 2px">
      Searches are always <b>case-insensitive</b> and <b>accent-insensitive</b> — <span class="ex">ngan hang</span> matches <span class="ex">ngân hàng</span>.
      <b>Word stems</b> are matched via the index, so a base word like <span class="ex">launder</span> also finds <i>laundering</i> / <i>laundered</i>.
      Operators combine, e.g. <span class="ex">"wind tunnel" + ifly -valorant</span>. Expand a folder and click <b>files</b> to list its matching files; <b>copy</b> grabs a path for Explorer.
    </p>
  </details>
</div>
</div>
<script>
function setAll(id, open){{
  document.querySelectorAll('#'+id+' details').forEach(function(d){{d.open=open;}});
}}
function filterTree(input, id){{
  var q = input.value.trim().toLowerCase();
  var root = document.getElementById(id);
  var lis = root.querySelectorAll('li');
  if(!q){{ lis.forEach(function(li){{ li.classList.remove('hide'); }}); return; }}
  function ownName(li){{
    var s = li.querySelector(':scope > details > summary .fn') || li.querySelector(':scope > .fn');
    return (s ? s.textContent : (li.textContent || '')).toLowerCase();
  }}
  lis.forEach(function(li){{ li.classList.add('hide'); }});
  lis.forEach(function(li){{
    if(ownName(li).indexOf(q) === -1) return;          // match on the folder's own name
    li.classList.remove('hide');                       // show the match...
    var dt = li.querySelector(':scope > details'); if(dt) dt.open = true;
    li.querySelectorAll('li').forEach(function(c){{ c.classList.remove('hide'); }}); // ...and its subtree
    var p = li.parentElement;                          // ...and every ancestor branch
    while(p && p !== root){{
      if(p.tagName === 'LI'){{
        p.classList.remove('hide');
        var pd = p.querySelector(':scope > details'); if(pd) pd.open = true;
      }}
      p = p.parentElement;
    }}
  }});
}}
</script>
<script>{PAGE_JS}</script>
</body></html>"""


def render_summary_json(drives: dict, generated: str) -> dict:
    out = {"generated": generated, "drives": {}, "totals": {}}
    g_files = g_bytes = 0
    for d in sorted(drives.values(), key=lambda x: x.bytes, reverse=True):
        st = d.stats()
        g_files += d.n; g_bytes += d.bytes
        out["drives"][d.name] = {
            "files": d.n, "bytes": d.bytes, "folders": st["folders"], "file_types": st["exts"],
            "mean_bytes": int(st["mean"]), "median_bytes": st["median"], "p90_bytes": st["p90"],
            "max_bytes": st["max"], "min_bytes": st["min"],
            "by_category": {c: [d.cat_c[c], d.cat_b[c]] for c in d.cat_c},
            "top_ext": d.ext_c.most_common(15),
            "languages": dict(d.lang_c),
            "extraction": dict(d.meth_c),
            "top_level_folders": [[f, d.top1_c[f], d.top1_b[f]] for f, _ in d.top1_b.most_common(20)],
            "largest": [[p, s] for s, p in d.largest()],
        }
    out["totals"] = {"drives": len(drives), "files": g_files, "bytes": g_bytes}
    return out


# ---------------------------------------------------------------------------
# Plain-text tree (a readable companion to the HTML; easy to paste/diff)
# ---------------------------------------------------------------------------
def render_text_tree(drive: Drive, levels: int, topk: int, max_lines: int = 1500) -> str:
    out = [f"{drive.name}\\  ({drive.tree['c']:,} files, {hsize(drive.tree['b'])})"]
    state = {"n": 0}

    def walk(node, prefix, depth):
        items = sorted(node["ch"].items(), key=lambda kv: kv[1]["b"], reverse=True)
        shown = items[:topk]
        rest = items[topk:]
        total = len(shown) + (1 if rest else 0)
        for i, (name, ch) in enumerate(shown):
            if state["n"] >= max_lines:
                out.append(prefix + "└─ [truncated]")
                return
            last = (i == total - 1)
            conn = "└─ " if last else "├─ "
            pct = 100.0 * ch["b"] / drive.bytes if drive.bytes else 0
            out.append(f"{prefix}{conn}{name}  ({ch['c']:,} files, {hsize(ch['b'])}, {pct:.1f}%)")
            state["n"] += 1
            if depth > 1 and ch["ch"]:
                walk(ch, prefix + ("   " if last else "│  "), depth - 1)
        if rest:
            rc = sum(c["c"] for _, c in rest)
            rb = sum(c["b"] for _, c in rest)
            out.append(f"{prefix}└─ (+{len(rest):,} more folders, {rc:,} files, {hsize(rb)})")
            state["n"] += 1

    walk(drive.tree, "", levels)
    return "\n".join(out)


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Per-drive file-system tree + stats HTML report "
                                             "from a claude-indexing catalog.csv")
    ap.add_argument("--catalog", default=os.path.join(default_index_dir(), "catalog.csv"),
                    help="path to catalog.csv (default: $CDM_INDEX_DIR or %SystemDrive%\\index_out\\catalog.csv)")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "report"),
                    help="output directory (default: <repo>/report)")
    ap.add_argument("--tree-depth", type=int, default=4, help="folder levels below each drive root (default 4)")
    ap.add_argument("--top-children", type=int, default=20, help="max sub-folders shown per folder, by size (default 20)")
    ap.add_argument("--max-nodes", type=int, default=2500, help="max tree nodes rendered per drive (default 2500)")
    ap.add_argument("--top-ext", type=int, default=20, help="top extensions listed per drive (default 20)")
    ap.add_argument("--top-largest", type=int, default=20, help="largest files listed per drive (default 20)")
    ap.add_argument("--limit", type=int, default=0, help="only read the first N rows (for quick testing; 0 = all)")
    ap.add_argument("--no-dedup", action="store_true", help="keep duplicate paths (claude-index --resume can append repeats)")
    ap.add_argument("--generated", default="", help="override the generation timestamp string (kept reproducible)")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.catalog):
        sys.exit(f"ERROR: catalog not found: {args.catalog}\n"
                 f"Build it first with claude-indexing (index-all-drives.ps1) or pass --catalog.")

    generated = args.generated or dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    print(f"Reading {args.catalog} ...", file=sys.stderr)
    drives, bad, dups = load(args.catalog, args.tree_depth, args.top_largest,
                             args.limit or None, dedup=not args.no_dedup)
    if not drives:
        sys.exit("ERROR: no rows parsed from catalog.")
    os.makedirs(args.out, exist_ok=True)

    html_doc = render_html(drives, args, generated, bad, dups)
    html_path = os.path.join(args.out, "drive-report.html")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(html_doc)
    # convenience: opening the folder root redirects to the report
    with open(os.path.join(args.out, "index.html"), "w", encoding="utf-8") as fh:
        fh.write('<!doctype html><meta charset="utf-8">'
                 '<meta http-equiv="refresh" content="0; url=drive-report.html">'
                 '<title>Drive report</title><a href="drive-report.html">Open the drive report</a>')

    summary = render_summary_json(drives, generated)
    json_path = os.path.join(args.out, "summary.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    # plain-text tree companion (readable / pasteable / diff-able)
    txt_depth = min(args.tree_depth, 3)
    txt_top = min(args.top_children, 15)
    txt_parts = [f"DRIVE FILE-SYSTEM TREES  (generated {generated})",
                 f"folders to depth {txt_depth}, top {txt_top} sub-folders per folder by size; "
                 f"{sum(d.n for d in drives.values()):,} files / {hsize(sum(d.bytes for d in drives.values()))} total", ""]
    for d in sorted(drives.values(), key=lambda x: x.bytes, reverse=True):
        txt_parts.append(render_text_tree(d, txt_depth, txt_top))
        txt_parts.append("")
    txt_path = os.path.join(args.out, "drive-tree.txt")
    with open(txt_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(txt_parts))

    tf = sum(d.n for d in drives.values()); tb = sum(d.bytes for d in drives.values())
    extra = f"  ({dups:,} dup rows de-duplicated)" if dups else ""
    print(f"OK  {len(drives)} drives  {tf:,} unique files  {hsize(tb)}{extra}", file=sys.stderr)
    print(f"    HTML  -> {html_path}  ({os.path.getsize(html_path)/1024:.0f} KB)", file=sys.stderr)
    print(f"    JSON  -> {json_path}", file=sys.stderr)
    print(f"    TREE  -> {txt_path}  (plain-text)", file=sys.stderr)
    for d in sorted(drives.values(), key=lambda x: x.bytes, reverse=True):
        st = d.stats()
        print(f"    {d.name}  {d.n:>9,} files  {hsize(d.bytes):>10}  "
              f"{st['folders']:>7,} folders  {st['exts']:>4} types", file=sys.stderr)


if __name__ == "__main__":
    main()
