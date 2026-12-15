"""
chartae - reads highlights and comments already embedded in a PDF's own
annotations, and shows them as a list. It does not create or edit
annotations itself. It also looks up bibliographic metadata for each PDF
via OpenAlex and lets you edit/correct it.

The first time chartae sees a PDF (opened via the app's "Open PDF" button,
or passed on the command line) it copies it into a user-chosen data folder,
keyed by a SHA-256 hash of its content, and reads from that copy from then
on. Your original file is never modified or written to. Because the copy
is keyed by content, moving or renaming the original never breaks
anything - chartae just re-hashes and finds the same library copy. Every
PDF chartae has imported shows up in the in-app library panel so you can
switch between them without relaunching.

Usage:
    python main.py                    # start empty, open a PDF from the app
    python main.py /path/to/file.pdf  # start with a PDF already open
"""
import os
import re
import sys
import json
import asyncio
import colorsys
import hashlib
import copy
import datetime
import functools
import shutil
import signal
import subprocess
import socket
import threading
import unicodedata
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import requests
import pymupdf as fitz  # PyMuPDF (import name is being renamed upstream from `fitz`)
from fastapi import FastAPI, UploadFile, File
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

# the launcher's --port sets CHARTAE_PORT
PORT = int(os.environ.get("CHARTAE_PORT", "8242"))
CONFIG_PATH = Path.home() / ".config" / "chartae" / "config.json"
# the page's own settings (theme, text size, zoom, open tabs, ...), kept per
# user next to config.json rather than in the browser
SETTINGS_PATH = CONFIG_PATH.parent / "settings.json"
DEFAULT_DATA_DIR = Path.home() / "chartae"  # suggested library folder on first setup (config.json itself stays in ~/.config/chartae)
OPENALEX_URL = "https://api.openalex.org/works"
CROSSREF_URL = "https://api.crossref.org/works"

STATIC_DIR = Path(__file__).parent / "static"
@asynccontextmanager
async def lifespan(app):
    _schedule_stop(STARTUP_GRACE)  # stop if no tab ever connects (see /api/alive)
    data_dir = get_data_dir()
    if data_dir is not None:
        try:
            repair_library_filenames(data_dir)
        except Exception as e:
            print(f"chartae: filename repair failed: {e}", file=sys.stderr)
        threading.Thread(target=normalize_library_colors_once, args=(data_dir,), daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan)

# Changes to a library PDF (highlights, colors, comments) and the manifest
# entry that goes with them are made one at a time, as they were when these
# endpoints ran on the event loop - but in a worker thread, so the page's
# other requests (switching tabs, loading lists) aren't held up meanwhile.
_pdf_edit_lock = threading.Lock()


def one_pdf_edit_at_a_time(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _pdf_edit_lock:
            return fn(*args, **kwargs)
    return wrapper

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Only answer requests made to chartae itself. Checking Host stops DNS
# rebinding (another site pointing its own domain at 127.0.0.1 to read the
# API as if it were the app); checking Origin on changes stops other sites
# submitting forms or uploads to it from the browser.
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}


@app.middleware("http")
async def only_from_chartae(request, call_next):
    if request.headers.get("host", "") not in ALLOWED_HOSTS:
        return Response("Forbidden host", status_code=403)
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin is not None and origin not in ALLOWED_ORIGINS:
        return Response("Forbidden origin", status_code=403)
    return await call_next(request)

# The PDF the app is currently showing. Starts as whatever was passed on
# the command line (imported lazily, once a data dir exists) and can
# change at any time via /api/open (upload) or /api/select (library).
PENDING_CLI_PATH: Optional[Path] = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None
CURRENT_HASH: Optional[str] = None

EMPTY_METADATA = {
    "found": False, "type": "", "title": "", "authors": [], "year": "", "journal": "",
    "doi": "", "volume": "", "issue": "", "first_page": "", "last_page": "",
    "editors": [], "publisher": "", "edition": "", "isbn": "", "url": "", "report_number": "",
    "openalex_id": "", "apa": "", "bibtex": "",
}

# The four citation shapes we know how to build. Anything else (dissertations,
# preprints, datasets, proceedings papers, ...) falls back to "article", which
# is the closest generic academic-work template.
KNOWN_TYPES = {"article", "book", "chapter", "report"}


def normalize_type(raw_type: str) -> str:
    t = (raw_type or "").lower()
    if not t:
        return ""
    if "chapter" in t:
        return "chapter"
    if t in ("book", "monograph", "edited-book", "reference-book"):
        return "book"
    if "report" in t:
        return "report"
    return "article"


# ---------- config (fixed location, points at the user-chosen data dir) ----------

def load_config() -> Optional[dict]:
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text())
    return None


def save_config(data_dir: Optional[str] = None, **extra):
    """Update config.json: the data folder and/or other keys (an empty value removes one)."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    cfg = load_config() or {}
    if data_dir is not None:
        cfg["data_dir"] = data_dir
    for k, v in extra.items():
        if v:
            cfg[k] = v
        else:
            cfg.pop(k, None)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


def _openalex_request(url: str, params: Optional[dict] = None, **kw):
    """requests.get for OpenAlex, with the user's API key (Settings) when one
    is saved: without one, OpenAlex gives every user of an IP address one
    small shared daily budget."""
    params = dict(params or {})
    key = ((load_config() or {}).get("openalex_api_key") or "").strip()
    if key:
        params["api_key"] = key
    return requests.get(url, params=params, **kw)


def load_settings() -> Optional[dict]:
    """The page's saved settings, or None if there's no settings file yet."""
    try:
        data = json.loads(SETTINGS_PATH.read_text())
    except FileNotFoundError:
        return None
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def get_data_dir() -> Optional[Path]:
    cfg = load_config()
    if not cfg or not cfg.get("data_dir"):
        return None
    return Path(cfg["data_dir"]).expanduser()


def ensure_dirs(data_dir: Path):
    (data_dir / "library").mkdir(parents=True, exist_ok=True)
    manifest_path = data_dir / "manifest.json"
    if not manifest_path.exists():
        manifest_path.write_text("{}")
    folders_path = data_dir / "folders.json"
    if not folders_path.exists():
        folders_path.write_text("[]")


def load_manifest(data_dir: Path) -> dict:
    return json.loads((data_dir / "manifest.json").read_text())


def save_manifest(data_dir: Path, manifest: dict):
    (data_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))


def remember_openalex_ids(data_dir: Path, found: dict):
    """Save the OpenAlex ids found for library PDFs ({hash: "W123..."}), so
    later lookups go straight to the work instead of searching by DOI or
    title again. A PDF whose id is already set is left alone."""
    found = {h: w.rstrip("/").rsplit("/", 1)[-1] for h, w in found.items() if w}
    found = {h: w for h, w in found.items() if re.fullmatch(r"W\d+", w)}
    if not found:
        return
    try:
        manifest = load_manifest(data_dir)
        changed = False
        for h, w in found.items():
            meta = (manifest.get(h) or {}).get("metadata")
            if meta is not None and not meta.get("openalex_id"):
                meta["openalex_id"] = "https://openalex.org/" + w
                changed = True
        if changed:
            save_manifest(data_dir, manifest)
    except Exception:
        pass


# ---------- folders (a purely logical grouping layer over the library) ----------
# A PDF's on-disk location under data_dir/library never changes because of
# folders - "folder" is just a string field on its manifest entry (e.g.
# "Research/Maker Ed"), and folders.json separately tracks which folder
# paths exist so an empty folder still shows up in the sidebar.

FOLDER_SEP = "/"


def normalize_folder_path(path: Optional[str]) -> str:
    """Clean a folder path: strips whitespace, collapses empty/duplicate
    slash segments. Returns "" for root (no folder)."""
    if not path:
        return ""
    parts = [p.strip() for p in path.split(FOLDER_SEP)]
    return FOLDER_SEP.join(p for p in parts if p)


def folder_ancestors(path: str) -> list:
    """Every ancestor of `path`, root-first, including `path` itself -
    e.g. "Research/Maker Ed" -> ["Research", "Research/Maker Ed"]."""
    if not path:
        return []
    parts = path.split(FOLDER_SEP)
    return [FOLDER_SEP.join(parts[:i + 1]) for i in range(len(parts))]


def load_folders(data_dir: Path) -> list:
    path = data_dir / "folders.json"
    if not path.exists():
        return []
    return json.loads(path.read_text())


def save_folders(data_dir: Path, folders: list):
    (data_dir / "folders.json").write_text(json.dumps(sorted(set(folders)), indent=2))


# Archived folders: archived_folders.json lists the folders archived whole
# (each with everything under it). Their PDFs carry "archived": true too, so
# a folder's path and its documents stay as they were and restoring puts
# everything back where it was.
def load_archived_folders(data_dir: Path) -> list:
    path = data_dir / "archived_folders.json"
    try:
        return json.loads(path.read_text()) if path.exists() else []
    except Exception:
        return []


def save_archived_folders(data_dir: Path, folders: list):
    path = data_dir / "archived_folders.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(sorted(set(folders)), indent=2, ensure_ascii=False))
    tmp.replace(path)


def folder_is_under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + FOLDER_SEP)


def all_folder_paths(data_dir: Path, manifest: Optional[dict] = None) -> list:
    """Explicit folders plus anything implicitly referenced by a PDF's
    folder field (and its ancestors), so a folder always shows up even
    if folders.json is missing an entry for it."""
    folders = set(load_folders(data_dir))
    manifest = manifest if manifest is not None else load_manifest(data_dir)
    for entry in manifest.values():
        folders.update(folder_ancestors(normalize_folder_path(entry.get("folder"))))
    return sorted(folders)


# ---------- bibliographic metadata: lookup, citations, filename ----------

def _largest_font_text(page) -> str:
    """The title is reliably the biggest text near the top of the page,
    which survives running headers/footers and multi-line titles better
    than 'first line of text' does."""
    d = page.get_text("dict")
    lines = []
    for block in d.get("blocks", []):
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            sizes = [s.get("size", 0) for s in spans]
            text = "".join(s.get("text", "") for s in spans).strip()
            if text and sizes:
                lines.append((max(sizes), text))
    if not lines:
        return ""
    max_size = max(sz for sz, _ in lines)
    threshold = max_size - 0.5
    top_lines = [text for sz, text in lines if sz >= threshold]
    return " ".join(top_lines[:3]).strip()


def title_candidates(pdf_path: Path) -> list:
    """Several independent guesses at the title, checked in this order:
    the PDF's own embedded metadata title, then the largest-font text and
    the first substantial text line on each of the first two pages (title
    pages occasionally aren't page 1). Deduplicated, capped at 5."""
    doc = fitz.open(pdf_path)
    candidates = []
    try:
        meta_title = (doc.metadata or {}).get("title", "").strip()
        if meta_title and len(meta_title) > 8 and not meta_title.lower().endswith(".pdf"):
            candidates.append(meta_title)

        for page_index in (0, 1):
            if page_index >= len(doc):
                break
            page = doc[page_index]
            big = _largest_font_text(page)
            if big and len(big) > 8:
                candidates.append(big)
            for line in page.get_text().splitlines():
                line = line.strip()
                if len(line) > 15:
                    candidates.append(line)
                    break
    finally:
        doc.close()

    seen, unique = set(), []
    for c in candidates:
        key = c.lower()
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique[:5]


def openalex_lookup(query_text: str) -> Optional[dict]:
    if not query_text:
        return None
    try:
        resp = _openalex_request(OPENALEX_URL, params={"search": query_text, "per_page": 1}, timeout=8)
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return results[0] if results else None
    except Exception:
        return None


def crossref_lookup(query_text: str) -> Optional[dict]:
    """Fallback used only when OpenAlex finds nothing. Crossref is
    authoritative for DOI-registered journal/conference content but
    doesn't cover preprints as well, hence the ordering."""
    if not query_text:
        return None
    try:
        resp = requests.get(CROSSREF_URL, params={"query.bibliographic": query_text, "rows": 1}, timeout=8)
        resp.raise_for_status()
        items = resp.json().get("message", {}).get("items", [])
        return items[0] if items else None
    except Exception:
        return None


def clean_doi(doi: str) -> str:
    """Strip a leading https://doi.org/ or dx.doi.org/, if present, so a
    pasted URL and a bare DOI both work as input."""
    doi = (doi or "").strip()
    return re.sub(r'^https?://(dx\.)?doi\.org/', '', doi, flags=re.I)


def openalex_lookup_by_doi(doi: str) -> Optional[dict]:
    """Exact lookup by DOI - far more reliable than a fuzzy title search
    when a DOI is actually known."""
    doi = clean_doi(doi)
    if not doi:
        return None
    try:
        resp = _openalex_request(f"{OPENALEX_URL}/https://doi.org/{doi}", timeout=8)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None


def crossref_lookup_by_doi(doi: str) -> Optional[dict]:
    doi = clean_doi(doi)
    if not doi:
        return None
    try:
        resp = requests.get(f"{CROSSREF_URL}/{doi}", timeout=8)
        if resp.status_code == 200:
            return resp.json().get("message")
    except Exception:
        pass
    return None


def crossref_lookup_by_isbn(isbn: str) -> Optional[dict]:
    isbn = re.sub(r"[-\s]", "", isbn or "")
    if not isbn:
        return None
    try:
        resp = requests.get(CROSSREF_URL, params={"filter": f"isbn:{isbn}", "rows": 1}, timeout=8)
        resp.raise_for_status()
        items = resp.json().get("message", {}).get("items", [])
        return items[0] if items else None
    except Exception:
        return None


DOI_RE = re.compile(r'\b10\.\d{4,9}/[^\s"\'<>]+', re.I)
ISBN_RE = re.compile(r'ISBN[-\s]*(?:13|10)?[:\s]*((?:97[89][-\s]?)?(?:\d[-\s]?){9}[\dXx])', re.I)


def _first_two_pages_text(pdf_path: Path) -> str:
    doc = fitz.open(pdf_path)
    try:
        text = ""
        for i in range(min(2, len(doc))):
            text += doc[i].get_text() + "\n"
        return text
    finally:
        doc.close()


def extract_doi_from_pdf(pdf_path: Path, page_text: Optional[str] = None) -> str:
    text = page_text if page_text is not None else _first_two_pages_text(pdf_path)
    m = DOI_RE.search(text)
    return m.group(0).rstrip(".,;)") if m else ""


def extract_isbn_from_pdf(pdf_path: Path, page_text: Optional[str] = None) -> str:
    text = page_text if page_text is not None else _first_two_pages_text(pdf_path)
    m = ISBN_RE.search(text)
    return re.sub(r"[-\s]", "", m.group(1)) if m else ""


def metadata_from_openalex(work: dict) -> dict:
    authors = [
        a["author"]["display_name"]
        for a in (work.get("authorships") or [])
        if a.get("author") and a["author"].get("display_name")
    ]
    primary_location = work.get("primary_location") or {}
    source = primary_location.get("source") or {}
    biblio = work.get("biblio") or {}
    url = primary_location.get("landing_page_url") or (work.get("open_access") or {}).get("oa_url") or ""
    meta = dict(EMPTY_METADATA)
    meta.update({
        "found": True,
        "type": normalize_type(work.get("type")),
        "title": work.get("display_name") or work.get("title") or "",
        "authors": authors,
        "year": work.get("publication_year") or "",
        "journal": source.get("display_name") or "",
        "doi": work.get("doi") or "",
        "volume": biblio.get("volume") or "",
        "issue": biblio.get("issue") or "",
        "first_page": biblio.get("first_page") or "",
        "last_page": biblio.get("last_page") or "",
        "publisher": source.get("host_organization_name") or "",
        "url": url,
        "openalex_id": work.get("id") or "",
    })
    return meta


def metadata_from_crossref(item: dict) -> dict:
    titles = item.get("title") or []
    authors = []
    for a in item.get("author", []) or []:
        name = " ".join(p for p in [a.get("given"), a.get("family")] if p)
        if name:
            authors.append(name)
    editors = []
    for e in item.get("editor", []) or []:
        name = " ".join(p for p in [e.get("given"), e.get("family")] if p)
        if name:
            editors.append(name)
    year = ""
    for date_field in ("published-print", "published-online", "published", "issued"):
        parts = (item.get(date_field) or {}).get("date-parts")
        if parts and parts[0]:
            year = parts[0][0]
            break
    journals = item.get("container-title") or []
    pages = item.get("page") or ""
    first_page, last_page = "", ""
    if "-" in pages:
        first_page, last_page = pages.split("-", 1)
    elif pages:
        first_page = pages
    isbns = item.get("ISBN") or []
    meta = dict(EMPTY_METADATA)
    meta.update({
        "found": True,
        "type": normalize_type(item.get("type")),
        "title": titles[0] if titles else "",
        "authors": authors,
        "editors": editors,
        "year": year,
        "journal": journals[0] if journals else "",
        "doi": item.get("DOI") or "",
        "volume": item.get("volume") or "",
        "issue": item.get("issue") or "",
        "first_page": first_page,
        "last_page": last_page,
        "publisher": item.get("publisher") or "",
        "edition": item.get("edition-number") or "",
        "isbn": isbns[0] if isbns else "",
        "url": item.get("URL") or "",
        "openalex_id": "",
    })
    return meta


def _apa_author(name: str) -> str:
    parts = name.strip().split()
    if not parts:
        return name
    last = parts[-1]
    # Lowercase particles ("do", "da", "de", "dos", "e", "van", "von", ...) are
    # not given names, so they get no initial: "Teresa Margarida Calado do
    # Monte" -> "Monte, T.M.C." rather than "Monte, T.M.C.d."
    initials = "".join(f"{p[0]}." for p in parts[:-1] if p and not p.islower())
    return f"{last}, {initials}" if initials else last


def _apa_authors(authors: list) -> str:
    formatted = [_apa_author(a) for a in authors if a]
    if not formatted:
        return ""
    if len(formatted) == 1:
        return formatted[0]
    if len(formatted) == 2:
        return f"{formatted[0]}, & {formatted[1]}"
    return ", ".join(formatted[:-1]) + f", & {formatted[-1]}"


def build_apa(meta: dict) -> str:
    if not (meta.get("title") or meta.get("authors")):
        return ""
    kind = normalize_type(meta.get("type")) or "article"
    title = meta.get("title") or "Untitled"
    year_part = f"({meta.get('year') or 'n.d.'})."
    authors_str = _apa_authors(meta.get("authors") or [])
    author_part = (authors_str if authors_str.endswith(".") else authors_str + ".") if authors_str else ""
    publisher = meta.get("publisher") or ""

    if kind == "book":
        title_part = title
        if meta.get("edition"):
            title_part += f" ({meta['edition']} ed.)"
        parts = [author_part, year_part, title_part + ".", (publisher + "." if publisher else "")]

    elif kind == "chapter":
        editors_str = _apa_authors(meta.get("editors") or [])
        editor_part = f"In {editors_str} (Ed.), " if editors_str else "In "
        book_title = meta.get("journal") or ""
        pages = f" (pp. {meta['first_page']}-{meta['last_page']})" if meta.get("first_page") and meta.get("last_page") else ""
        book_part = f"{editor_part}{book_title}{pages}." if book_title else ""
        parts = [author_part, year_part, title + ".", book_part, (publisher + "." if publisher else "")]

    elif kind == "report":
        title_part = title
        if meta.get("report_number"):
            title_part += f" (Report No. {meta['report_number']})"
        parts = [author_part, year_part, title_part + ".", (publisher + "." if publisher else ""), meta.get("url") or ""]

    else:  # article / anything unrecognized
        parts = [author_part, year_part, title + "."]
        journal = meta.get("journal")
        if journal:
            j = journal
            if meta.get("volume"):
                j += f", {meta['volume']}"
                if meta.get("issue"):
                    j += f"({meta['issue']})"
            if meta.get("first_page") and meta.get("last_page"):
                j += f", {meta['first_page']}-{meta['last_page']}"
            parts.append(j + ".")
        doi = meta.get("doi")
        if doi:
            parts.append(doi if str(doi).startswith("http") else f"https://doi.org/{doi}")

    return " ".join(p for p in parts if p)


def _citekey(meta: dict) -> str:
    author_last = ""
    if meta.get("authors"):
        author_last = meta["authors"][0].split()[-1]
    key = f"{author_last}{meta.get('year') or ''}".strip() or "ref"
    return re.sub(r"[^A-Za-z0-9]", "", key) or "ref"


BIBTEX_ENTRY_TYPES = {"book": "book", "chapter": "incollection", "report": "techreport"}


def build_bibtex(meta: dict) -> str:
    if not (meta.get("title") or meta.get("authors")):
        return ""
    kind = normalize_type(meta.get("type")) or "article"
    entry_type = BIBTEX_ENTRY_TYPES.get(kind, "article")

    fields = []
    if meta.get("authors"):
        fields.append(f"  author = {{{' and '.join(meta['authors'])}}}")
    if meta.get("editors"):
        fields.append(f"  editor = {{{' and '.join(meta['editors'])}}}")
    if meta.get("title"):
        fields.append(f"  title = {{{meta['title']}}}")
    if meta.get("journal"):
        key = "booktitle" if entry_type == "incollection" else "journal"
        fields.append(f"  {key} = {{{meta['journal']}}}")
    if meta.get("publisher"):
        fields.append(f"  publisher = {{{meta['publisher']}}}")
    if meta.get("edition"):
        fields.append(f"  edition = {{{meta['edition']}}}")
    if meta.get("isbn"):
        fields.append(f"  isbn = {{{meta['isbn']}}}")
    if meta.get("year"):
        fields.append(f"  year = {{{meta['year']}}}")
    if meta.get("volume"):
        fields.append(f"  volume = {{{meta['volume']}}}")
    if meta.get("issue"):
        fields.append(f"  number = {{{meta['issue']}}}")
    elif entry_type == "techreport" and meta.get("report_number"):
        fields.append(f"  number = {{{meta['report_number']}}}")
    if meta.get("first_page") and meta.get("last_page"):
        fields.append(f"  pages = {{{meta['first_page']}-{meta['last_page']}}}")
    if meta.get("doi"):
        fields.append(f"  doi = {{{str(meta['doi']).replace('https://doi.org/', '')}}}")
    if meta.get("url"):
        fields.append(f"  url = {{{meta['url']}}}")
    return f"@{entry_type}{{{_citekey(meta)},\n" + ",\n".join(fields) + "\n}"


def sanitize_filename(name: str) -> str:
    # tabs, line breaks and runs of spaces (common in titles copied from
    # PDFs) become one space: sync tools rename files with control
    # characters (a tab as "%09"), which would lose the PDF
    name = re.sub(r"[\x00-\x1f\x7f\s]+", " ", name or "").strip()
    name = re.sub(r'[\\/:*?"<>|]', "", name).strip()
    if not name:
        name = "untitled.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name


def unique_library_filename(data_dir: Path, desired_name: str, current_path: Optional[Path] = None) -> str:
    """desired_name, or a disambiguated ' (2).pdf' variant, so a new file
    never overwrites a different file that already has that name."""
    library_dir = data_dir / "library"
    stem = desired_name[:-4] if desired_name.lower().endswith(".pdf") else desired_name
    candidate = desired_name
    n = 2
    while True:
        candidate_path = library_dir / candidate
        if not candidate_path.exists() or candidate_path == current_path:
            return candidate
        candidate = f"{stem} ({n}).pdf"
        n += 1


def compute_display_filename(meta: dict, fallback: str) -> str:
    if not (meta.get("title") or meta.get("authors") or meta.get("year")):
        return fallback
    author = meta["authors"][0].split()[-1] if meta.get("authors") else ""
    year = str(meta.get("year") or "")
    title = meta.get("title") or ""
    name = " - ".join(p for p in [", ".join(x for x in [author, year] if x), title] if p)
    return sanitize_filename(name) if name else fallback


MATCH_PRIORITY = {"doi": 0, "isbn": 1, "title": 2, "authors": 3}


def _collect_result(work, mapper, seen_keys: set, results: list, match_method: str, source: str, cap: int = 8):
    if work is None or len(results) >= cap:
        return
    meta = mapper(work)
    key = meta.get("doi") or meta.get("openalex_id") or meta.get("title", "").lower()
    if not key or key in seen_keys:
        return
    seen_keys.add(key)
    meta["apa"] = build_apa(meta)
    meta["bibtex"] = build_bibtex(meta)
    meta["match_method"] = match_method
    meta["source"] = source
    results.append(meta)


def doi_stage(doi: str, seen_keys: set, results: list):
    doi = clean_doi(doi)
    if not doi:
        return
    _collect_result(openalex_lookup_by_doi(doi), metadata_from_openalex, seen_keys, results, "doi", "openalex")
    _collect_result(crossref_lookup_by_doi(doi), metadata_from_crossref, seen_keys, results, "doi", "crossref")


def isbn_stage(isbn: str, seen_keys: set, results: list):
    isbn = (isbn or "").strip()
    if not isbn:
        return
    _collect_result(openalex_lookup(isbn), metadata_from_openalex, seen_keys, results, "isbn", "openalex")
    _collect_result(crossref_lookup_by_isbn(isbn), metadata_from_crossref, seen_keys, results, "isbn", "crossref")


def title_stage(titles: list, seen_keys: set, results: list):
    for t in titles:
        if not t or not t.strip():
            continue
        _collect_result(openalex_lookup(t), metadata_from_openalex, seen_keys, results, "title", "openalex")
        _collect_result(crossref_lookup(t), metadata_from_crossref, seen_keys, results, "title", "crossref")


def authors_stage(authors_text: str, seen_keys: set, results: list):
    authors_text = (authors_text or "").strip()
    if not authors_text:
        return
    _collect_result(openalex_lookup(authors_text), metadata_from_openalex, seen_keys, results, "authors", "openalex")
    _collect_result(crossref_lookup(authors_text), metadata_from_crossref, seen_keys, results, "authors", "crossref")


def staged_metadata_search(doi: str = "", isbn: str = "", titles=None, authors_text: str = "") -> list:
    """Runs every available identifier - DOI, ISBN, Title, Authors -
    against both OpenAlex and Crossref, merges the distinct results
    (nothing is hidden just because an earlier stage found something,
    since a wrongly-extracted DOI shouldn't bury a correct title match),
    and sorts them so exact-identifier matches (DOI/ISBN) come before
    fuzzy title/author matches. Capped at 8 so the list stays scannable."""
    seen_keys, results = set(), []
    doi_stage(doi, seen_keys, results)
    isbn_stage(isbn, seen_keys, results)
    title_stage(titles or [], seen_keys, results)
    authors_stage(authors_text, seen_keys, results)
    results.sort(key=lambda m: MATCH_PRIORITY.get(m.get("match_method"), 9))
    return results[:8]


def find_metadata_candidates(pdf_path: Path) -> list:
    """Import-time search: look for a DOI or ISBN printed in the PDF
    itself, and also try title guesses - all merged together. No author
    guess is attempted automatically; that stage only applies to a
    manual search where the person has actually typed authors in."""
    page_text = _first_two_pages_text(pdf_path)
    doi = extract_doi_from_pdf(pdf_path, page_text)
    isbn = extract_isbn_from_pdf(pdf_path, page_text)
    try:
        titles = title_candidates(pdf_path)
    except Exception:
        titles = []
    return staged_metadata_search(doi=doi, isbn=isbn, titles=titles)


# ---------- importing PDFs into the library (by content hash) ----------

def _library_name_key(name: str) -> str:
    """A file name as a sync tool may have rewritten it: %-escapes undone,
    accents in one Unicode form, whitespace collapsed, case ignored."""
    name = unicodedata.normalize("NFC", requests.utils.unquote(name))  # "ç" stored as c + cedilla, as some sync tools do
    return re.sub(r"\s+", " ", name).strip().casefold()


def find_renamed_library_file(data_dir: Path, filename: str) -> Optional[Path]:
    """The library file that `filename` became after a rename outside
    Chartae (e.g. a tab saved as "%09"), or None."""
    key = _library_name_key(filename)
    try:
        for p in (data_dir / "library").iterdir():
            if p.suffix.lower() == ".pdf" and _library_name_key(p.name) == key:
                return p
    except OSError:
        pass
    return None


def library_path_for(data_dir: Path, entry: dict) -> Path:
    path = data_dir / "library" / entry["filename"]
    if path.exists():
        return path
    return find_renamed_library_file(data_dir, entry["filename"]) or path


def repair_library_filenames(data_dir: Path) -> int:
    """At startup: give every PDF whose stored name has tabs, line breaks or
    doubled spaces a clean name, finding its file even if a sync tool has
    renamed it, and tidy the same whitespace in its title and reference.
    Returns how many entries changed."""
    try:
        manifest = load_manifest(data_dir)
    except Exception:
        return 0
    changed = 0
    for entry in manifest.values():
        name = entry.get("filename") or ""
        meta = entry.get("metadata") or {}
        dirty_meta = any(isinstance(meta.get(k), str) and re.search(r"[\x00-\x1f]|  ", meta[k]) for k in ("title", "apa", "journal"))
        clean = unicodedata.normalize("NFC", sanitize_filename(name))
        stray = clean == name and not (data_dir / "library" / name).exists() and find_renamed_library_file(data_dir, name)
        if clean == name and not dirty_meta and not stray:
            continue
        if dirty_meta:
            for k in ("title", "apa", "journal"):
                if isinstance(meta.get(k), str):
                    meta[k] = re.sub(r"[\x00-\x1f\s]+", " ", meta[k]).strip()
            if isinstance(meta.get("bibtex"), str):
                meta["bibtex"] = re.sub(r"[\x00-\x08\x0b-\x1f]+", " ", meta["bibtex"])
            changed += 1
        if clean != name or stray:
            current = library_path_for(data_dir, entry)
            if current.exists():
                new_name = unique_library_filename(data_dir, clean, current_path=current)
                try:
                    current.rename(data_dir / "library" / new_name)
                    entry["filename"] = new_name
                    changed += 1
                except OSError as e:
                    print(f"chartae: could not rename {current.name}: {e}", file=sys.stderr)
                # the one-time color pass couldn't find this file under its
                # stored name, so its colors may never have been converted
                try:
                    normalize_annotation_colors(library_path_for(data_dir, entry))
                except Exception as e:
                    print(f"chartae: could not normalize colors in {entry['filename']}: {e}", file=sys.stderr)
    if changed:
        backup = data_dir / f"manifest.json.before-filename-repair-{datetime.datetime.now():%Y%m%d-%H%M%S}"
        shutil.copy2(data_dir / "manifest.json", backup)
        save_manifest(data_dir, manifest)
    return changed


def import_pdf_bytes(data: bytes, filename: str, original_path: Optional[str]) -> str:
    """Write `data` into the library under a real (not hash-based) name,
    look up its metadata on first import, and update the manifest. The
    physical file is renamed to match the looked-up/edited metadata, so
    what's on disk always matches what's shown in the app. Returns the
    content hash, which is how the file is found again regardless of
    what it's named."""
    data_dir = get_data_dir()
    if data_dir is None:
        raise RuntimeError("data_dir not configured yet")
    ensure_dirs(data_dir)

    file_hash = hashlib.sha256(data).hexdigest()
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    now = datetime.datetime.now().isoformat()

    if entry is None:
        initial_name = unique_library_filename(data_dir, sanitize_filename(filename))
        initial_path = data_dir / "library" / initial_name
        initial_path.write_bytes(data)
        try:
            normalize_annotation_colors(initial_path, backup=False)
        except Exception as e:
            print(f"chartae: could not normalize colors in {initial_name}: {e}", file=sys.stderr)

        candidates = find_metadata_candidates(initial_path)

        # the lookups online took a while: add the entry to the manifest as it is now
        with _pdf_edit_lock:
            manifest = load_manifest(data_dir)
            manifest[file_hash] = {
                "filename": initial_name,
                "original_filename": filename,
                "original_path": original_path,
                "added_at": now,
                "last_opened": now,
                "folder": None,
                "doc_tags": [],
                "abstract_override": None,
                "reading_notes": "",
                "metadata": dict(EMPTY_METADATA),
                "metadata_candidates": candidates,
            }
            save_manifest(data_dir, manifest)
        return file_hash

    entry["last_opened"] = now
    if original_path is not None:
        entry["original_path"] = original_path
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return file_hash


def import_pdf_path(path: Path) -> str:
    return import_pdf_bytes(path.read_bytes(), path.name, str(path))


def ensure_current_doc():
    """Lazily import the CLI-provided PDF, once a data dir exists."""
    global PENDING_CLI_PATH, CURRENT_HASH
    if PENDING_CLI_PATH is not None and get_data_dir() is not None:
        CURRENT_HASH = import_pdf_path(PENDING_CLI_PATH)
        PENDING_CLI_PATH = None


# ---------- reading annotations already embedded in a PDF ----------

def _rgb_to_hex(rgb) -> Optional[str]:
    if not rgb:
        return None
    r, g, b = rgb
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


def _word_covered(w, rect) -> bool:
    """Whether rect (one line of a highlight) covers word w (from
    page.get_text('words')): at least half its width, and at least half the
    height of the shorter of the two. A highlight's line boxes often stick
    out a little above and below the line, or past its last word, so
    "touches at all" picks up the ends of the lines around it; a center-point
    test, on the other hand, misses words when the box and the glyphs don't
    line up precisely."""
    ox = min(w[2], rect.x1) - max(w[0], rect.x0)
    oy = min(w[3], rect.y1) - max(w[1], rect.y0)
    if ox <= 0 or oy <= 0:
        return False
    return oy >= 0.5 * min(w[3] - w[1], rect.y1 - rect.y0) and ox >= 0.5 * (w[2] - w[0])


def _words_in_rect(words: list, rect) -> str:
    """Join the words (from page.get_text('words'), fetched once per page
    and reused) that rect covers (see _word_covered), in reading order."""
    return " ".join(w[4] for w in words if _word_covered(w, rect))


def _quad_text(words: list, annot) -> Optional[str]:
    """Text covered by a markup annotation (highlight/underline/etc.),
    read per line-quad so multi-line highlights don't pick up extra text
    from a wider bounding box. Takes the page's pre-fetched word list
    (page.get_text('words'), which is expensive to fetch but cheap to
    filter) rather than re-extracting text per annotation."""
    quads = annot.vertices
    if not quads:
        return _words_in_rect(words, annot.rect).strip() or None
    parts = []
    for i in range(0, len(quads), 4):
        pts = quads[i:i + 4]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        rect = fitz.Rect(min(xs), min(ys), max(xs), max(ys))
        chunk = _words_in_rect(words, rect).strip()
        if chunk:
            parts.append(chunk)
    return " ".join(parts) or None


def _annot_bbox(annot) -> list:
    """Overall bounding box of an annotation - the union of its quads for
    a markup annotation, or its plain rect otherwise. Used later to pull
    surrounding context text."""
    quads = annot.vertices
    if not quads:
        r = annot.rect
        return [r.x0, r.y0, r.x1, r.y1]
    xs = [p[0] for p in quads]
    ys = [p[1] for p in quads]
    return [min(xs), min(ys), max(xs), max(ys)]


MARKUP_TYPES = {"Highlight", "Underline", "StrikeOut", "Squiggly"}


def count_annotations(pdf_path: Path) -> dict:
    """A cheap per-document tally for the library browser card - unlike
    extract_notes(), this never fetches page text, just counts
    annotations, so it stays fast even across a large library."""
    doc = fitz.open(pdf_path)
    try:
        highlights = 0
        comments = 0
        for page in doc:
            for annot in (page.annots() or []):
                if annot.type[1] in MARKUP_TYPES:
                    highlights += 1
                if (annot.info or {}).get("content"):
                    comments += 1
        return {"highlights": highlights, "comments": comments, "pages": len(doc)}
    finally:
        doc.close()


def _order_by_reading_position(items, x_key, y_key, page_width):
    """Order same-page items into reading order for a single- or
    two-column layout: cluster by x-position (the single biggest
    horizontal gap splits left/right columns, but only when that gap is
    wide enough relative to the page to be a real column gutter rather
    than ordinary spacing), sort each cluster top-to-bottom, then
    concatenate left column before right. Falls back to a plain
    top-to-bottom sort when nothing looks like a real column break -
    including the ordinary single-column case."""
    if len(items) <= 1:
        return items
    by_x = sorted(items, key=x_key)
    gaps = [(x_key(by_x[i + 1]) - x_key(by_x[i]), i) for i in range(len(by_x) - 1)]
    biggest_gap, split_at = max(gaps)
    if biggest_gap < page_width * 0.12:
        return sorted(items, key=y_key)
    left = sorted(by_x[:split_at + 1], key=y_key)
    right = sorted(by_x[split_at + 1:], key=y_key)
    return left + right


def _extract_notes_uncached(pdf_path: Path) -> list:
    """Read every annotation already embedded in the PDF and return them
    as plain dicts, ordered into reading order (page, then column-aware
    top-to-bottom - see _order_by_reading_position - rather than a plain
    top-to-bottom sort, which puts the top of a second column ahead of
    the bottom of the first on a two-column page).
    Fetches each page's text once (page.get_text('words')) and reuses it
    for every annotation on that page - get_textbox() per-annotation was
    the dominant cost here (tens of ms each), and this avoids it."""
    all_notes = []
    doc = fitz.open(pdf_path)
    try:
        for page_index in range(len(doc)):
            page = doc[page_index]
            annots = list(page.annots() or [])
            if not annots:
                continue
            words = page.get_text("words")
            page_notes = []
            for annot in annots:
                kind = annot.type[1]
                colors = annot.colors or {}
                color = _rgb_to_hex(colors.get("stroke")) or _rgb_to_hex(colors.get("fill"))
                text = _quad_text(words, annot) if kind in MARKUP_TYPES else None
                comment = (annot.info or {}).get("content") or None
                if not text and not comment:
                    continue
                # Per-line quad points (top-left origin, y-down, in PDF points -
                # fitz's own convention), serialized as plain [x, y] pairs, 4 per
                # line, so the PDF viewer tab can draw an accurate multi-line
                # overlay rather than one box spanning the whole selection.
                quads = [[p[0], p[1]] for p in annot.vertices] if kind in MARKUP_TYPES and annot.vertices else None
                page_notes.append({
                    "page": page_index + 1,
                    "type": kind,
                    "color": color,
                    "text": text,
                    "comment": comment,
                    "rect": _annot_bbox(annot),
                    "quads": quads,
                    "xref": annot.xref,
                    "x": annot.rect.x0,
                    "y": annot.rect.y0,
                })
            all_notes.extend(_order_by_reading_position(
                page_notes, lambda n: n["x"], lambda n: n["y"], page.rect.width
            ))
    finally:
        doc.close()
    for n in all_notes:
        del n["x"]
        del n["y"]
    return all_notes


# ---------- reading link annotations (page jumps and external URLs) ----------

def extract_notes(pdf_path: Path) -> list:
    """_extract_notes_uncached(), kept per file version (see cached_for_file);
    callers get their own copy, since they add tags and merge groups into it."""
    return copy.deepcopy(cached_for_file("notes", pdf_path, lambda: _extract_notes_uncached(pdf_path)))


def extract_links(pdf_path: Path) -> list:
    """Every clickable link annotation in the PDF, as plain dicts the PDF
    viewer tab can overlay on the rendered page and act on. Only internal
    page jumps and http(s)/mailto URLs are surfaced - other link kinds
    (launching an external file/program, GoToR into a different PDF,
    named actions) aren't safe or meaningful to expose from a document
    whose contents chartae doesn't control, so they're silently skipped."""
    doc = fitz.open(pdf_path)
    try:
        links = []
        for page_index in range(len(doc)):
            page = doc[page_index]
            for link in page.get_links():
                rect = link.get("from")
                if rect is None:
                    continue
                kind = link.get("kind")
                entry = {"page": page_index + 1, "rect": [rect.x0, rect.y0, rect.x1, rect.y1]}
                if kind == fitz.LINK_GOTO and isinstance(link.get("page"), int) and link["page"] >= 0:
                    entry["type"] = "goto"
                    entry["target_page"] = link["page"] + 1
                elif kind == fitz.LINK_URI and link.get("uri", "").lower().startswith(("http://", "https://", "mailto:")):
                    entry["type"] = "uri"
                    entry["uri"] = link["uri"]
                else:
                    continue
                links.append(entry)
        return links
    finally:
        doc.close()


# ---------- APA inline-citation detection (links citations to other
# library PDFs whose resolved metadata matches the cited author/year) ----------

_NAME_CLASS = r"[A-Z][\w\u00C0-\u017F'\u2019-]+"
_YEAR_CLASS = r"(?:19|20)\d{2}[a-z]?"

# Three deliberately-separate patterns rather than one mega-regex, each
# anchored on a different cue: an opening paren (first citation in a
# parenthetical group), a semicolon (later citations in a "(Smith, 2020;
# Jones, 2019)" list), or a narrative "Smith (2020)" form. All three
# capture group 1 = author name(s), group 2 = year, so match handling
# stays uniform. This is a best-effort pattern matcher, not a full APA
# parser - unusual name formats or citation styles can be missed.
_CITATION_PATTERNS = [
    re.compile(
        rf"\(\s*({_NAME_CLASS}(?:\s*,\s*{_NAME_CLASS})*(?:\s*(?:&|and)\s*{_NAME_CLASS})?(?:\s+et\s+al\.)?)"
        rf"\s*,\s*({_YEAR_CLASS})\b"
    ),
    re.compile(
        rf";\s*({_NAME_CLASS}(?:\s*,\s*{_NAME_CLASS})*(?:\s*(?:&|and)\s*{_NAME_CLASS})?(?:\s+et\s+al\.)?)"
        rf"\s*,\s*({_YEAR_CLASS})\b"
    ),
    re.compile(
        rf"\b({_NAME_CLASS}(?:\s*(?:&|and)\s*{_NAME_CLASS})?(?:\s+et\s+al\.)?)"
        rf"\s*\(\s*({_YEAR_CLASS})\s*\)"
    ),
]


def _citation_surname(name_group: str) -> str:
    """First author's surname out of a matched name group - a single
    token when there's one author, otherwise the first of several
    comma/&/and-joined names."""
    first = re.split(r"\s*(?:,|&|and|et\s+al\.)\s*", name_group.strip())[0].strip()
    # Narrative possessive: "Blikstein's (2013)" / "Jones' (2013)" -> the surname.
    return re.sub(r"['’]s?$", "", first)


def find_citation_spans(text: str) -> list:
    """Every (start, end, surname, year) citation-like span in `text`.
    `end` covers through the year only, not any trailing page number or
    closing punctuation - except in the narrative form, "Hoban (2002)",
    whose span opened the parenthesis and so closes it too. Overlapping
    matches across the three patterns are de-duplicated, keeping the
    earliest (and, on a tie, longest)."""
    spans = []
    for i, pattern in enumerate(_CITATION_PATTERNS):
        narrative = i == 2
        for m in pattern.finditer(text):
            surname = _citation_surname(m.group(1))
            if not surname:
                continue
            spans.append((m.start(), m.end() if narrative else m.end(2), surname, m.group(2)[:4]))
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    kept = []
    last_end = -1
    for start, end, surname, year in spans:
        if start < last_end:
            continue
        kept.append((start, end, surname, year))
        last_end = end
    return kept


def build_citation_index(manifest: dict, exclude_hash: str = None) -> dict:
    """(surname_lower, year) -> [(hash, filename), ...] for every library
    entry with resolved metadata (a successful CrossRef/OpenAlex lookup
    with at least one author and a year) - entries without that can't be
    matched against, and `exclude_hash` keeps a document from citing
    itself."""
    index = {}
    for h, entry in manifest.items():
        if h == exclude_hash:
            continue
        meta = entry.get("metadata") or {}
        if not meta.get("found"):
            continue
        authors = meta.get("authors") or []
        year = str(meta.get("year") or "").strip()
        if not authors or not authors[0] or not year:
            continue
        surname = authors[0].split()[-1].lower()
        if not surname:
            continue
        index.setdefault((surname, year[:4]), []).append((h, entry.get("filename")))
    return index


def _page_words_with_offsets(page):
    """Join a page's words into one string with single-space separators,
    tracking each word's [start, end) offset in that string alongside its
    bbox and line position - lets a plain-text regex match on the joined
    string be mapped back to on-page rectangles."""
    full_text = ""
    spans = []  # (start, end, x0, y0, x1, y1, block_no, line_no)
    for x0, y0, x1, y1, text, block_no, line_no, _word_no in page.get_text("words"):
        if full_text:
            full_text += " "
        start = len(full_text)
        full_text += text
        spans.append((start, len(full_text), x0, y0, x1, y1, block_no, line_no))
    return full_text, spans


def _rects_for_span(spans, start, end):
    """Union the bboxes of every word overlapping [start, end) into one
    rect per line - mirrors the per-line quad grouping already used for
    multi-line highlight selections, so a citation spanning a line break
    gets two boxes instead of one that engulfs the whole paragraph."""
    hit = [s for s in spans if s[1] > start and s[0] < end]
    if not hit:
        return []
    lines = {}
    for s in hit:
        lines.setdefault((s[6], s[7]), []).append(s)
    rects = []
    for key in sorted(lines.keys()):
        group = lines[key]
        rects.append([
            min(g[2] for g in group), min(g[3] for g in group),
            max(g[4] for g in group), max(g[5] for g in group),
        ])
    return rects


# Per-file results that only change when the file does, kept until its
# modification time or size changes: name -> {path: (stamp, value)}.
_file_caches: dict = {}
_file_caches_lock = threading.Lock()


def cached_for_file(name: str, path: Path, compute):
    """compute(), or its earlier result for this same version of the file."""
    st = path.stat()
    stamp = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _file_caches_lock:
        hit = _file_caches.get(name, {}).get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    value = compute()
    with _file_caches_lock:
        _file_caches.setdefault(name, {})[key] = (stamp, value)
    return value


def _citation_spans_in_pdf(pdf_path: Path) -> list:
    """Every citation-like span in the PDF, matched or not, with its boxes:
    the slow part of extract_citation_links (a walk over every page's
    words), so it's cached per file version."""
    def compute():
        found = []
        doc = fitz.open(pdf_path)
        try:
            for page_index in range(len(doc)):
                full_text, spans = _page_words_with_offsets(doc[page_index])
                for start, end, surname, year in find_citation_spans(full_text):
                    found.append((page_index + 1, surname.lower(), year, full_text[start:end],
                                  _rects_for_span(spans, start, end)))
        finally:
            doc.close()
        return found
    return cached_for_file("citation-spans", pdf_path, compute)


def extract_citation_links(pdf_path: Path, manifest: dict, exclude_hash: str) -> list:
    """Every APA-style inline citation in the PDF whose author/year
    matches another PDF already in the library, as the same {page, rect,
    type, ...} shape extract_links() produces so the frontend can overlay
    and act on both kinds through one shared code path. Matching runs on
    every call (the library changes), the page walk only once per file
    version."""
    index = build_citation_index(manifest, exclude_hash)
    if not index:
        return []
    links = []
    for page, surname, year, text, rects in _citation_spans_in_pdf(pdf_path):
        targets = index.get((surname, year))
        if not targets:
            continue
        target_hash, target_filename = targets[0]
        for rect in rects:
            links.append({
                "page": page,
                "rect": rect,
                "type": "citation",
                "target_hash": target_hash,
                "target_filename": target_filename,
                "citation_text": text,
            })
    return links


def extract_citation_keys(pdf_path: Path) -> list:
    """Every distinct (surname_lower, year) APA-style citation key found in
    the PDF's text, using the same page-text walk and find_citation_spans()
    that extract_citation_links() uses - just without the bounding boxes,
    so the result is small enough to cache per PDF (see api_graph)."""
    doc = fitz.open(pdf_path)
    try:
        keys = set()
        for page_index in range(len(doc)):
            full_text, _spans = _page_words_with_offsets(doc[page_index])
            for _start, _end, surname, year in find_citation_spans(full_text):
                keys.add((surname.lower(), year))
        return sorted(keys)
    finally:
        doc.close()


# ---------- best-effort abstract extraction ----------

_ABSTRACT_STOP_HEADINGS = [
    "keywords", "key words", "index terms", "introduction",
    "1. introduction", "1 introduction", "i. introduction",
    "palavras-chave", "palavras chave", "introdu\u00e7\u00e3o", "introducao",
    "mots-cl\u00e9s", "mots cl\u00e9s", "mots-cles", "mots cles",
]

# "Abstract" itself goes by different names depending on the paper's
# language - English, French (r\u00e9sum\u00e9/resume), and Portuguese (resumo,
# the language most of this app's own documents are in) at minimum.
_ABSTRACT_HEADING = r"(?:abstract|r[e\u00e9]sum[e\u00e9]|resumo|summary)"


def extract_abstract(pdf_path: Path) -> Optional[str]:
    """Look for an "Abstract" heading (English, French, or Portuguese -
    see _ABSTRACT_HEADING) in the first couple of pages and return the
    text up to the next section cue (Keywords, Introduction, a numbered
    heading, ...). Heuristic, not guaranteed - scanned PDFs with no text
    layer, unusual layouts, or abstracts without a clear heading will
    come back empty rather than with garbage text."""
    doc = fitz.open(pdf_path)
    try:
        text = ""
        for i in range(min(2, len(doc))):
            text += doc[i].get_text() + "\n"
    finally:
        doc.close()

    m = re.search(rf"(?im)^[ \t]*{_ABSTRACT_HEADING}[ \t]*[:\-\u2014]?[ \t]*$", text)
    if m:
        start = m.end()
    else:
        m = re.search(rf"(?im)^[ \t]*{_ABSTRACT_HEADING}[ \t]*[:\-\u2014][ \t]*(\S.*)$", text)
        if not m:
            return None
        start = m.start(1)

    rest = text[start:]
    stop_idx = len(rest)
    for heading in _ABSTRACT_STOP_HEADINGS:
        hm = re.search(rf"(?im)^[ \t]*{re.escape(heading)}\b", rest)
        if hm and hm.start() < stop_idx:
            stop_idx = hm.start()
    # a numbered/roman-numeral section heading, e.g. "1 Introduction", "I. Background"
    hm2 = re.search(r"(?m)^[ \t]*(?:[0-9]{1,2}\.?|[IVX]{1,4}\.)[ \t]+[A-Z]", rest)
    if hm2 and hm2.start() < stop_idx:
        stop_idx = hm2.start()

    abstract = rest[:stop_idx].strip()
    abstract = re.sub(r"\s*\n\s*", " ", abstract)
    abstract = re.sub(r"[ \t]{2,}", " ", abstract).strip()

    if not abstract or len(abstract) < 40:
        return None
    if len(abstract) > 3000:
        abstract = abstract[:3000].rsplit(" ", 1)[0] + "\u2026"
    return abstract


def _flex_pattern(needle: str) -> str:
    """A regex pattern matching `needle` but tolerant of whitespace
    differences (space vs newline vs multiple spaces)."""
    return r"\s+".join(re.escape(tok) for tok in needle.split())


def _strip_edge(text: str, needle: str, from_start: bool) -> str:
    """Remove `needle` from the start/end of `text` if it's there, tolerant
    of whitespace differences. Used to keep the "before"/"after" context
    strips from re-including the highlighted text itself, which can
    happen when font ascenders make a text line's real bounding box
    slightly taller than the annotation's own rect."""
    needle = (needle or "").strip()
    if not needle or not text:
        return text
    pattern = _flex_pattern(needle)
    if from_start:
        m = re.match(r"^\s*" + pattern, text)
        return text[m.end():].strip() if m else text
    m = re.search(pattern + r"\s*$", text)
    return text[:m.start()].strip() if m else text


def get_note_context(pdf_path: Path, page_num: int, rect_vals: list, own_text: str = "", margin: float = 100.0) -> tuple:
    """Text in a full-width strip just above and just below an
    annotation's bounding box, for a "show more context" expansion.
    A bigger margin (repeated clicks) pulls proportionally more text;
    capped well above what any reasonable margin would produce, purely
    as a safety net against pathological dense-text pages.
    In a multi-column layout this can occasionally pull in a
    neighboring column rather than the same paragraph - an accepted
    trade-off for keeping this simple."""
    doc = fitz.open(pdf_path)
    try:
        page = doc[page_num - 1]
        rect = fitz.Rect(*rect_vals)
        page_rect = page.rect
        before_rect = fitz.Rect(page_rect.x0, max(page_rect.y0, rect.y0 - margin), page_rect.x1, rect.y0)
        after_rect = fitz.Rect(page_rect.x0, rect.y1, page_rect.x1, min(page_rect.y1, rect.y1 + margin))
        words = page.get_text("words")
        before = _words_in_rect(words, before_rect).strip()
        after = _words_in_rect(words, after_rect).strip()
        before = _strip_edge(before, own_text, from_start=False)
        after = _strip_edge(after, own_text, from_start=True)
        cap = min(int(margin * 8), 4000)
        return before[-cap:], after[:cap]
    finally:
        doc.close()


# ---------- creating highlights (writing into the PDF's own annotations) ----------

def _hex_to_rgb01(hex_color: str) -> tuple:
    hex_color = (hex_color or "").lstrip("#")
    if len(hex_color) != 6:
        return (0.976, 0.886, 0.686)  # fallback: #f9e2af
    return tuple(int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4))


def add_highlight(pdf_path: Path, page_num: int, rects: list, color_hex: str) -> dict:
    """Add a real /Highlight annotation to the PDF's library copy - one
    quad per line rect, already converted from screen pixels to PDF point
    space (top-left origin, y-down, matching fitz's own convention) by the
    caller. Saved back to the file immediately: there is no separate save
    step, the library copy is always what extract_notes() reads from, the
    same as any highlight made in another PDF app."""
    doc = fitz.open(pdf_path)
    try:
        if page_num < 1 or page_num > len(doc):
            raise ValueError(f"page {page_num} out of range")
        page = doc[page_num - 1]
        quads = [fitz.Rect(*r).quad for r in rects]
        annot = page.add_highlight_annot(quads=quads)
        annot.set_colors(stroke=_hex_to_rgb01(color_hex))
        annot.update()

        words = page.get_text("words")
        note = {
            "page": page_num,
            "type": "Highlight",
            "color": color_hex,
            "text": _quad_text(words, annot),
            "comment": None,
            "rect": _annot_bbox(annot),
            "quads": [[p[0], p[1]] for p in annot.vertices] if annot.vertices else None,
            "xref": annot.xref,
        }
        doc.saveIncr()
        return note
    finally:
        doc.close()


# ---------- deleting / recoloring an existing highlight ----------

def _find_annot(doc, page_num: int, xref: int):
    if page_num < 1 or page_num > len(doc):
        raise ValueError(f"page {page_num} out of range")
    page = doc[page_num - 1]
    for a in (page.annots() or []):
        if a.xref == xref:
            return page, a
    raise ValueError("annotation not found")


def delete_highlight(pdf_path: Path, page_num: int, xref: int) -> None:
    doc = fitz.open(pdf_path)
    try:
        page, annot = _find_annot(doc, page_num, xref)
        page.delete_annot(annot)
        doc.saveIncr()
    finally:
        doc.close()


def recolor_highlight(pdf_path: Path, page_num: int, xref: int, color_hex: str) -> dict:
    doc = fitz.open(pdf_path)
    try:
        page, annot = _find_annot(doc, page_num, xref)
        annot.set_colors(stroke=_hex_to_rgb01(color_hex))
        annot.update()
        words = page.get_text("words")
        note = {
            "page": page_num,
            "type": annot.type[1],
            "color": color_hex,
            "text": _quad_text(words, annot),
            "comment": (annot.info or {}).get("content") or None,
            "rect": _annot_bbox(annot),
            "quads": [[p[0], p[1]] for p in annot.vertices] if annot.vertices else None,
            "xref": annot.xref,
        }
        doc.saveIncr()
        return note
    finally:
        doc.close()


# Chartae's own annotation colors (the frontend's COMMON_COLORS, which also
# covers HIGHLIGHT_COLORS). PDFs made in other apps use their own shades
# (e.g. pure #ffff00 yellow); those are moved to the nearest of these.
ANNOT_PALETTE = ["#f38ba8", "#fab387", "#f9e2af", "#a6e3a1", "#89b4fa", "#cba6f7", "#f5c2e7", "#a0a0b8"]
ANNOT_GREY = "#a0a0b8"
NORMALIZE_TYPES = MARKUP_TYPES | {"Text"}


def nearest_palette_color(hex_color: str) -> str:
    """The Chartae color closest in hue to hex_color; washed-out or very
    dark colors (no clear hue) go to grey."""
    r, g, b = _hex_to_rgb01(hex_color)
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    if s < 0.12 or v < 0.2:
        return ANNOT_GREY
    best, best_d = ANNOT_GREY, 9.0
    for c in ANNOT_PALETTE:
        if c == ANNOT_GREY:
            continue
        ph = colorsys.rgb_to_hsv(*_hex_to_rgb01(c))[0]
        d = abs(h - ph)
        d = min(d, 1 - d)
        if d < best_d:
            best, best_d = c, d
    return best


def normalize_annotation_colors(pdf_path: Path, backup: bool = True) -> int:
    """Recolor every highlight/underline/sticky note whose color isn't one
    of Chartae's own to the nearest one (see nearest_palette_color). Saves
    incrementally, after copying the file to <name>.pdf.bak if anything
    changes. Returns how many annotations changed."""
    palette = set(ANNOT_PALETTE)
    doc = fitz.open(pdf_path)
    try:
        hits = {}
        for page_index in range(len(doc)):
            for annot in (doc[page_index].annots() or []):
                if annot.type[1] not in NORMALIZE_TYPES:
                    continue
                colors = annot.colors or {}
                hexc = _rgb_to_hex(colors.get("stroke")) or _rgb_to_hex(colors.get("fill"))
                if hexc and hexc.lower() not in palette:
                    hits.setdefault(page_index, {})[annot.xref] = nearest_palette_color(hexc)
        if not hits:
            return 0
        if backup:
            shutil.copy2(pdf_path, str(pdf_path) + ".bak")
        changed = 0
        for page_index, xrefs in hits.items():
            for annot in (doc[page_index].annots() or []):
                target = xrefs.get(annot.xref)
                if target:
                    annot.set_colors(stroke=_hex_to_rgb01(target))
                    annot.update()
                    changed += 1
        doc.saveIncr()
        return changed
    finally:
        doc.close()


def normalize_library_colors_once(data_dir: Path):
    """One-time pass over PDFs imported before colors were normalized on
    import. A marker file in data_dir records that it has run."""
    marker = data_dir / ".annot_colors_normalized"
    if marker.exists():
        return
    for entry in load_manifest(data_dir).values():
        path = library_path_for(data_dir, entry)
        try:
            if path.exists():
                normalize_annotation_colors(path)
        except Exception as e:
            print(f"chartae: could not normalize colors in {path.name}: {e}", file=sys.stderr)
    marker.write_text(datetime.datetime.now().isoformat())


def recolor_all_highlights(pdf_path: Path, from_colors: list, to_color: str) -> int:
    """Recolor every markup annotation in the PDF whose color is one of
    `from_colors` to `to_color` (used for both "change color" and "merge
    two colors" - merging is just two source colors and one target).
    Matches on the same stroke-or-fill color extract_notes() reports.
    Nothing is touched unless something matches; before the first edit the
    current file is copied to <name>.pdf.bak (one level, overwritten each
    time), since the PDF itself is rewritten. Returns how many changed."""
    wanted = {c.lower() for c in from_colors}
    target = to_color.lower()
    doc = fitz.open(pdf_path)
    try:
        # Pass 1: remember only (page index, xref). A PyMuPDF annotation is
        # only valid while its page object is alive, so annotation objects
        # can't be kept across pages and edited afterwards.
        hits = []
        for page_index in range(len(doc)):
            for annot in (doc[page_index].annots() or []):
                if annot.type[1] not in MARKUP_TYPES:
                    continue
                colors = annot.colors or {}
                hexc = _rgb_to_hex(colors.get("stroke")) or _rgb_to_hex(colors.get("fill"))
                if hexc and hexc.lower() in wanted and hexc.lower() != target:
                    hits.append((page_index, annot.xref))
        if not hits:
            return 0
        shutil.copy2(pdf_path, str(pdf_path) + ".bak")
        rgb = _hex_to_rgb01(to_color)
        # Pass 2: edit each annotation while its page is loaded. Nothing is
        # written to disk until every edit has succeeded (single saveIncr).
        by_page = {}
        for page_index, xref in hits:
            by_page.setdefault(page_index, set()).add(xref)
        for page_index, xrefs in by_page.items():
            page = doc[page_index]
            for annot in (page.annots() or []):
                if annot.xref in xrefs:
                    annot.set_colors(stroke=rgb)
                    annot.update()
        doc.saveIncr()
        return len(hits)
    finally:
        doc.close()


def set_comment(pdf_path: Path, page_num: int, xref: int, comment: str) -> dict:
    """Set (or, with an empty string, clear) the free-text comment on an
    existing annotation - the same /Contents field a highlight optionally
    carries, and that extract_notes() already reads back as `comment`.
    PyMuPDF's own annot.set_info() silently ignores an empty string (it
    only writes when `content` is truthy), so clearing goes through the
    lower-level mupdf call that set_info() itself wraps."""
    doc = fitz.open(pdf_path)
    try:
        page, annot = _find_annot(doc, page_num, xref)
        comment = (comment or "").strip()
        if comment:
            annot.set_info(content=comment)
        else:
            from pymupdf import mupdf as _mupdf
            _mupdf.pdf_set_annot_contents(annot.this, "")
        annot.update()
        words = page.get_text("words")
        kind = annot.type[1]
        colors = annot.colors or {}
        note = {
            "page": page_num,
            "type": kind,
            "color": _rgb_to_hex(colors.get("stroke")) or _rgb_to_hex(colors.get("fill")),
            "text": _quad_text(words, annot) if kind in MARKUP_TYPES else None,
            "comment": comment or None,
            "rect": _annot_bbox(annot),
            "quads": [[p[0], p[1]] for p in annot.vertices] if kind in MARKUP_TYPES and annot.vertices else None,
            "xref": annot.xref,
        }
        doc.saveIncr()
        return note
    finally:
        doc.close()


# ---------- Ask Claude: chat about one article through the `claude` CLI ----------
# chartae doesn't call Claude itself - it runs the user's own Claude Code CLI
# (`claude -p`), which uses their Claude subscription login. Each article
# gets one ongoing CLI session, continued with --resume, so follow-up
# questions keep the context; the article itself is only sent with the
# first question. The visible transcript is kept in data_dir/chats/<hash>.json.

CLAUDE_TEXT_LIMIT = 400_000  # characters of article text sent (~100k tokens)
CLAUDE_INSTALL_CMD = "curl -fsSL https://claude.ai/install.sh | bash"
CLAUDE_SYSTEM_PROMPT = (
    "You are a research assistant inside Chartae, a personal library of academic "
    "articles. The user asks about whatever they are looking at in Chartae: one "
    "article (its full text, highlights and reading notes), their library "
    "(titles, abstracts, tags, folders), their annotations across the library, "
    "or the citation graph between their articles. That content is given to you "
    "in the conversation, and an updated version is sent whenever it changes. "
    "Base your answers on it, cite page numbers (p. N) or article titles where "
    "useful, and say so when something isn't in what you were given. Answer in "
    "the language the user writes in. Format answers in Markdown."
)
_AUTH_ERROR_RE = re.compile(r"authenticat|log ?in|oauth|api key|credential|unauthori", re.I)
CHAT_VIEW_SCOPES = {"library", "annotations", "graph"}  # their context comes from the page


def find_claude_cli() -> Optional[str]:
    """The `claude` executable - on PATH, or in the native installer's / npm's
    usual spots, since chartae may be launched (e.g. from dmenu) with a PATH
    that doesn't include ~/.local/bin."""
    found = shutil.which("claude")
    if found:
        return found
    home = Path.home()
    for p in (home / ".local/bin/claude", home / ".claude/local/claude",
              home / ".npm-global/bin/claude", Path("/usr/local/bin/claude"), Path("/usr/bin/claude")):
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def parse_chat_scope(scope: str):
    """A chat is about one article ("doc:<hash>") or one of the home views
    ("library", "annotations", "graph"). Returns (kind, hash) or None."""
    scope = (scope or "").strip()
    if scope.startswith("doc:") and re.fullmatch(r"[0-9a-f]{64}", scope[4:]):
        return "doc", scope[4:]
    if scope in CHAT_VIEW_SCOPES:
        return scope, None
    return None


def chat_path_for(data_dir: Path, name: str) -> Path:
    """`name` is an article's hash or a view scope ("library", ...)."""
    return data_dir / "chats" / f"{name}.json"


def _chat_file_name(scope: str) -> str:
    kind, file_hash = parse_chat_scope(scope)
    return file_hash if kind == "doc" else kind


def load_chat(data_dir: Path, scope: str) -> dict:
    try:
        return json.loads(chat_path_for(data_dir, _chat_file_name(scope)).read_text())
    except Exception:
        return {"session_id": None, "messages": []}


def save_chat(data_dir: Path, scope: str, chat: dict):
    path = chat_path_for(data_dir, _chat_file_name(scope))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(chat, indent=2, ensure_ascii=False))


def article_context_parts(data_dir: Path, file_hash: str, entry: dict) -> list:
    """What Claude gets about one article, as (key, text) parts: the full
    text (big, and never changes) separately from the details that do
    (metadata, abstract, highlights, reading notes), so an edit to the
    latter doesn't resend the whole article. Raises ValueError when the
    PDF has no extractable text (a scan)."""
    pdf_path = library_path_for(data_dir, entry)
    doc = fitz.open(pdf_path)
    try:
        pages = [(i + 1, doc[i].get_text().strip()) for i in range(len(doc))]
    finally:
        doc.close()
    text = "\n\n".join(f"[page {n}]\n{t}" for n, t in pages if t)
    if not text:
        raise ValueError("This PDF has no extractable text (it is probably a scanned image), so Claude would have nothing to read.")
    truncated = len(text) > CLAUDE_TEXT_LIMIT
    article = (f'<article_text pages="{len(pages)}"' + (' truncated="true"' if truncated else "") + ">\n"
               + text[:CLAUDE_TEXT_LIMIT] + "\n</article_text>")

    meta = entry.get("metadata") or {}
    lines = [f"Title: {meta.get('title') or entry.get('filename', '')}"]
    for label, value in (("Authors", ", ".join(meta.get("authors") or [])), ("Year", meta.get("year")),
                         ("Published in", meta.get("journal")), ("DOI", meta.get("doi")),
                         ("Reference (APA)", meta.get("apa")), ("Folder", entry.get("folder")),
                         ("Tags", ", ".join(entry.get("doc_tags") or []))):
        if value:
            lines.append(f"{label}: {value}")
    details = ["<article_details>\n" + "\n".join(lines) + "\n</article_details>"]

    abstract = entry.get("abstract_override")
    if abstract is None:
        try:
            abstract = extract_abstract(pdf_path)
        except Exception:
            abstract = None
    if abstract:
        details.append("<abstract>\n" + abstract.strip() + "\n</abstract>")

    note_tags = entry.get("note_tags") or {}
    highlight_lines = []
    for n in merge_highlight_groups(extract_notes(pdf_path), entry):
        line = f"- p. {n['page']}" + (f"-{n['page_end']}" if n.get("page_end") else "")
        if n.get("text"):
            line += f': "{n["text"]}"'
        if n.get("comment"):
            line += f" (my comment: {n['comment']})"
        if note_tags.get(str(n["xref"])):
            line += f" [tags: {', '.join(note_tags[str(n['xref'])])}]"
        highlight_lines.append(line)
    details.append("<my_highlights_and_comments>\n" + ("\n".join(highlight_lines) or "(none yet)")
                   + "\n</my_highlights_and_comments>")
    details.append("<my_reading_notes>\n" + ((entry.get("reading_notes") or "").strip() or "(none yet)")
                   + "\n</my_reading_notes>")
    return [("article_text", article), ("article_details", "\n\n".join(details))]


def _context_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def build_chat_prompt(question: str, parts: list, chat: dict, fresh: bool) -> str:
    """The message sent to Claude. A fresh conversation gets every context
    part (and, if chartae has an earlier transcript Claude no longer has,
    that too); a continued one gets only the parts that changed since
    Claude last saw them."""
    sent = chat.get("context_hashes") or {}
    if fresh:
        blocks = [text for _, text in parts]
        intro = "Here is what I'm looking at in Chartae."
        history = chat.get("messages") or []
        if history:
            transcript = "\n\n".join(("Me: " if m["role"] == "user" else "You: ") + m["text"] for m in history)
            blocks.append("<our_earlier_conversation>\n" + transcript[-60_000:] + "\n</our_earlier_conversation>")
            intro = ("We talked about this before, but you no longer have that conversation. "
                     "Here is what I'm looking at, then our earlier conversation.")
    else:
        blocks = [text for key, text in parts if sent.get(key) != _context_hash(text)]
        intro = "What I'm looking at has changed since my last message. Here is the updated version." if blocks else ""
    return "\n\n".join(([intro] if intro else []) + blocks + ["My question: " + question])


# ---------- routes ----------

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    # browsers ask for /favicon.ico on their own; the pages link the SVG directly
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")


@app.get("/")
def index():
    if get_data_dir() is None:
        return FileResponse(STATIC_DIR / "setup.html")
    # The saved settings go into the page itself, so the theme and layout are
    # right from the first paint (see the <head> script in index.html)
    saved = load_settings()
    blob = json.dumps({"exists": saved is not None, "values": saved or {}}).replace("</", "<\\/")
    html = (STATIC_DIR / "index.html").read_text()
    html = html.replace("<!--SAVED_SETTINGS-->", f"<script>window.SAVED_SETTINGS = {blob};</script>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.post("/api/settings")
async def api_settings(changes: dict):
    """Save changed page settings: {name: value} sets one, {name: null}
    removes it. Async, so reading, merging and writing the file can't
    interleave with another save."""
    data = load_settings() or {}
    for name, value in changes.items():
        if value is None:
            data.pop(name, None)
        elif isinstance(value, str):
            data[name] = value
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, SETTINGS_PATH)
    return {"ok": True}


@app.get("/api/config")
def api_get_config():
    cfg = dict(load_config() or {"data_dir": None, "default": str(DEFAULT_DATA_DIR)})
    cfg["openalex_key_set"] = bool(cfg.pop("openalex_api_key", None))  # the key itself stays on the server
    return JSONResponse(cfg)


@app.post("/api/config")
async def api_set_config(payload: dict):
    data_dir = (payload.get("data_dir") or "").strip()
    if not data_dir:
        return JSONResponse({"ok": False, "error": "data_dir is required"}, status_code=400)
    data_dir_path = Path(data_dir).expanduser()
    try:
        data_dir_path.mkdir(parents=True, exist_ok=True)
        ensure_dirs(data_dir_path)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    extra = {}
    if "openalex_api_key" in payload:
        extra["openalex_api_key"] = (payload.get("openalex_api_key") or "").strip()
    save_config(str(data_dir_path), **extra)
    return {"ok": True, "data_dir": str(data_dir_path)}


@app.get("/api/doc")
def api_doc(hash: str = None):
    """The current document or, for the side pane, the one it names."""
    if get_data_dir() is None:
        return JSONResponse({"ready": False})
    ensure_current_doc()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if file_hash is None:
        return {"ready": False}
    data_dir = get_data_dir()
    manifest = load_manifest(data_dir)
    if hash and file_hash not in manifest:
        return {"ready": False}
    entry = manifest.get(file_hash, {})
    return {"ready": True, "hash": file_hash, "filename": entry.get("filename", "untitled.pdf")}


@app.get("/api/library")
def api_library():
    if get_data_dir() is None:
        return JSONResponse({"items": []})
    data_dir = get_data_dir()
    manifest = load_manifest(data_dir)
    items = [{"hash": h, **entry} for h, entry in manifest.items()]
    items.sort(key=lambda i: i.get("added_at", ""), reverse=True)
    return {"items": items}


@app.get("/api/library/counts")
def api_library_counts():
    """Highlight/comment tallies for every document in the library, for
    the home-page Library tab's cards. Each file's count is kept until the
    file changes (counting all of them took ~0.5 s on every call)."""
    if get_data_dir() is None:
        return {"counts": {}}
    data_dir = get_data_dir()
    manifest = load_manifest(data_dir)
    counts = {}
    for h, entry in manifest.items():
        try:
            path = library_path_for(data_dir, entry)
            counts[h] = dict(cached_for_file("annotation-counts", path, lambda: count_annotations(path)))
            # a highlight across a page break is one highlight, not one per page
            counts[h]["highlights"] = max(0, counts[h]["highlights"] - len(grouped_extra_parts(entry)))
        except Exception:
            counts[h] = {"highlights": 0, "comments": 0}
    return {"counts": counts}


@app.post("/api/select")
async def api_select(payload: dict):
    global CURRENT_HASH
    file_hash = (payload.get("hash") or "").strip()
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    manifest = load_manifest(data_dir)
    if file_hash not in manifest:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    manifest[file_hash]["last_opened"] = datetime.datetime.now().isoformat()
    save_manifest(data_dir, manifest)
    if not payload.get("side"):  # the side pane keeps track of its own document
        CURRENT_HASH = file_hash
    return {"ok": True, "hash": file_hash, "filename": manifest[file_hash]["filename"]}


@app.post("/api/deselect")
async def api_deselect():
    global CURRENT_HASH, PENDING_CLI_PATH
    CURRENT_HASH = None
    PENDING_CLI_PATH = None  # don't re-import a CLI-provided file after going home
    return {"ok": True}


@app.post("/api/open")
async def api_open(file: UploadFile = File(...)):
    global CURRENT_HASH
    if get_data_dir() is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    data = await file.read()

    def readable():
        try:
            fitz.open(stream=data, filetype="pdf").close()
            return True
        except Exception:
            return False
    # PyMuPDF and the metadata lookups online run in a thread, so the rest
    # of the app keeps answering while a PDF is being added
    if not await asyncio.to_thread(readable):  # before anything is copied into the library
        return JSONResponse({"ok": False, "error": "This file isn't a readable PDF (it may be damaged or not really a PDF)."},
                            status_code=400)
    file_hash = await asyncio.to_thread(import_pdf_bytes, data, file.filename or "untitled.pdf", None)
    CURRENT_HASH = file_hash
    return {"ok": True, "hash": file_hash, "filename": file.filename}


@app.delete("/api/library/{file_hash}")
async def api_delete(file_hash: str):
    global CURRENT_HASH
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.pop(file_hash, None)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    try:
        library_path = library_path_for(data_dir, entry)
        if library_path.exists():
            library_path.unlink()
    except Exception:
        pass  # manifest entry is already gone; a stray file isn't fatal
    save_manifest(data_dir, manifest)
    chat_path_for(data_dir, file_hash).unlink(missing_ok=True)
    if CURRENT_HASH == file_hash:
        CURRENT_HASH = None
    return {"ok": True}


@app.get("/api/folders")
def api_get_folders():
    """The library's folders (archived ones left out), plus the archived
    folders themselves (only the top ones: a subfolder of an archived
    folder goes with it)."""
    data_dir = get_data_dir()
    if data_dir is None:
        return {"folders": [], "archived_folders": []}
    archived = load_archived_folders(data_dir)
    folders = [f for f in all_folder_paths(data_dir) if not any(folder_is_under(f, a) for a in archived)]
    top = [a for a in archived if not any(a != b and folder_is_under(a, b) for b in archived)]
    return {"folders": folders, "archived_folders": sorted(top)}


@app.post("/api/folders/archive")
async def api_archive_folder(payload: dict):
    """Archive (archived: true) or restore a folder, its subfolders and
    every PDF in them."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    payload = payload or {}
    path = normalize_folder_path(payload.get("path"))
    if not path:
        return JSONResponse({"ok": False, "error": "path is required"}, status_code=400)
    archive = bool(payload.get("archived", True))
    archived = [a for a in load_archived_folders(data_dir) if not folder_is_under(a, path)]
    if archive:
        archived.append(path)
        # keep the folder (and its subfolders) known even once it's empty of live PDFs
        folders = set(load_folders(data_dir))
        folders.update(folder_ancestors(path))
        save_folders(data_dir, list(folders))
    else:
        # restoring a folder inside an archived one brings its parents back too
        archived = [a for a in archived if not folder_is_under(path, a)]
    save_archived_folders(data_dir, archived)
    manifest = load_manifest(data_dir)
    now = datetime.datetime.now().isoformat(timespec="seconds")
    n = 0
    for entry in manifest.values():
        if folder_is_under(normalize_folder_path(entry.get("folder")), path):
            if archive and not entry.get("archived"):
                entry["archived"] = now
                n += 1
            elif not archive and entry.get("archived"):
                entry.pop("archived", None)
                n += 1
    if n:
        save_manifest(data_dir, manifest)
    return {"ok": True, "documents": n}


@app.post("/api/library/{file_hash}/archive")
async def api_archive_document(file_hash: str, payload: dict):
    """Archive (archived: true) or restore one PDF. Restoring one whose
    folder is archived brings that folder back (with just this PDF)."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    if bool((payload or {}).get("archived", True)):
        entry["archived"] = datetime.datetime.now().isoformat(timespec="seconds")
    else:
        entry.pop("archived", None)
        folder = normalize_folder_path(entry.get("folder"))
        archived = load_archived_folders(data_dir)
        keep = [a for a in archived if not (folder and folder_is_under(folder, a))]
        if keep != archived:
            save_archived_folders(data_dir, keep)
    save_manifest(data_dir, manifest)
    return {"ok": True}


@app.post("/api/folders")
async def api_create_folder(payload: dict):
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    path = normalize_folder_path((payload or {}).get("path"))
    if not path:
        return JSONResponse({"ok": False, "error": "path is required"}, status_code=400)
    folders = set(load_folders(data_dir))
    folders.update(folder_ancestors(path))
    save_folders(data_dir, list(folders))
    return {"ok": True, "path": path}


@app.post("/api/folders/rename")
async def api_rename_folder(payload: dict):
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    payload = payload or {}
    old_path = normalize_folder_path(payload.get("old_path"))
    new_path = normalize_folder_path(payload.get("new_path"))
    if not old_path or not new_path:
        return JSONResponse({"ok": False, "error": "old_path and new_path are required"}, status_code=400)
    if new_path == old_path:
        return {"ok": True, "path": new_path}
    if new_path.startswith(old_path + FOLDER_SEP):
        return JSONResponse({"ok": False, "error": "cannot move a folder inside itself"}, status_code=400)

    folders = load_folders(data_dir)
    updated_folders = set()
    for f in folders:
        if f == old_path:
            updated_folders.add(new_path)
        elif f.startswith(old_path + FOLDER_SEP):
            updated_folders.add(new_path + f[len(old_path):])
        else:
            updated_folders.add(f)
    updated_folders.update(folder_ancestors(new_path))
    save_folders(data_dir, list(updated_folders))

    manifest = load_manifest(data_dir)
    changed = False
    for entry in manifest.values():
        f = normalize_folder_path(entry.get("folder"))
        if f == old_path:
            entry["folder"] = new_path
            changed = True
        elif f.startswith(old_path + FOLDER_SEP):
            entry["folder"] = new_path + f[len(old_path):]
            changed = True
    if changed:
        save_manifest(data_dir, manifest)
    return {"ok": True, "path": new_path}


@app.delete("/api/folders")
async def api_delete_folder(path: str):
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    target = normalize_folder_path(path)
    if not target:
        return JSONResponse({"ok": False, "error": "path is required"}, status_code=400)

    folders = load_folders(data_dir)
    remaining = [f for f in folders if f != target and not f.startswith(target + FOLDER_SEP)]
    save_folders(data_dir, remaining)

    manifest = load_manifest(data_dir)
    changed = False
    for entry in manifest.values():
        f = normalize_folder_path(entry.get("folder"))
        if f == target or f.startswith(target + FOLDER_SEP):
            entry["folder"] = None
            changed = True
    if changed:
        save_manifest(data_dir, manifest)
    return {"ok": True}


@app.post("/api/library/{file_hash}/folder")
async def api_move_to_folder(file_hash: str, payload: dict):
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    folder = normalize_folder_path((payload or {}).get("folder"))
    entry["folder"] = folder or None
    if folder:
        folders = set(load_folders(data_dir))
        folders.update(folder_ancestors(folder))
        save_folders(data_dir, list(folders))
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True, "folder": entry["folder"]}


# ---------- tag colors ----------
# Every tag (PDF tag or annotation tag - a name shared by both gets one
# color) has a color stored in data_dir/tag_colors.json. A new tag gets the
# first palette color no other tag uses, then generated hues once the
# palette runs out, so no two tags share a color unless the user picks it.
# The first 8 palette colors are the ones tags used to get from hashing
# their name, so existing tags keep their look where that doesn't clash.

TAG_PALETTE = ["#f38ba8", "#fab387", "#f9e2af", "#a6e3a1", "#94e2d5", "#89b4fa", "#cba6f7", "#eba0ac",
               "#f5c2e7", "#d4e157", "#d9a679", "#a6adc8", "#ff79c6", "#5ec8f2", "#e6c07b"]
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _legacy_tag_color(tag: str) -> str:
    """The color the frontend used to derive from the tag name (same hash
    over UTF-16 code units, same 8 colors)."""
    raw = tag.encode("utf-16-le")
    h = 0
    for i in range(0, len(raw), 2):
        h = (h * 31 + int.from_bytes(raw[i:i + 2], "little")) & 0xFFFFFFFF
    return TAG_PALETTE[h % 8]


def next_free_tag_color(used: set) -> str:
    used = {c.lower() for c in used}
    for c in TAG_PALETTE:
        if c not in used:
            return c
    k = 0
    while True:  # golden-angle hues: each new one lands far from the previous ones
        r, g, b = colorsys.hls_to_rgb((k * 0.618033988749895 + 0.08) % 1, 0.72, 0.65)
        c = "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))
        if c not in used:
            return c
        k += 1


def tag_usage(manifest: dict) -> dict:
    """tag -> {"docs": PDFs tagged with it, "notes": annotations tagged with it}."""
    usage = {}
    for entry in manifest.values():
        for t in entry.get("doc_tags") or []:
            usage.setdefault(t, {"docs": 0, "notes": 0})["docs"] += 1
        extra = grouped_extra_parts(entry)  # a cross-page highlight counts once
        for xref, tags in (entry.get("note_tags") or {}).items():
            if int(xref) in extra:
                continue
            for t in tags:
                usage.setdefault(t, {"docs": 0, "notes": 0})["notes"] += 1
    return usage


def ensure_tag_colors(data_dir: Path, manifest: dict) -> dict:
    """Give every tag in use a color, drop colors of tags no longer used,
    and save if anything changed. Returns the tag -> color map."""
    path = data_dir / "tag_colors.json"
    first_run = not path.exists()
    try:
        stored = json.loads(path.read_text())
    except Exception:
        stored = {}
    usage = tag_usage(manifest)
    in_use = sorted(usage, key=str.lower)
    colors = {t: stored[t] for t in in_use if t in stored}
    if first_run:
        # Most-used tags keep their old hashed color first; any tag whose old
        # color is already claimed falls through to a free one below.
        for t in sorted(in_use, key=lambda t: -(usage[t]["docs"] + usage[t]["notes"])):
            legacy = _legacy_tag_color(t)
            if legacy not in colors.values():
                colors[t] = legacy
    for t in in_use:
        if t not in colors:
            colors[t] = next_free_tag_color(set(colors.values()))
    if colors != stored:
        path.write_text(json.dumps(colors, indent=2, ensure_ascii=False))
    return colors


def save_tag_colors(data_dir: Path, colors: dict):
    (data_dir / "tag_colors.json").write_text(json.dumps(colors, indent=2, ensure_ascii=False))


@app.get("/api/tag-colors")
def api_tag_colors():
    """Colors for every tag in use, how much each is used (for Manage tags),
    and the color the next new tag will get (so a tag being typed can be
    previewed in its real color)."""
    data_dir = get_data_dir()
    if data_dir is None:
        return {"colors": {}, "usage": {}, "next": TAG_PALETTE[0]}
    manifest = load_manifest(data_dir)
    colors = ensure_tag_colors(data_dir, manifest)
    return {"colors": colors, "usage": tag_usage(manifest), "next": next_free_tag_color(set(colors.values()))}


@app.post("/api/tags/color")
async def api_set_tag_color(payload: dict):
    data_dir = get_data_dir()
    tag = ((payload or {}).get("tag") or "").strip()
    color = ((payload or {}).get("color") or "").strip().lower()
    if data_dir is None or not tag or not HEX_COLOR_RE.match(color):
        return JSONResponse({"ok": False, "error": "tag and a #rrggbb color are required"}, status_code=400)
    colors = ensure_tag_colors(data_dir, load_manifest(data_dir))
    if tag not in colors:
        return JSONResponse({"ok": False, "error": "unknown tag"}, status_code=404)
    colors[tag] = color
    save_tag_colors(data_dir, colors)
    return {"ok": True}


@app.post("/api/tags/rename")
async def api_rename_tag(payload: dict):
    """Rename a tag on PDFs (kind "doc"), on annotations (kind "note"), or
    on both (no kind). If the new name is already a tag, the two are merged
    and keep that tag's color; otherwise the new name takes the old color."""
    data_dir = get_data_dir()
    old = ((payload or {}).get("old") or "").strip()
    new = ((payload or {}).get("new") or "").strip()
    kind = (payload or {}).get("kind")
    if data_dir is None or not old or not new or kind not in (None, "doc", "note"):
        return JSONResponse({"ok": False, "error": "old and new names are required"}, status_code=400)
    manifest = load_manifest(data_dir)
    colors = ensure_tag_colors(data_dir, manifest)
    if old not in colors:
        return JSONResponse({"ok": False, "error": "unknown tag"}, status_code=404)
    if old == new:
        return {"ok": True}

    def renamed(tags):
        return sorted(set(new if t == old else t for t in tags))

    for entry in manifest.values():
        if kind in (None, "doc") and old in (entry.get("doc_tags") or []):
            entry["doc_tags"] = renamed(entry["doc_tags"])
        if kind in (None, "note"):
            for xref, tags in (entry.get("note_tags") or {}).items():
                if old in tags:
                    entry["note_tags"][xref] = renamed(tags)
    merged = new in colors
    if old in tag_usage(manifest):
        # still used in the other group: it keeps its color, and the new tag
        # split off from it gets an unused one
        if not merged:
            colors[new] = next_free_tag_color(set(colors.values()))
    else:
        old_color = colors.pop(old)
        if not merged:
            colors[new] = old_color
    save_manifest(data_dir, manifest)
    save_tag_colors(data_dir, colors)
    return {"ok": True, "merged": merged}


@app.post("/api/tags/delete")
async def api_delete_tag(payload: dict):
    """Remove a tag from every PDF (kind "doc") or every annotation (kind
    "note") that has it. The PDFs and annotations themselves stay."""
    data_dir = get_data_dir()
    tag = ((payload or {}).get("tag") or "").strip()
    kind = (payload or {}).get("kind")
    if data_dir is None or not tag or kind not in ("doc", "note"):
        return JSONResponse({"ok": False, "error": "tag and kind are required"}, status_code=400)
    manifest = load_manifest(data_dir)
    for entry in manifest.values():
        if kind == "doc" and tag in (entry.get("doc_tags") or []):
            entry["doc_tags"] = [t for t in entry["doc_tags"] if t != tag]
        if kind == "note":
            note_tags = entry.get("note_tags") or {}
            for xref in list(note_tags):
                if tag in note_tags[xref]:
                    note_tags[xref] = [t for t in note_tags[xref] if t != tag]
                    if not note_tags[xref]:
                        del note_tags[xref]
    save_manifest(data_dir, manifest)
    ensure_tag_colors(data_dir, manifest)  # frees its color if nothing uses it any more
    return {"ok": True}


@app.get("/api/tags")
def api_tags_in_use():
    """Every tag already used, for the tag editor's suggestions: PDF tags
    (doc_tags) and annotation tags (note_tags) are kept separate. Reads only
    the manifest, not the PDFs."""
    data_dir = get_data_dir()
    if data_dir is None:
        return {"doc_tags": [], "note_tags": []}
    doc_tags, note_tags = set(), set()
    for entry in load_manifest(data_dir).values():
        doc_tags.update(t for t in (entry.get("doc_tags") or []) if isinstance(t, str))
        for tags in (entry.get("note_tags") or {}).values():
            note_tags.update(t for t in tags if isinstance(t, str))
    return {"doc_tags": sorted(doc_tags, key=str.lower), "note_tags": sorted(note_tags, key=str.lower)}


@app.post("/api/library/{file_hash}/tags")
async def api_set_doc_tags(file_hash: str, payload: dict):
    """Document-level tags (e.g. "Important", "To-read") - separate from
    the per-highlight note_tags. Free-form, same normalize/dedupe rule as
    /api/notes/tags."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    tags = (payload or {}).get("tags")
    if not isinstance(tags, list):
        return JSONResponse({"ok": False, "error": "tags must be a list"}, status_code=400)
    clean_tags = sorted(set(t.strip() for t in tags if isinstance(t, str) and t.strip()))
    entry["doc_tags"] = clean_tags
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True, "tags": clean_tags}


@app.get("/pdf")
def get_pdf(hash: str = None):
    """Serves a document's library copy, so it can be opened in the
    browser's own PDF viewer (e.g. /pdf#page=5 to jump to a specific
    page). Accepts an explicit ?hash= for the document to serve; without
    one, falls back to the currently-open document for backward
    compatibility (e.g. plain /pdf links). The PDF viewer tab always
    passes its own hash explicitly - relying on CURRENT_HASH alone let
    the served file drift to whatever the server last considered "open"
    if it changed between the tab loading and this request landing."""
    ensure_current_doc()
    data_dir = get_data_dir()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse({"error": "no document open"}, status_code=404)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"error": "unknown document"}, status_code=404)
    library_path = library_path_for(data_dir, entry)
    if not library_path.exists():
        return JSONResponse({"error": "file not found"}, status_code=404)
    return FileResponse(
        library_path,
        media_type="application/pdf",
        filename=entry["filename"],
        content_disposition_type="inline",
    )


THUMBNAIL_WIDTHS = (200, 400)  # px; the cover width in the grid, at 1x and 2x, so the browser never resamples
THUMBNAIL_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "chartae" / "thumbnails"
_thumbnail_lock = threading.Lock()  # PyMuPDF isn't thread-safe, and a grid asks for many covers at once


def render_thumbnail(pdf_path: Path, thumb_path: Path, width: int) -> None:
    """Write the first page of a PDF to thumb_path as a JPEG."""
    doc = fitz.open(pdf_path)
    try:
        page = doc[0]
        scale = width / page.rect.width
        data = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("jpeg", jpg_quality=92)
    finally:
        doc.close()
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = thumb_path.with_suffix(".tmp")
    tmp_path.write_bytes(data)
    tmp_path.replace(thumb_path)


@app.get("/api/thumbnail")
def api_thumbnail(hash: str, w: int = THUMBNAIL_WIDTHS[0]):
    """First-page cover of a library PDF. Kept in the user's cache folder, not
    the library, and redrawn whenever the PDF changes (e.g. a new highlight)."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"error": "no library"}, status_code=404)
    entry = load_manifest(data_dir).get(hash)
    if entry is None:
        return JSONResponse({"error": "unknown document"}, status_code=404)
    pdf_path = library_path_for(data_dir, entry)
    if not pdf_path.exists():
        return JSONResponse({"error": "file not found"}, status_code=404)
    if w not in THUMBNAIL_WIDTHS:
        return JSONResponse({"error": "unsupported width"}, status_code=400)
    thumb_path = THUMBNAIL_DIR / f"{hash}-{w}.jpg"
    with _thumbnail_lock:
        if not thumb_path.exists() or thumb_path.stat().st_mtime < pdf_path.stat().st_mtime:
            try:
                render_thumbnail(pdf_path, thumb_path, w)
            except Exception as e:
                return JSONResponse({"error": f"could not render: {e}"}, status_code=500)
    return FileResponse(thumb_path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.get("/api/export")
def api_export(hash: str = "", annotations: int = 1):
    """Download a document's library copy, either as-is (with its
    highlights and comments embedded, readable in any PDF reader) or as a
    clean copy with every annotation stripped. Links aren't annotations in
    this sense and are kept either way; the library copy itself is never
    changed."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"error": "data_dir not configured"}, status_code=400)
    entry = load_manifest(data_dir).get((hash or "").strip())
    if entry is None:
        return JSONResponse({"error": "unknown document"}, status_code=404)
    path = library_path_for(data_dir, entry)
    if not path.exists():
        return JSONResponse({"error": "file not found"}, status_code=404)
    stem = Path(entry.get("filename") or "document.pdf").stem
    if annotations:
        return FileResponse(path, media_type="application/pdf", filename=f"{stem} (annotated).pdf")
    doc = fitz.open(path)
    try:
        for page in doc:
            for annot in list(page.annots() or []):
                page.delete_annot(annot)
        data = doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()
    name = f"{stem} (clean).pdf"
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


def _attach_tags(notes: list, entry: dict) -> list:
    stored = entry.get("note_tags", {})
    for note in notes:
        note["tags"] = stored.get(str(note["xref"]), [])
    return notes


# ---------- highlights that run across a page break ----------
# A PDF highlight annotation belongs to one page, so a highlight across a page
# break is saved as one annotation per page, and the manifest entry's
# "highlight_groups" (a list of [{"page", "xref"}, ...]) records which belong
# together. chartae then treats each group as one highlight: listed once with
# the joined text, and recoloured / commented / tagged / deleted as a whole.
# The first part's page and xref stand for the group in the API.

def highlight_group_of(entry: dict, xref) -> Optional[list]:
    """The group (list of {"page", "xref"}) a highlight belongs to, if any."""
    for parts in entry.get("highlight_groups") or []:
        if any(p["xref"] == int(xref) for p in parts):
            return parts
    return None


def highlight_parts(entry: dict, page, xref) -> list:
    """[(page, xref), ...] - every part of the highlight, or just itself."""
    parts = highlight_group_of(entry, xref)
    return [(p["page"], p["xref"]) for p in parts] if parts else [(int(page), int(xref))]


def _join_across_pages(texts: list) -> str:
    out = ""
    for t in texts:
        t = (t or "").strip()
        if not t:
            continue
        if out.endswith("-") and t[:1].islower():
            out = out[:-1] + t  # a word hyphenated across the page break
        else:
            out = (out + " " + t) if out else t
    return out


def merge_highlight_groups(notes: list, entry: dict) -> list:
    """Collapse each group's per-page notes into one note (kept at the first
    part's place in reading order), with `parts` listing every page's piece
    and `page_end` its last page. Parts deleted outside chartae are skipped."""
    groups = entry.get("highlight_groups") or []
    if not groups:
        return notes
    by_xref = {n["xref"]: n for n in notes}
    replaced, dropped = {}, set()
    for parts in groups:
        found = [by_xref[p["xref"]] for p in parts if p["xref"] in by_xref]
        if len(found) < 2:
            continue
        merged = dict(found[0])
        merged["text"] = _join_across_pages([n.get("text") for n in found])
        merged["comment"] = next((n["comment"] for n in found if n.get("comment")), None)
        merged["parts"] = [{"page": n["page"], "xref": n["xref"], "quads": n.get("quads")} for n in found]
        merged["page_end"] = found[-1]["page"]
        replaced[found[0]["xref"]] = merged
        dropped.update(n["xref"] for n in found[1:])
    return [replaced.get(n["xref"], n) for n in notes if n["xref"] not in dropped]


def grouped_extra_parts(entry: dict) -> set:
    """xrefs of every group's 2nd, 3rd, ... part - so counts treat a group as one."""
    return {p["xref"] for parts in entry.get("highlight_groups") or [] for p in parts[1:]}


@app.get("/api/toc")
def api_toc(hash: str):
    """The PDF's built-in table of contents; empty if it doesn't have one."""
    data_dir = get_data_dir()
    entry = load_manifest(data_dir).get(hash) if data_dir is not None else None
    if entry is None:
        return {"toc": []}
    try:
        doc = fitz.open(library_path_for(data_dir, entry))
        try:
            toc = doc.get_toc(simple=True)
        finally:
            doc.close()
    except Exception as e:
        return JSONResponse({"toc": [], "error": str(e)}, status_code=500)
    return {"toc": [{"level": level, "title": title, "page": page} for level, title, page in toc if page >= 1]}


@app.get("/api/notes")
def api_notes(hash: str = None):
    ensure_current_doc()
    data_dir = get_data_dir()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse({"notes": []})
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"notes": []})
    library_path = library_path_for(data_dir, entry)
    try:
        notes = extract_notes(library_path)
    except Exception as e:
        return JSONResponse({"notes": [], "error": str(e)}, status_code=500)
    return {"notes": merge_highlight_groups(_attach_tags(notes, entry), entry)}


@app.get("/api/links")
def api_links(hash: str = None):
    ensure_current_doc()
    data_dir = get_data_dir()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse({"links": []})
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"links": []})
    library_path = library_path_for(data_dir, entry)
    try:
        # copies: the cached list itself must not grow
        links = list(cached_for_file("links", library_path, lambda: extract_links(library_path)))
        links += extract_citation_links(library_path, manifest, file_hash)
    except Exception as e:
        return JSONResponse({"links": [], "error": str(e)}, status_code=500)
    return {"links": links}


@app.get("/api/citation-index")
def api_citation_index():
    """A lightweight, library-wide (author surname, year) -> doc index for
    the frontend to link matching citations inline in the notes list -
    unlike the PDF-view citation links, this needs no page text or
    bounding boxes, just enough to test a note's excerpt text against."""
    data_dir = get_data_dir()
    if data_dir is None:
        return {"index": []}
    manifest = load_manifest(data_dir)
    out = []
    for h, entry in manifest.items():
        meta = entry.get("metadata") or {}
        if not meta.get("found"):
            continue
        authors = meta.get("authors") or []
        year = str(meta.get("year") or "").strip()
        if not authors or not authors[0] or not year:
            continue
        surname = authors[0].split()[-1]
        if not surname:
            continue
        # every author's surname too (an author string can hold several
        # names joined by "and"), for citations that name a co-author first
        surnames = [n.split()[-1] for a in authors if isinstance(a, str)
                    for n in re.split(r"\s+(?:and|&)\s+", a) if n.split()]
        out.append({"hash": h, "filename": entry.get("filename"), "surname": surname,
                    "surnames": surnames, "year": year[:4]})
    return {"index": out}


@app.get("/api/graph")
def api_graph():
    """Library citation graph: a node per document, and a directed edge
    A -> B whenever A's text has an APA citation that matches B's resolved
    author/year (the same matching the PDF view's citation links use, via
    build_citation_index). The expensive part - reading each PDF's text -
    is cached per PDF in graph_cache.json, keyed by file size+mtime, so
    only new or changed PDFs are rescanned; matching against the library
    is redone every call because it depends on the other documents'
    metadata."""
    data_dir = get_data_dir()
    if data_dir is None:
        return {"nodes": [], "edges": []}
    manifest = load_manifest(data_dir)
    cache_path = data_dir / "graph_cache.json"
    try:
        cache = json.loads(cache_path.read_text())
    except Exception:
        cache = {}
    new_cache = {}
    nodes, edges = [], []
    dirty = False
    for h, entry in manifest.items():
        if entry.get("archived"):  # out of the graph, but keep its scan
            if h in cache:
                new_cache[h] = cache[h]
            continue
        meta = entry.get("metadata") or {}
        nodes.append({
            "hash": h,
            "title": meta.get("title") or entry.get("filename") or h,
            "authors": meta.get("authors") or [],
            "year": str(meta.get("year") or "")[:4],
            "found": bool(meta.get("found")),
            # for the graph's "Color by" options
            "type": normalize_type(meta.get("type")) if meta.get("found") else "",
            "journal": meta.get("journal") or "",
            "folder": entry.get("folder") or "",
            "tags": entry.get("doc_tags") or [],
            "added_at": entry.get("added_at") or "",
            "last_opened": entry.get("last_opened") or "",
        })
        try:
            path = library_path_for(data_dir, entry)
            st = path.stat()
            sig = f"{st.st_size}:{st.st_mtime_ns}"
        except Exception:
            continue
        cached = cache.get(h)
        if cached and cached.get("sig") == sig:
            keys = cached.get("keys") or []
        else:
            try:
                keys = [list(k) for k in extract_citation_keys(path)]
            except Exception:
                continue
            dirty = True
        new_cache[h] = {"sig": sig, "keys": keys}
        index = build_citation_index(manifest, h)
        seen = set()
        for surname, year in keys:
            targets = index.get((surname, year))
            if targets and targets[0][0] not in seen:
                seen.add(targets[0][0])
                edges.append({"from": h, "to": targets[0][0]})
    if dirty or set(new_cache) != set(cache):
        try:
            cache_path.write_text(json.dumps(new_cache))
        except Exception:
            pass
    return {"nodes": nodes, "edges": edges}


CITED_BY_MAX_AGE = datetime.timedelta(days=30)  # counts change slowly


@app.get("/api/graph/cited-by")
def api_graph_cited_by():
    """How often each library document is cited worldwide, per OpenAlex
    (for the graph's "Citations (OpenAlex)" coloring). Looked up by
    OpenAlex id or DOI, 50 per request, and cached in cited_by_cache.json
    for a month; documents with neither, or that OpenAlex doesn't know,
    are left out."""
    data_dir = get_data_dir()
    if data_dir is None:
        return {"counts": {}}
    manifest = load_manifest(data_dir)
    cache_path = data_dir / "cited_by_cache.json"
    try:
        cache = json.loads(cache_path.read_text())
    except Exception:
        cache = {}
    now = datetime.datetime.now()
    by_oa, by_doi = {}, {}
    for h, entry in manifest.items():
        meta = entry.get("metadata") or {}
        hit = cache.get(h)
        if hit:
            try:
                if now - datetime.datetime.fromisoformat(hit["t"]) < CITED_BY_MAX_AGE:
                    continue
            except Exception:
                pass
        oa = (meta.get("openalex_id") or "").rstrip("/").rsplit("/", 1)[-1]
        doi = clean_doi(meta.get("doi") or "").lower()
        if re.fullmatch(r"W\d+", oa):
            by_oa[oa] = h
        elif doi:
            by_doi[doi] = h
    dirty = False
    new_ids = {}
    for field, wanted in (("openalex", by_oa), ("doi", by_doi)):
        keys = list(wanted)
        for i in range(0, len(keys), 50):
            chunk = keys[i:i + 50]
            try:
                resp = _openalex_request(OPENALEX_URL, params={
                    "filter": f"{field}:" + "|".join(chunk),
                    "select": "id,doi,cited_by_count", "per-page": 50,
                }, timeout=10)
                resp.raise_for_status()
                results = resp.json().get("results", [])
            except Exception:
                continue
            # what OpenAlex doesn't return is remembered too, so it isn't
            # asked again on every call until the entry is stale: with the
            # number it had before, if any, else n: None
            for key in chunk:
                prev = cache.get(wanted[key]) or {}
                cache[wanted[key]] = {"n": prev.get("n"), "t": now.isoformat()}
            dirty = True
            for work in results:
                if field == "openalex":
                    key = (work.get("id") or "").rsplit("/", 1)[-1]
                else:
                    key = clean_doi(work.get("doi") or "").lower()
                h = wanted.get(key)
                if h:
                    cache[h] = {"n": int(work.get("cited_by_count") or 0), "t": now.isoformat()}
                    if field == "doi":
                        new_ids[h] = work.get("id") or ""
    remember_openalex_ids(data_dir, new_ids)
    if dirty:
        try:
            cache_path.write_text(json.dumps(cache))
        except Exception:
            pass
    return {"counts": {h: v["n"] for h, v in cache.items() if h in manifest and v.get("n") is not None}}


# ---------- citations of a document: what it cites, and who cites it ----------
# Collected from one source, chosen in the Overview tab: OpenAlex (references
# and citing works both from OpenAlex) or Crossref (the reference list
# deposited with Crossref; citing works from OpenCitations' index of Crossref
# DOIs, their records from Crossref). Whether a free copy exists comes from
# OpenAlex's open-access data in both cases. Lists are cached per document in
# <data>/references/ for a week.

REFS_MAX_AGE = datetime.timedelta(days=7)
REFS_LIMIT = 200         # citing works: the most cited ones
REFS_CITES_LIMIT = 1000  # a reference list: all of it, short of a huge one
OPENCITATIONS_URL = "https://api.opencitations.net/index/v2/citations/doi:"
OA_REF_SELECT = ("id,doi,display_name,publication_year,type,authorships,primary_location,biblio,"
                 "open_access,best_oa_location,abstract_inverted_index,cited_by_count,referenced_works")


def _openalex_abstract(inv: Optional[dict]) -> str:
    if not inv:
        return ""
    words = sorted((i, w) for w, idxs in inv.items() for i in idxs)
    return " ".join(w for _, w in words)


def _jats_to_text(text: str) -> str:
    text = re.sub(r"<jats:title>.*?</jats:title>", " ", text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _title_close(a: str, b: str) -> bool:
    import difflib
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio() > 0.85


def _ref_record(meta: dict, abstract: str = "", text: str = "") -> dict:
    """One entry of a list: its metadata, APA reference (or the raw reference
    text when nothing better is known) and abstract."""
    meta = {k: meta.get(k) for k in ("type", "title", "authors", "editors", "year", "journal", "doi",
                                     "volume", "issue", "first_page", "last_page", "publisher",
                                     "url", "openalex_id")}
    meta["doi"] = clean_doi(meta.get("doi") or "")
    for k, v in list(meta.items()):
        if v is None:
            meta[k] = [] if k in ("authors", "editors") else ""
    apa = build_apa(dict(EMPTY_METADATA, **meta)) if (meta.get("title") and meta.get("authors")) else ""
    return {"meta": meta, "apa": apa or text or meta.get("title") or "", "abstract": abstract,
            "pdf_url": "", "oa_url": "", "is_oa": False, "cited_by": None}


def _oa_fields(work: dict) -> dict:
    best = work.get("best_oa_location") or {}
    oa = work.get("open_access") or {}
    return {"pdf_url": best.get("pdf_url") or "",
            "oa_url": best.get("landing_page_url") or oa.get("oa_url") or "",
            "is_oa": bool(oa.get("is_oa"))}


def _ref_from_openalex(work: dict) -> dict:
    rec = _ref_record(metadata_from_openalex(work), _openalex_abstract(work.get("abstract_inverted_index")))
    rec.update(_oa_fields(work))
    rec["cited_by"] = work.get("cited_by_count")
    return rec


def _openalex_get(params: dict) -> dict:
    resp = _openalex_request(OPENALEX_URL, params=params, timeout=15)
    resp.raise_for_status()
    return resp.json()


def _openalex_batch(field: str, keys: list, select: str = OA_REF_SELECT) -> dict:
    """OpenAlex works by id ("openalex") or DOI ("doi"), 50 per request,
    keyed by the bare id / lowercase DOI."""
    found = {}
    for i in range(0, len(keys), 50):
        chunk = keys[i:i + 50]
        try:
            results = _openalex_get({"filter": f"{field}:" + "|".join(chunk), "select": select,
                                     "per-page": 50}).get("results", [])
        except Exception:
            continue
        for w in results:
            key = (w.get("id") or "").rsplit("/", 1)[-1] if field == "openalex" else clean_doi(w.get("doi") or "").lower()
            found[key] = w
    return found


def _crossref_batch(dois: list) -> dict:
    """Crossref records by DOI (lowercase), 50 per request."""
    found = {}
    for i in range(0, len(dois), 50):
        chunk = dois[i:i + 50]
        try:
            resp = requests.get(CROSSREF_URL, params={"filter": ",".join(f"doi:{d}" for d in chunk),
                                                      "rows": len(chunk)}, timeout=20)
            resp.raise_for_status()
            items = resp.json().get("message", {}).get("items", [])
        except Exception:
            continue
        for it in items:
            found[(it.get("DOI") or "").lower()] = it
    return found


def _add_oa_from_openalex(records: list):
    dois = [r["meta"]["doi"].lower() for r in records if r["meta"].get("doi")]
    works = _openalex_batch("doi", dois, "id,doi,open_access,best_oa_location,cited_by_count")
    for r in records:
        w = works.get((r["meta"].get("doi") or "").lower())
        if w:
            r.update(_oa_fields(w))
            r["meta"]["openalex_id"] = r["meta"].get("openalex_id") or w.get("id") or ""
            if r.get("cited_by") is None:
                r["cited_by"] = w.get("cited_by_count")


def _find_openalex_work(meta: dict) -> Optional[dict]:
    oa = (meta.get("openalex_id") or "").rstrip("/").rsplit("/", 1)[-1]
    sel = {"select": OA_REF_SELECT}
    try:
        if re.fullmatch(r"W\d+", oa):
            resp = _openalex_request(f"{OPENALEX_URL}/{oa}", params=sel, timeout=15)
            if resp.status_code == 200:
                return resp.json()
        doi = clean_doi(meta.get("doi") or "")
        if doi:
            resp = _openalex_request(f"{OPENALEX_URL}/https://doi.org/{doi}", params=sel, timeout=15)
            if resp.status_code == 200:
                return resp.json()
        if meta.get("title"):
            for w in _openalex_get({"search": meta["title"], "per-page": 3, **sel}).get("results", []):
                if _title_close(w.get("display_name") or "", meta["title"]):
                    return w
    except Exception:
        pass
    return None


def _find_crossref_doi(meta: dict) -> str:
    doi = clean_doi(meta.get("doi") or "")
    if doi or not meta.get("title"):
        return doi
    item = crossref_lookup(" ".join([meta["title"]] + list(meta.get("authors") or [])[:1]))
    if item and _title_close((item.get("title") or [""])[0], meta["title"]):
        return item.get("DOI") or ""
    return ""


def collect_references(meta: dict, kind: str, source: str) -> dict:
    """{"items": [...], "total": n, "error": msg} for kind "cites" or "citedby".
    With source "openalex", "openalex_id" in the result is the work found."""
    if source == "openalex":
        root = _find_openalex_work(meta)
        if root is None:
            return {"items": [], "total": 0, "error": "OpenAlex doesn't know this document - check its title or DOI."}
        root_id = (root.get("id") or "").rsplit("/", 1)[-1]
        if not meta.get("openalex_id"):
            meta["found_openalex_id"] = root_id
        if kind == "cites":
            ids = [i.rsplit("/", 1)[-1] for i in (root.get("referenced_works") or [])]
            works = _openalex_batch("openalex", ids[:REFS_CITES_LIMIT])
            items = [_ref_from_openalex(works[i]) for i in ids[:REFS_CITES_LIMIT] if i in works]
            return {"items": items, "total": len(ids)}
        data = _openalex_get({"filter": f"cites:{root_id}", "select": OA_REF_SELECT,
                              "sort": "cited_by_count:desc", "per-page": REFS_LIMIT})
        items = [_ref_from_openalex(w) for w in data.get("results", [])]
        return {"items": items, "total": (data.get("meta") or {}).get("count", len(items))}

    doi = _find_crossref_doi(meta)
    if not doi:
        return {"items": [], "total": 0, "error": "Crossref needs this document's DOI - none is set or found."}
    if kind == "cites":
        root = crossref_lookup_by_doi(doi)
        if root is None:
            return {"items": [], "total": 0, "error": "Crossref doesn't know this DOI."}
        refs = (root.get("reference") or [])[:REFS_CITES_LIMIT]
        full = _crossref_batch([r["DOI"].lower() for r in refs if r.get("DOI")])
        items = []
        for r in refs:
            it = full.get((r.get("DOI") or "").lower())
            if it:
                items.append(_ref_record(metadata_from_crossref(it), _jats_to_text(it.get("abstract") or "")))
                continue
            authors = [r["author"]] if r.get("author") else []
            title = r.get("article-title") or r.get("volume-title") or r.get("series-title") or ""
            items.append(_ref_record({"title": title, "authors": authors, "year": r.get("year") or "",
                                      "journal": r.get("journal-title") or "", "doi": r.get("DOI") or "",
                                      "volume": r.get("volume") or "", "first_page": r.get("first-page") or ""},
                                     text=r.get("unstructured") or ""))
        _add_oa_from_openalex(items)
        return {"items": items, "total": len(root.get("reference") or []),
                "note": "" if root.get("reference") else "The publisher hasn't deposited this document's reference list with Crossref."}
    try:
        resp = requests.get(OPENCITATIONS_URL + doi, timeout=30)
        resp.raise_for_status()
        rows = resp.json()
    except Exception:
        return {"items": [], "total": 0, "error": "Couldn't reach OpenCitations (Crossref citing works)."}
    citing = []
    for row in rows:
        m = re.search(r"\bdoi:(\S+)", row.get("citing") or "")
        if m and m.group(1).lower() not in citing:
            citing.append(m.group(1).lower())
    full = _crossref_batch(citing[:REFS_LIMIT])
    items = [_ref_record(metadata_from_crossref(full[d]), _jats_to_text(full[d].get("abstract") or ""))
             for d in citing[:REFS_LIMIT] if d in full]
    _add_oa_from_openalex(items)
    return {"items": items, "total": len(citing)}


def _library_index(manifest: dict) -> tuple:
    by_doi, by_oa = {}, {}
    for h, entry in manifest.items():
        meta = entry.get("metadata") or {}
        doi = clean_doi(meta.get("doi") or "").lower()
        oa = (meta.get("openalex_id") or "").rsplit("/", 1)[-1]
        if doi:
            by_doi[doi] = h
        if oa:
            by_oa[oa] = h
    return by_doi, by_oa


@app.get("/api/references")
def api_references(hash: str = "", kind: str = "cites", source: str = "openalex", refresh: int = 0):
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    if kind not in ("cites", "citedby") or source not in ("openalex", "crossref"):
        return JSONResponse({"ok": False, "error": "bad kind or source"}, status_code=400)
    manifest = load_manifest(data_dir)
    file_hash = hash or CURRENT_HASH
    entry = manifest.get(file_hash or "")
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    meta = entry.get("metadata") or {}
    cache_dir = data_dir / "references"
    cache_path = cache_dir / f"{file_hash}-{source}-{kind}.json"
    # the cache is only good for the metadata it was looked up with (the
    # saved OpenAlex id follows these two: it is cleared when either changes)
    lookup_key = "|".join([clean_doi(meta.get("doi") or "").lower(), meta.get("title") or ""])
    data = None
    if not refresh:
        try:
            cached = json.loads(cache_path.read_text())
            if (cached.get("key") == lookup_key and
                    datetime.datetime.now() - datetime.datetime.fromisoformat(cached["t"]) < REFS_MAX_AGE):
                data = cached["data"]
        except Exception:
            pass
    if data is None:
        try:
            data = collect_references(meta, kind, source)
        except Exception as e:
            return {"ok": False, "error": f"Lookup failed: {e}"}
        if meta.get("found_openalex_id"):
            remember_openalex_ids(data_dir, {file_hash: meta.pop("found_openalex_id")})
        if not data.get("error"):
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps({"key": lookup_key, "t": datetime.datetime.now().isoformat(),
                                                  "data": data}, ensure_ascii=False))
            except Exception:
                pass
    by_doi, by_oa = _library_index(manifest)
    for r in data.get("items", []):
        m = r["meta"]
        r["in_library"] = (by_doi.get((m.get("doi") or "").lower())
                           or by_oa.get((m.get("openalex_id") or "").rsplit("/", 1)[-1]) or None)
    return {"ok": True, **data}


def _public_http_url(url: str) -> bool:
    """Only http(s) to a host on the internet: a URL from a citation database
    must not make chartae fetch from this machine or the local network."""
    import ipaddress
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        for info in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return False
        return True
    except Exception:
        return False


PDF_MAX_BYTES = 150 * 1024 * 1024


def _fetch_pdf(url: str, depth: int = 0) -> Optional[bytes]:
    """The PDF at url; when the page is HTML that names its PDF (the
    citation_pdf_url tag most publishers and repositories set), that PDF."""
    from urllib.parse import urljoin
    if not _public_http_url(url):
        return None
    try:
        with requests.get(url, timeout=30, stream=True, allow_redirects=True, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) chartae",
                "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.5"}) as resp:
            if resp.status_code != 200 or not _public_http_url(resp.url):
                return None
            data = b""
            for chunk in resp.iter_content(65536):
                data += chunk
                if len(data) > PDF_MAX_BYTES:
                    return None
            final_url = resp.url
    except Exception:
        return None
    if b"%PDF" in data[:1024]:
        return data[data.index(b"%PDF"):]
    if depth == 0:
        html = data[:2_000_000].decode("utf-8", "ignore")
        m = (re.search(r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)', html, re.I)
             or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url', html, re.I))
        if m:
            return _fetch_pdf(urljoin(final_url, m.group(1).replace("&amp;", "&")), depth + 1)
    return None


@app.post("/api/references/import")
def api_import_reference(payload: dict):
    """Download a reference's free copy into the library, with the
    reference's metadata, in the given folder."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    payload = payload or {}
    meta = payload.get("meta") or {}
    data = None
    for url in (payload.get("pdf_url"), payload.get("oa_url")):
        if url and isinstance(url, str):
            data = _fetch_pdf(url)
            if data:
                break
    if not data:
        return {"ok": False, "error": "Couldn't download a PDF - the site may need a browser. Open the link and add it by hand."}
    try:
        fitz.open(stream=data, filetype="pdf").close()
    except Exception:
        return {"ok": False, "error": "What was downloaded isn't a readable PDF."}
    name = compute_display_filename(dict(EMPTY_METADATA, **meta), "reference.pdf")
    file_hash = import_pdf_bytes(data, name, original_path=None)
    manifest = load_manifest(data_dir)
    entry = manifest[file_hash]
    if not (entry.get("metadata") or {}).get("found"):
        fields = {k: meta[k] for k in ("type", "title", "authors", "editors", "year", "journal", "doi",
                                       "volume", "issue", "first_page", "last_page", "publisher", "url")
                  if meta.get(k)}
        if "year" in fields:
            fields["year"] = str(fields["year"])  # stored as text, as the form saves it
        apply_metadata(data_dir, entry, fields)
        if meta.get("openalex_id"):
            entry["metadata"]["openalex_id"] = meta["openalex_id"]
    folder = normalize_folder_path(payload.get("folder"))
    if folder and not entry.get("folder"):
        entry["folder"] = folder
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True, "hash": file_hash, "filename": entry["filename"]}


@app.get("/api/abstract")
def api_abstract(hash: str = None):
    ensure_current_doc()
    data_dir = get_data_dir()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return {"abstract": None, "overridden": False}
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return {"abstract": None, "overridden": False}
    override = entry.get("abstract_override")
    if override is not None:
        return {"abstract": override, "overridden": True}
    library_path = library_path_for(data_dir, entry)
    try:
        abstract = extract_abstract(library_path)
    except Exception:
        abstract = None
    return {"abstract": abstract, "overridden": False}


# Auto-detected abstract per PDF hash, kept in memory so the library search
# only reads each PDF's first pages once per run. A PDF's content is fixed
# for its hash, so entries never go stale; user-written overrides are not
# included here (the page reads those from the manifest entry itself).
_ABSTRACT_CACHE: dict = {}


@app.get("/api/abstracts")
def api_abstracts():
    """Detected abstract text for every PDF ("" when none), for the library
    search. Cached per hash after the first call."""
    data_dir = get_data_dir()
    if data_dir is None:
        return {"abstracts": {}}
    out = {}
    for h, entry in load_manifest(data_dir).items():
        if h not in _ABSTRACT_CACHE:
            try:
                _ABSTRACT_CACHE[h] = extract_abstract(library_path_for(data_dir, entry)) or ""
            except Exception:
                _ABSTRACT_CACHE[h] = ""
        out[h] = _ABSTRACT_CACHE[h]
    return {"abstracts": out}


@app.post("/api/abstract")
async def api_set_abstract(payload: dict):
    """Save a user-edited abstract, or (with reset: true) clear the
    override so /api/abstract falls back to auto-detection again."""
    payload = payload or {}
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    file_hash = (payload.get("hash") or "").strip()
    if not file_hash:
        return JSONResponse({"ok": False, "error": "hash is required"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    if payload.get("reset"):
        entry["abstract_override"] = None
    else:
        entry["abstract_override"] = payload.get("text") or ""
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True}


@app.get("/api/reading-notes")
def api_get_reading_notes(hash: str = None):
    ensure_current_doc()
    data_dir = get_data_dir()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return {"text": ""}
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return {"text": ""}
    return {"text": entry.get("reading_notes") or ""}


@app.post("/api/reading-notes")
async def api_set_reading_notes(payload: dict):
    payload = payload or {}
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    file_hash = (payload.get("hash") or "").strip()
    if not file_hash:
        return JSONResponse({"ok": False, "error": "hash is required"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    entry["reading_notes"] = payload.get("text") or ""
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True}


# ---------- writing: Markdown documents of the user's own, tied to no PDF ----------
# Each is data_dir/writing/<id>.md; writing/index.json keeps their titles
# and dates. Deleting moves the file to writing/trash/ rather than erasing it.

WRITING_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_writing_lock = threading.Lock()


def _writing_dir(data_dir: Path) -> Path:
    d = data_dir / "writing"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_writing_index(data_dir: Path) -> dict:
    path = _writing_dir(data_dir) / "index.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _save_writing_index(data_dir: Path, index: dict):
    path = _writing_dir(data_dir) / "index.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2, ensure_ascii=False))
    tmp.replace(path)


def _writing_snippet(text: str) -> str:
    lines = [l.strip().lstrip("#>*-+ ").strip() for l in text.splitlines()]
    return " ".join(l for l in lines if l)[:240]


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _writing_item(data_dir: Path, wid: str, meta: dict) -> dict:
    path = _writing_dir(data_dir) / f"{wid}.md"
    try:
        text = path.read_text()
    except OSError:
        text = ""
    return {"id": wid, "title": meta.get("title") or "Untitled", "created": meta.get("created"),
            "modified": meta.get("modified"), "snippet": _writing_snippet(text),
            "words": len(text.split()), "archived": meta.get("archived")}


def _writing_or_404(wid: str):
    data_dir = get_data_dir()
    if data_dir is None:
        return None, None, JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    if not WRITING_ID_RE.match(wid or ""):
        return None, None, JSONResponse({"ok": False, "error": "bad id"}, status_code=400)
    index = _load_writing_index(data_dir)
    if wid not in index:
        return None, None, JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    return data_dir, index, None


@app.get("/api/writing")
def api_list_writing():
    data_dir = get_data_dir()
    if data_dir is None:
        return {"items": []}
    index = _load_writing_index(data_dir)
    items = [_writing_item(data_dir, wid, meta) for wid, meta in index.items()]
    items.sort(key=lambda i: i.get("modified") or "", reverse=True)
    return {"items": items}


@app.post("/api/writing")
async def api_create_writing(payload: dict = None):
    payload = payload or {}
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    title = (payload.get("title") or "").strip() or "Untitled"
    text = payload.get("text") or ""
    with _writing_lock:
        index = _load_writing_index(data_dir)
        wid = os.urandom(6).hex()
        while wid in index:
            wid = os.urandom(6).hex()
        (_writing_dir(data_dir) / f"{wid}.md").write_text(text)
        now = _now_iso()
        index[wid] = {"title": title, "created": now, "modified": now}
        _save_writing_index(data_dir, index)
    return {"ok": True, "item": _writing_item(data_dir, wid, index[wid])}


@app.get("/api/writing/{wid}")
def api_get_writing(wid: str):
    data_dir, index, err = _writing_or_404(wid)
    if err:
        return err
    try:
        text = (_writing_dir(data_dir) / f"{wid}.md").read_text()
    except OSError:
        text = ""
    return {"id": wid, "title": index[wid].get("title") or "Untitled", "text": text}


@app.post("/api/writing/{wid}")
async def api_update_writing(wid: str, payload: dict):
    payload = payload or {}
    with _writing_lock:
        data_dir, index, err = _writing_or_404(wid)
        if err:
            return err
        if "text" in payload:
            (_writing_dir(data_dir) / f"{wid}.md").write_text(payload.get("text") or "")
        if "title" in payload:
            index[wid]["title"] = (payload.get("title") or "").strip() or "Untitled"
        if "archived" in payload:  # archive / restore: not an edit, so "modified" stays
            if payload.get("archived"):
                index[wid]["archived"] = _now_iso()
            else:
                index[wid].pop("archived", None)
        if "text" in payload or "title" in payload:
            index[wid]["modified"] = _now_iso()
        _save_writing_index(data_dir, index)
        return {"ok": True, "item": _writing_item(data_dir, wid, index[wid])}


@app.delete("/api/writing/{wid}")
def api_delete_writing(wid: str):
    with _writing_lock:
        data_dir, index, err = _writing_or_404(wid)
        if err:
            return err
        wdir = _writing_dir(data_dir)
        trash = wdir / "trash"
        trash.mkdir(exist_ok=True)
        src = wdir / f"{wid}.md"
        title = re.sub(r"[^\w\- ]+", "", index[wid].get("title") or "Untitled").strip()[:60] or "Untitled"
        if src.exists():
            shutil.move(str(src), str(trash / f"{title} - {wid}.md"))
        del index[wid]
        _save_writing_index(data_dir, index)
    return {"ok": True}


# ---- spelling: the system's Hunspell dictionaries, checked with the hunspell program ----
# Dictionaries are the .aff/.dic pairs Arch's hunspell-* packages install in
# /usr/share/hunspell (install.sh adds English and pre-agreement European
# Portuguese when they're missing). One long-running `hunspell -a` per
# dictionary checks words one at a time; answers are cached.
SPELL_DIRS = [Path.home() / ".local/share/hunspell", Path("/usr/local/share/hunspell"),
              Path("/usr/share/hunspell"), Path("/usr/share/myspell/dicts")]
SPELL_CODE_RE = re.compile(r"^[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]+)*$")
SPELL_MAX_WORDS = 5000      # per request
SPELL_MAX_LEN = 60          # longer "words" are never checked
SPELL_MAX_SUGGESTIONS = 6


def spell_dictionaries() -> dict:
    """{code: path without extension} for every installed dictionary. Aliases
    (en_AG.dic -> en_GB-large.dic, myspell's links into /usr/share/hunspell)
    are left out, so each dictionary is listed once - under the real file's
    name, or a shorter alias it starts with (en_GB for en_GB-large)."""
    by_real = {}   # real .dic -> {code: path}, first directory wins per code
    seen_codes = set()
    for d in SPELL_DIRS:
        try:
            dics = sorted(d.glob("*.dic"))
        except OSError:
            continue
        for dic in dics:
            code = dic.stem
            if code in seen_codes or not SPELL_CODE_RE.match(code) or not dic.with_suffix(".aff").exists():
                continue
            try:
                real = dic.resolve()
            except OSError:
                continue
            seen_codes.add(code)
            by_real.setdefault(real, {})[code] = str(dic.with_suffix(""))
    found = {}
    for real, names in by_real.items():
        stem = real.stem
        short = sorted((c for c in names if c != stem and stem.startswith(c)), key=len)
        code = short[0] if short else (stem if stem in names else sorted(names)[0])
        found[code] = names[code]
    return dict(sorted(found.items()))


class _Speller:
    """One `hunspell -a` process for one dictionary."""

    def __init__(self, path: str):
        self.proc = subprocess.Popen(
            ["hunspell", "-a", "-i", "utf-8", "-d", path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1)
        self.proc.stdout.readline()  # the version banner
        self.lock = threading.Lock()

    def check(self, word: str):
        """None if the word is right, else a list of suggestions (maybe empty)."""
        with self.lock:
            # "^" makes hunspell read the rest of the line as text, never as a command
            self.proc.stdin.write("^" + word + "\n")
            self.proc.stdin.flush()
            bad, suggestions = False, []
            while True:
                line = self.proc.stdout.readline()
                if line == "":
                    raise RuntimeError("hunspell stopped")
                line = line.rstrip("\n")
                if not line:
                    break
                if line[0] == "&":
                    bad = True
                    suggestions += [s.strip() for s in line.split(":", 1)[1].split(",")]
                elif line[0] == "#":
                    bad = True
        return suggestions if bad else None

    def close(self):
        try:
            self.proc.kill()
        except Exception:
            pass


_spellers: dict = {}
_spell_cache: dict = {}   # (code, word) -> None or suggestions
_spellers_lock = threading.Lock()


def _speller(code: str) -> Optional[_Speller]:
    with _spellers_lock:
        sp = _spellers.get(code)
        if sp is not None and sp.proc.poll() is None:
            return sp
        path = spell_dictionaries().get(code)
        if not path or not shutil.which("hunspell"):
            return None
        sp = _spellers[code] = _Speller(path)
        return sp


def _spell_check_word(code: str, word: str):
    key = (code, word)
    if key in _spell_cache:
        return _spell_cache[key]
    sp = _speller(code)
    if sp is None:
        return None
    try:
        result = sp.check(word)
    except Exception:
        sp.close()
        return None
    if len(_spell_cache) > 200_000:
        _spell_cache.clear()
    _spell_cache[key] = result
    return result


def _spell_words_path(data_dir: Path) -> Path:
    return data_dir / "spelling-words.txt"


def load_spell_words(data_dir: Optional[Path]) -> list:
    """The words the user added to their own dictionary, one per line."""
    if data_dir is None:
        return []
    try:
        lines = _spell_words_path(data_dir).read_text().splitlines()
    except OSError:
        return []
    return [w.strip() for w in lines if w.strip()]


def save_spell_words(data_dir: Path, words: list):
    words = sorted({w.strip() for w in words if w.strip() and "\n" not in w}, key=str.casefold)
    path = _spell_words_path(data_dir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(w + "\n" for w in words))
    os.replace(tmp, path)
    return words


_spell_words_lock = threading.Lock()


@app.get("/api/spell")
def api_spell_info():
    return {"hunspell": bool(shutil.which("hunspell")), "dictionaries": list(spell_dictionaries()),
            "words": load_spell_words(get_data_dir())}


@app.post("/api/spell/check")
def api_spell_check(payload: dict):
    """{langs: [codes], words: [...]} -> {bad: {word: [suggestions]}}. A word
    is right if any of the languages, or the user's own word list, has it."""
    installed = spell_dictionaries()
    langs = [c for c in (payload.get("langs") or []) if isinstance(c, str) and c in installed]
    words = [w for w in (payload.get("words") or [])[:SPELL_MAX_WORDS]
             if isinstance(w, str) and 0 < len(w) <= SPELL_MAX_LEN and "\n" not in w and "\r" not in w]
    if not langs:
        return {"bad": {}}
    own = {w.casefold() for w in load_spell_words(get_data_dir())}
    bad = {}
    for w in words:
        if w.casefold() in own:
            continue
        # typographic apostrophes as the dictionaries spell them
        plain = w.replace("’", "'")
        results = [_spell_check_word(code, plain) for code in langs]
        if any(r is None for r in results):
            continue
        seen, merged = set(), []
        for r in results:
            for s in r:
                if s and s not in seen:
                    seen.add(s)
                    merged.append(s)
        bad[w] = merged[:SPELL_MAX_SUGGESTIONS]
    return {"bad": bad}


@app.post("/api/spell/words")
def api_spell_words(payload: dict):
    """{add: word} adds one word to the user's dictionary, {words: [...]}
    replaces the whole list."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    with _spell_words_lock:
        if isinstance(payload.get("words"), list):
            words = [w for w in payload["words"] if isinstance(w, str)]
        else:
            add = payload.get("add")
            if not isinstance(add, str) or not add.strip() or len(add) > SPELL_MAX_LEN:
                return JSONResponse({"ok": False, "error": "no word"}, status_code=400)
            words = load_spell_words(data_dir) + [add]
        return {"ok": True, "words": save_spell_words(data_dir, words)}


@app.get("/api/library/notes")
def api_library_notes():
    """Every annotation across every PDF in the library, each tagged with
    which file it came from - for the home-screen global search. Reads
    every library file on each call rather than caching, so results are
    always current; acceptable for a personal library's typical size."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"notes": []})
    manifest = load_manifest(data_dir)
    all_notes = []
    for file_hash, entry in manifest.items():
        if entry.get("archived"):
            continue
        library_path = library_path_for(data_dir, entry)
        try:
            notes = extract_notes(library_path)
        except Exception:
            continue
        notes = merge_highlight_groups(_attach_tags(notes, entry), entry)
        for note in notes:
            note["hash"] = file_hash
            note["filename"] = entry.get("filename", "untitled.pdf")
            all_notes.append(note)
    return {"notes": all_notes}


@app.post("/api/notes/highlight")
@one_pdf_edit_at_a_time
def api_add_highlight(payload: dict):
    data_dir = get_data_dir()
    payload = payload or {}
    # Explicit hash from the caller, not just CURRENT_HASH: the PDF tab
    # can be showing a document that's no longer the server's "current"
    # one (switched documents, a stale in-flight request, etc.), and
    # without this a highlight could get written into the wrong file.
    file_hash = (payload.get("hash") or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)

    # One page ("page" + "rects"), or a selection across pages as "parts":
    # [{"page", "rects"}, ...] - saved as one linked highlight per page.
    parts = payload.get("parts")
    if not isinstance(parts, list) or not parts:
        parts = [{"page": payload.get("page"), "rects": payload.get("rects")}]
    parts = [p for p in parts if isinstance(p, dict) and p.get("page") and p.get("rects")]
    color = payload.get("color") or "#f9e2af"
    if not parts:
        return JSONResponse({"ok": False, "error": "page and rects are required"}, status_code=400)

    library_path = library_path_for(data_dir, entry)
    notes = []
    try:
        for p in parts:
            notes.append(add_highlight(library_path, int(p["page"]), p["rects"], color))
    except Exception as e:
        for n in notes:  # don't leave half of a cross-page highlight behind
            try:
                delete_highlight(library_path, n["page"], n["xref"])
            except Exception:
                pass
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    if len(notes) > 1:
        entry.setdefault("highlight_groups", []).append([{"page": n["page"], "xref": n["xref"]} for n in notes])
    # Optional tags chosen in the PDF view before the highlight existed.
    new_tags = payload.get("tags")
    if isinstance(new_tags, list):
        clean_tags = sorted(set(t.strip() for t in new_tags if isinstance(t, str) and t.strip()))
        if clean_tags:
            for n in notes:
                entry.setdefault("note_tags", {})[str(n["xref"])] = clean_tags
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True, "note": merge_highlight_groups(_attach_tags(notes, entry), entry)[0]}


def _resolve_doc_entry(payload: dict):
    """Shared lookup used by the highlight write endpoints: an explicit
    hash from the caller, falling back to CURRENT_HASH, returning
    (data_dir, entry) or (None, None) with the appropriate error already
    decided by the caller."""
    data_dir = get_data_dir()
    file_hash = (payload.get("hash") or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return None, None
    manifest = load_manifest(data_dir)
    return data_dir, manifest.get(file_hash)


def _save_resolved_entry(data_dir: Path, payload: dict, entry: dict):
    """Write back an entry found with _resolve_doc_entry (same hash rule)."""
    file_hash = (payload.get("hash") or "").strip() or CURRENT_HASH
    manifest = load_manifest(data_dir)
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)


@app.post("/api/notes/delete")
@one_pdf_edit_at_a_time
def api_delete_highlight(payload: dict):
    payload = payload or {}
    data_dir, entry = _resolve_doc_entry(payload)
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)

    page_num = payload.get("page")
    xref = payload.get("xref")
    if not page_num or xref is None:
        return JSONResponse({"ok": False, "error": "page and xref are required"}, status_code=400)

    library_path = library_path_for(data_dir, entry)
    parts = highlight_parts(entry, page_num, xref)  # every page of a cross-page highlight
    try:
        for page, part_xref in parts:
            delete_highlight(library_path, page, part_xref)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    group = highlight_group_of(entry, xref)
    if group:
        entry["highlight_groups"].remove(group)
    # Drop the deleted highlights' tags too - otherwise they'd still count in
    # Manage tags, and a new highlight that reuses the same PDF object number
    # would inherit them.
    for _, part_xref in parts:
        (entry.get("note_tags") or {}).pop(str(part_xref), None)
    _save_resolved_entry(data_dir, payload, entry)
    return {"ok": True}


@app.post("/api/notes/recolor")
@one_pdf_edit_at_a_time
def api_recolor_highlight(payload: dict):
    payload = payload or {}
    data_dir, entry = _resolve_doc_entry(payload)
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)

    page_num = payload.get("page")
    xref = payload.get("xref")
    color = payload.get("color")
    if not page_num or xref is None or not color:
        return JSONResponse({"ok": False, "error": "page, xref, and color are required"}, status_code=400)

    library_path = library_path_for(data_dir, entry)
    try:
        notes = [recolor_highlight(library_path, page, part_xref, color)
                 for page, part_xref in highlight_parts(entry, page_num, xref)]
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return {"ok": True, "note": merge_highlight_groups(_attach_tags(notes, entry), entry)[0]}


@app.post("/api/notes/recolor-all")
@one_pdf_edit_at_a_time
def api_recolor_all(payload: dict):
    payload = payload or {}
    data_dir, entry = _resolve_doc_entry(payload)
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    from_colors = payload.get("from") or []
    to_color = payload.get("to")
    if isinstance(from_colors, str):
        from_colors = [from_colors]
    hexre = re.compile(r"^#[0-9a-fA-F]{6}$")
    if not from_colors or not to_color or not hexre.match(to_color) or not all(isinstance(c, str) and hexre.match(c) for c in from_colors):
        return JSONResponse({"ok": False, "error": "from (hex colors) and to (hex color) are required"}, status_code=400)
    try:
        changed = recolor_all_highlights(library_path_for(data_dir, entry), from_colors, to_color)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return {"ok": True, "changed": changed}


@app.post("/api/notes/comment")
@one_pdf_edit_at_a_time
def api_set_comment(payload: dict):
    payload = payload or {}
    data_dir, entry = _resolve_doc_entry(payload)
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)

    page_num = payload.get("page")
    xref = payload.get("xref")
    comment = payload.get("comment", "")
    if not page_num or xref is None:
        return JSONResponse({"ok": False, "error": "page and xref are required"}, status_code=400)

    library_path = library_path_for(data_dir, entry)
    try:
        # A cross-page highlight keeps its comment on its first part only.
        parts = highlight_parts(entry, page_num, xref)
        note = set_comment(library_path, parts[0][0], parts[0][1], comment)
        for page, part_xref in parts[1:]:
            set_comment(library_path, page, part_xref, "")
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return {"ok": True, "note": _attach_tags([note], entry)[0]}


@app.post("/api/notes/tags")
async def api_set_note_tags(payload: dict):
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    payload = payload or {}
    file_hash = (payload.get("hash") or "").strip() or CURRENT_HASH
    xref = payload.get("xref")
    tags = payload.get("tags")
    if not file_hash or xref is None or not isinstance(tags, list):
        return JSONResponse({"ok": False, "error": "hash, xref and tags are required"}, status_code=400)

    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)

    clean_tags = sorted(set(t.strip() for t in tags if isinstance(t, str) and t.strip()))
    note_tags = entry.setdefault("note_tags", {})
    group = highlight_group_of(entry, xref)
    for part_xref in ([p["xref"] for p in group] if group else [int(xref)]):  # every part of a cross-page highlight
        if clean_tags:
            note_tags[str(part_xref)] = clean_tags
        else:
            note_tags.pop(str(part_xref), None)
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True, "tags": clean_tags}


@app.post("/api/notes/context")
def api_notes_context(payload: dict):
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"error": "no document open"}, status_code=400)
    payload = payload or {}
    file_hash = (payload.get("hash") or "").strip() or CURRENT_HASH
    if not file_hash:
        return JSONResponse({"error": "no document open"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"error": "unknown document"}, status_code=404)
    page_num = payload.get("page")
    rect_vals = payload.get("rect")
    own_text = payload.get("text") or ""
    margin = float(payload.get("margin") or 100.0)
    if not page_num or not rect_vals or len(rect_vals) != 4:
        return JSONResponse({"error": "page and rect are required"}, status_code=400)
    library_path = library_path_for(data_dir, entry)
    try:
        before, after = get_note_context(library_path, page_num, rect_vals, own_text, margin)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    return {"before": before, "after": after}


@app.get("/api/metadata")
def api_get_metadata(hash: str = None):
    ensure_current_doc()
    data_dir = get_data_dir()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse(dict(EMPTY_METADATA))
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash, {})
    return entry.get("metadata", dict(EMPTY_METADATA))


@app.get("/api/metadata/candidates")
def api_get_candidates(hash: str = None):
    ensure_current_doc()
    data_dir = get_data_dir()
    file_hash = (hash or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse({"candidates": []})
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash, {})
    return {"candidates": entry.get("metadata_candidates", [])}


@app.post("/api/metadata/candidates/refresh")
def api_refresh_candidates(payload: dict):
    data_dir = get_data_dir()
    file_hash = ((payload or {}).get("hash") or "").strip() or CURRENT_HASH  # which can change while the search runs
    if data_dir is None or file_hash is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)
    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    library_path = library_path_for(data_dir, entry)
    payload = payload or {}

    doi = (payload.get("doi") or "").strip()
    isbn = (payload.get("isbn") or "").strip()
    title = (payload.get("title") or "").strip()
    authors = payload.get("authors") or ""
    if isinstance(authors, list):
        authors = ", ".join(authors)

    # If the PDF itself has no user-entered DOI/ISBN yet, fall back to
    # whatever chartae can find printed in the file, same as at import.
    if not doi or not isbn:
        page_text = _first_two_pages_text(library_path)
        if not doi:
            doi = extract_doi_from_pdf(library_path, page_text)
        if not isbn:
            isbn = extract_isbn_from_pdf(library_path, page_text)

    titles = [title] if title else []
    try:
        titles += [t for t in title_candidates(library_path) if t.lower() != title.lower()]
    except Exception:
        pass

    results = staged_metadata_search(doi=doi, isbn=isbn, titles=titles, authors_text=authors)
    # The search took a while and other requests ran meanwhile: save into
    # the manifest as it is now, not the copy read before the search.
    with _pdf_edit_lock:
        manifest = load_manifest(data_dir)
        if file_hash in manifest:
            manifest[file_hash]["metadata_candidates"] = results
            save_manifest(data_dir, manifest)
    return {"ok": True, "candidates": results}


@app.post("/api/metadata")
async def api_set_metadata(payload: dict):
    data_dir = get_data_dir()
    payload = payload or {}
    file_hash = (payload.get("hash") or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)

    manifest = load_manifest(data_dir)
    entry = manifest.get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    meta = apply_metadata(data_dir, entry, payload)
    manifest[file_hash] = entry
    save_manifest(data_dir, manifest)
    return {"ok": True, "metadata": meta, "filename": entry["filename"], "hash": file_hash}


def apply_metadata(data_dir: Path, entry: dict, payload: dict) -> dict:
    """Set the metadata fields given in payload on a manifest entry, rebuild
    its APA/BibTeX and rename its file to match. The caller saves the manifest."""
    meta = dict(EMPTY_METADATA)
    meta.update(entry.get("metadata", {}))
    if (("doi" in payload and clean_doi(payload["doi"] or "").lower() != clean_doi(meta.get("doi") or "").lower())
            or ("title" in payload and (payload["title"] or "").strip() != (meta.get("title") or "").strip())):
        meta["openalex_id"] = ""
    for field in ("type", "title", "year", "journal", "doi", "volume", "issue",
                  "first_page", "last_page", "publisher", "edition", "isbn",
                  "url", "report_number"):
        if field in payload:
            meta[field] = payload[field]
    for list_field in ("authors", "editors"):
        if list_field in payload:
            value = payload[list_field]
            if isinstance(value, str):
                value = [a.strip() for a in value.split(",") if a.strip()]
            meta[list_field] = value
    meta["found"] = bool(meta.get("title") or meta.get("authors"))
    meta["apa"] = build_apa(meta)
    meta["bibtex"] = build_bibtex(meta)
    entry["metadata"] = meta

    old_name = entry["filename"]
    desired_name = compute_display_filename(meta, entry.get("original_filename", old_name))
    if desired_name != old_name:
        old_path = data_dir / "library" / old_name
        new_name = unique_library_filename(data_dir, desired_name, current_path=old_path)
        try:
            if old_path.exists():
                old_path.rename(data_dir / "library" / new_name)
            entry["filename"] = new_name
        except Exception:
            pass  # keep old_name if the rename fails for any reason
    return meta


# ---------- fill metadata with AI ----------
# Claude reads the PDF's opening pages (plus the last one and the printed page
# numbers) and returns the bibliographic record as JSON. It is told what the
# fields hold now, so it keeps what is right and fills or fixes the rest.
AI_METADATA_FIELDS = ("type", "title", "authors", "year", "journal", "editors", "publisher",
                      "volume", "issue", "first_page", "last_page", "edition", "isbn",
                      "doi", "url", "report_number")
AI_METADATA_TEXT_LIMIT = 24_000  # characters of PDF text sent
AI_METADATA_SYSTEM_PROMPT = (
    "You extract bibliographic metadata from the text of an academic PDF for an APA "
    "reference manager. Reply with one JSON object and nothing else."
)


def _pdf_text_for_metadata(pdf_path: Path) -> str:
    doc = fitz.open(pdf_path)
    try:
        n = len(doc)
        info = {k: v for k, v in (doc.metadata or {}).items() if v and k in ("title", "author", "subject", "keywords")}
        labels = [doc[i].get_label() for i in (0, n - 1)] if n else []
        head = [f"PDF pages: {n}"]
        if any(labels):
            head.append(f"Printed page label of the first / last PDF page: {labels[0] or '?'} / {labels[1] or '?'}")
        if info:
            head.append("PDF document properties: " + json.dumps(info, ensure_ascii=False))
        parts = ["\n".join(head)]
        pages = list(range(min(4, n)))
        if n > 4:
            pages.append(n - 1)
        for i in pages:
            parts.append(f"--- PDF page {i + 1} ---\n{doc[i].get_text().strip()}")
        return "\n\n".join(parts)[:AI_METADATA_TEXT_LIMIT]
    finally:
        doc.close()


def _parse_ai_metadata(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("Claude did not return metadata.")
    raw = json.loads(m.group(0))
    out = {}
    for field in AI_METADATA_FIELDS:
        value = raw.get(field)
        if field in ("authors", "editors"):
            if isinstance(value, str):
                value = [a.strip() for a in value.split(";") if a.strip()]
            out[field] = [str(a).strip() for a in (value or []) if str(a).strip()]
        else:
            out[field] = "" if value is None else str(value).strip()
    if out["type"] and out["type"] not in KNOWN_TYPES:
        out["type"] = normalize_type(out["type"]) or "article"
    return out


@app.post("/api/metadata/ai")
async def api_metadata_ai(payload: dict):
    """Ask Claude to read the PDF and fill in its metadata. Returns the
    fields it found; the page decides what to apply and saves it."""
    payload = payload or {}
    data_dir = get_data_dir()
    file_hash = (payload.get("hash") or "").strip() or CURRENT_HASH
    if data_dir is None or file_hash is None:
        return JSONResponse({"ok": False, "error": "no document open"}, status_code=400)
    entry = load_manifest(data_dir).get(file_hash)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
    cli = find_claude_cli()
    if cli is None:
        return JSONResponse({"ok": False, "kind": "not_installed",
                             "error": f"Claude CLI not found. Install it with: {CLAUDE_INSTALL_CMD}"}, status_code=400)
    try:
        text = await asyncio.to_thread(_pdf_text_for_metadata, library_path_for(data_dir, entry))
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Could not read this PDF: {e}"}, status_code=400)
    if len(re.sub(r"\s", "", text)) < 200:
        return JSONResponse({"ok": False, "error": "This PDF has almost no text to read (a scan without OCR?)."}, status_code=400)

    current = payload.get("current") or {}
    current = {f: current.get(f, "") for f in AI_METADATA_FIELDS}
    prompt = (
        "Fill in the bibliographic metadata of the document below.\n\n"
        "Return a JSON object with exactly these keys: " + ", ".join(AI_METADATA_FIELDS) + ".\n"
        "- type: one of article, book, chapter, report.\n"
        "- authors / editors: arrays of full names as printed, \"Given Family\" order "
        "(e.g. \"Maria João da Silva\"); editors only for an edited book or a chapter in one.\n"
        "- journal: the journal name for an article; the book title for a chapter; empty for a book or report.\n"
        "- first_page / last_page: the printed page range of an article or chapter (use the page labels "
        "or the running headers); empty for a whole book.\n"
        "- year: four digits. doi: bare, without https://doi.org/. isbn: digits and hyphens only.\n"
        "- Use only what the text supports. Leave a field \"\" (or [] for lists) when it is not there; "
        "never guess a DOI, ISBN, volume or pages.\n"
        "- The current values are below. Keep the ones that are right, fix the wrong ones, fill the empty ones.\n\n"
        "<current_metadata>\n" + json.dumps(current, ensure_ascii=False, indent=1) + "\n</current_metadata>\n\n"
        "<document>\n" + text + "\n</document>"
    )
    cmd = [cli, "-p", "--output-format", "stream-json", "--verbose",
           "--tools", "", "--strict-mcp-config", "--setting-sources", "",
           "--system-prompt", AI_METADATA_SYSTEM_PROMPT]
    cwd = chat_path_for(data_dir, "x").parent
    cwd.mkdir(parents=True, exist_ok=True)
    end = None
    async for what, value in _run_claude(cmd, prompt, cwd):
        if what == "end":
            end = value
    if end["error"] is not None:
        kind = "auth" if _AUTH_ERROR_RE.search(end["error"]) else "error"
        return JSONResponse({"ok": False, "kind": kind, "error": end["error"]}, status_code=502)
    try:
        meta = _parse_ai_metadata(end["text"])
    except (ValueError, AttributeError) as e:
        return JSONResponse({"ok": False, "error": f"Could not understand Claude's reply: {e}"}, status_code=502)
    return {"ok": True, "metadata": meta, "hash": file_hash}


@app.get("/api/claude/status")
def api_claude_status():
    path = find_claude_cli()
    return {"installed": path is not None, "path": path, "install_cmd": CLAUDE_INSTALL_CMD}


def _chat_scope_or_error(scope: str):
    data_dir = get_data_dir()
    if data_dir is None:
        return None, JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    if parse_chat_scope(scope) is None:
        return None, JSONResponse({"ok": False, "error": "unknown chat"}, status_code=400)
    return data_dir, None


@app.get("/api/chat")
def api_get_chat(scope: str = ""):
    data_dir, err = _chat_scope_or_error(scope)
    if err:
        return {"messages": []}
    return {"messages": load_chat(data_dir, scope).get("messages", [])}


@app.delete("/api/chat")
def api_clear_chat(scope: str = ""):
    data_dir, err = _chat_scope_or_error(scope)
    if err:
        return err
    chat_path_for(data_dir, _chat_file_name(scope)).unlink(missing_ok=True)
    return {"ok": True}


@app.delete("/api/chats")
def api_clear_all_chats():
    """Forget every AI chat - each article's and the home views' - at once
    (Settings -> Reset all AI chats)."""
    data_dir = get_data_dir()
    if data_dir is None:
        return JSONResponse({"ok": False, "error": "data_dir not configured"}, status_code=400)
    removed = 0
    for path in (data_dir / "chats").glob("*.json"):
        path.unlink(missing_ok=True)
        removed += 1
    return {"ok": True, "removed": removed}


@app.post("/api/chat/delete")
async def api_delete_chat_exchange(payload: dict):
    """Remove one question and its answer from chartae's transcript. Claude's
    own copy of the conversation can't be edited, so it may still remember
    them; only "New chat" makes it forget."""
    payload = payload or {}
    scope = payload.get("scope") or ""
    data_dir, err = _chat_scope_or_error(scope)
    if err:
        return err
    chat = load_chat(data_dir, scope)
    messages = chat.get("messages") or []
    i = payload.get("index")
    if not isinstance(i, int) or not (0 <= i < len(messages)) or messages[i]["role"] != "user":
        return JSONResponse({"ok": False, "error": "no such question"}, status_code=400)
    end = i + 2 if i + 1 < len(messages) and messages[i + 1]["role"] == "assistant" else i + 1
    del messages[i:end]
    chat["messages"] = messages
    save_chat(data_dir, scope, chat)
    return {"ok": True, "messages": messages}


async def _run_claude(cmd: list, prompt: str, cwd: Path):
    """Run the CLI once. Yields ("delta", text) while the answer streams in,
    then a single ("end", {...}) with the outcome."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=2 ** 24)
    try:
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        streamed, other_output = [], []
        result_text, error, session_id = None, None, None
        async for raw in proc.stdout:
            try:
                ev = json.loads(raw)
            except ValueError:
                other_output.append(raw.decode(errors="replace").strip())
                continue
            if ev.get("type") == "stream_event":
                inner = ev.get("event") or {}
                delta = inner.get("delta") or {}
                if inner.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                    streamed.append(delta.get("text", ""))
                    yield "delta", delta.get("text", "")
            elif ev.get("type") == "result":
                session_id = ev.get("session_id")
                if ev.get("is_error"):
                    error = ev.get("result") or "Claude returned an error."
                else:
                    result_text = ev.get("result")
        await proc.wait()
        extra = "\n".join(l for l in other_output if l)
        if error is None and result_text is None:
            error = extra or f"claude exited with code {proc.returncode}"
        yield "end", {
            "text": result_text or "".join(streamed),
            "error": error,
            "session_id": session_id,
            # the conversation chartae asked to continue is gone from Claude's side
            "missing_session": "No conversation found" in extra and not streamed,
        }
    finally:
        if proc.returncode is None:  # browser went away mid-answer
            proc.kill()
            await proc.wait()


@app.post("/api/chat")
async def api_chat(payload: dict):
    """Ask Claude one question. `scope` says what about: "doc:<hash>" (the
    article's context is built here) or "library" / "annotations" / "graph"
    (the page sends what's on screen as `context`). Streams newline-delimited
    JSON events: {"type": "delta", "text"} as the answer is written, then
    {"type": "done", "text"} or {"type": "error", "kind", "message"} (kind is
    "auth" when the CLI isn't logged in). The exchange is only saved once the
    answer is complete, so a failed question can simply be asked again."""
    payload = payload or {}
    scope = payload.get("scope") or ""
    question = (payload.get("message") or "").strip()
    data_dir, err = _chat_scope_or_error(scope)
    if err:
        return err
    if not question:
        return JSONResponse({"ok": False, "error": "message is required"}, status_code=400)
    kind, file_hash = parse_chat_scope(scope)
    if kind == "doc":
        entry = load_manifest(data_dir).get(file_hash)
        if entry is None:
            return JSONResponse({"ok": False, "error": "unknown document"}, status_code=404)
        try:
            parts = await asyncio.to_thread(article_context_parts, data_dir, file_hash, entry)
        except ValueError as e:
            return JSONResponse({"ok": False, "kind": "no_text", "error": str(e)}, status_code=400)
    else:
        context = (payload.get("context") or "").strip()[:CLAUDE_TEXT_LIMIT]
        parts = [("view", f"<{kind}_view>\n{context or '(empty)'}\n</{kind}_view>")]
    cli = find_claude_cli()
    if cli is None:
        return JSONResponse({"ok": False, "kind": "not_installed", "error": "Claude CLI not found"}, status_code=400)

    chat = load_chat(data_dir, scope)
    # Sessions are stored by working directory, so every chat runs from the
    # same chats/ folder. No tools (everything it needs is in the prompt), no
    # MCP servers and none of the user's Claude Code settings/hooks.
    chats_dir = chat_path_for(data_dir, "x").parent
    chats_dir.mkdir(parents=True, exist_ok=True)

    def command(session_id):
        cmd = [cli, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--tools", "", "--strict-mcp-config", "--setting-sources", "",
               "--system-prompt", CLAUDE_SYSTEM_PROMPT]
        return cmd + ["--resume", session_id] if session_id else cmd

    def event(obj: dict) -> str:
        return json.dumps(obj, ensure_ascii=False) + "\n"

    async def stream():
        session_id = chat.get("session_id")
        end = None
        async for what, value in _run_claude(command(session_id),
                                             build_chat_prompt(question, parts, chat, fresh=not session_id), chats_dir):
            if what == "delta":
                yield event({"type": "delta", "text": value})
            else:
                end = value
        if end["missing_session"]:
            # Claude no longer has this conversation (cleaned up after 30 days,
            # or this is another computer): start over with the context and
            # chartae's transcript.
            async for what, value in _run_claude(command(None),
                                                 build_chat_prompt(question, parts, chat, fresh=True), chats_dir):
                if what == "delta":
                    yield event({"type": "delta", "text": value})
                else:
                    end = value
        if end["error"] is not None:
            kind = "auth" if _AUTH_ERROR_RE.search(end["error"]) else "error"
            yield event({"type": "error", "kind": kind, "message": end["error"]})
            return
        now = datetime.datetime.now().isoformat()
        chat["session_id"] = end["session_id"] or session_id
        chat["context_hashes"] = {key: _context_hash(text) for key, text in parts}
        chat.setdefault("messages", []).extend([
            {"role": "user", "text": question, "at": now},
            {"role": "assistant", "text": end["text"], "at": now},
        ])
        save_chat(data_dir, scope, chat)
        yield event({"type": "done", "text": end["text"]})

    return StreamingResponse(stream(), media_type="application/x-ndjson")


# ---------- is there a newer version on GitHub? ----------
# install.sh saves the date of the commit it installed (only from a git
# clone). The page asks at load and then hourly; GitHub itself is asked at
# most once an hour, even though the server restarts with every visit, since
# the last answer is kept on disk. This only ever tells the user: updating
# stays 'git pull' and install.sh.
UPDATE_REPO = "davidnsousa/chartae"
UPDATE_BRANCH = "main"
UPDATE_INTERVAL = 3600
UPDATE_STATE_DIR = Path.home() / ".local" / "state" / "chartae"
UPDATE_INSTALLED_PATH = UPDATE_STATE_DIR / "installed"
UPDATE_CACHE_PATH = UPDATE_STATE_DIR / "update.json"
_update_lock = threading.Lock()


def _parse_commit_date(text) -> Optional[datetime.datetime]:
    try:
        date = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return date if date.tzinfo else None  # naive dates can't be compared with aware ones


def _latest_commit_date() -> Optional[datetime.datetime]:
    """The newest commit's date, from GitHub at most hourly and otherwise as
    last seen; None if it isn't known."""
    with _update_lock:
        try:
            cache = json.loads(UPDATE_CACHE_PATH.read_text())
            if not isinstance(cache, dict):
                cache = {}
        except (OSError, ValueError):
            cache = {}
        now = datetime.datetime.now().timestamp()
        checked = cache.get("checked")
        if not isinstance(checked, (int, float)) or not 0 <= now - checked < UPDATE_INTERVAL:
            cache["checked"] = now
            try:
                r = requests.get(f"https://api.github.com/repos/{UPDATE_REPO}/commits/{UPDATE_BRANCH}", timeout=15)
                r.raise_for_status()
                cache["latest"] = r.json()["commit"]["committer"]["date"]
            except (requests.RequestException, ValueError, KeyError, TypeError):
                pass  # offline, rate limited, odd reply: keep the last known answer
            try:
                UPDATE_STATE_DIR.mkdir(parents=True, exist_ok=True)
                tmp = UPDATE_CACHE_PATH.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(cache))
                tmp.replace(UPDATE_CACHE_PATH)
            except OSError:
                pass
        return _parse_commit_date(cache.get("latest"))


@app.get("/api/update")
def api_update():
    try:
        installed = _parse_commit_date(UPDATE_INSTALLED_PATH.read_text())
    except (OSError, ValueError):
        installed = None
    if installed is None:  # not installed from a git clone: the check stays off
        return {"available": False}
    latest = _latest_commit_date()
    return {"available": bool(latest and latest > installed)}


# ---------- stop when the last tab closes (app menu or systemd socket) ----------
# Every open chartae page holds a /api/alive connection. When chartae --open
# starts the server it sets CHARTAE_AUTO_STOP=1, and the server then shuts
# itself down once no page has been connected for STOP_GRACE seconds (long
# enough to survive a reload), or if no page connects at all after startup.

# systemd socket activation: systemd listens on the port while chartae isn't
# running and starts it on the first connection, handing over the listening
# socket as fd 3 (LISTEN_FDS/LISTEN_PID, see sd_listen_fds(3)). Started that
# way it always stops itself when idle - the next visit starts it again.
SD_LISTEN_FD = 3
SOCKET_ACTIVATED = (os.environ.get("LISTEN_PID") == str(os.getpid())
                    and int(os.environ.get("LISTEN_FDS", "0") or 0) >= 1)

AUTO_STOP = os.environ.get("CHARTAE_AUTO_STOP") == "1" or SOCKET_ACTIVATED
STOP_GRACE = 10
STARTUP_GRACE = 60
_open_pages = 0
_stop_task = None

# Changes whenever the app's code does. Sent down /api/alive, so a page left
# open across an update reloads itself instead of running the old code
# against the new server.
APP_VERSION = hashlib.sha256(b"".join(
    p.read_bytes() for p in sorted([Path(__file__), *STATIC_DIR.iterdir()]) if p.is_file()
)).hexdigest()[:16]


def _schedule_stop(delay: float):
    global _stop_task
    if not AUTO_STOP:
        return
    if _stop_task is not None:
        _stop_task.cancel()

    async def stop_later():
        await asyncio.sleep(delay)
        if _open_pages == 0:
            print("No chartae tab open - stopping.", flush=True)
            os.kill(os.getpid(), signal.SIGINT)  # uvicorn's normal, graceful shutdown

    _stop_task = asyncio.get_running_loop().create_task(stop_later())


@app.get("/api/alive")
async def api_alive():
    async def stream():
        global _open_pages
        _open_pages += 1
        if _stop_task is not None:
            _stop_task.cancel()
        try:
            yield f"retry: 2000\nevent: version\ndata: {APP_VERSION}\n\n"
            while True:
                await asyncio.sleep(15)
                yield ": keepalive\n\n"
        finally:
            _open_pages -= 1
            if _open_pages == 0:
                _schedule_stop(STOP_GRACE)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    if PENDING_CLI_PATH is not None and not PENDING_CLI_PATH.exists():
        print(f"File not found: {PENDING_CLI_PATH}")
        sys.exit(1)
    cfg = load_config()
    if cfg and cfg.get("data_dir"):
        print(f"Data dir: {cfg['data_dir']}", flush=True)
    else:
        print(f"No data dir configured yet - set it up at http://127.0.0.1:{PORT}", flush=True)
    if AUTO_STOP:
        print("Stops automatically once no chartae tab is open.", flush=True)
    # Open pages hold a never-ending /api/alive stream, so don't wait for
    # connections to finish on shutdown (Ctrl-C) - just close them.
    if SOCKET_ACTIVATED:
        # serve on the socket systemd is already listening on; the waiting
        # first request (the one that started us) is answered from it
        sock = socket.socket(fileno=SD_LISTEN_FD)
        for k in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
            os.environ.pop(k, None)  # not meant for child processes
        print(f"Started on demand by systemd at http://127.0.0.1:{PORT}", flush=True)
        try:
            uvicorn.Server(uvicorn.Config(app, timeout_graceful_shutdown=3)).run(sockets=[sock])
        except KeyboardInterrupt:  # the auto-stop's SIGINT, re-raised after a clean shutdown
            pass
    else:
        uvicorn.run(app, host="127.0.0.1", port=PORT, timeout_graceful_shutdown=3)
