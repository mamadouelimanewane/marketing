"""Private organisation index for research using supplied directories."""

from datetime import date
import json
import re
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from .prospect_import import ImportProblem, clean, normalize, web_url
from .source_catalogue import COUNTRIES


INDEX_LIMIT = 4 * 1024 * 1024
MAX_ENTRIES = 25000
PAGE_SIZE = 30
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS source_files (
        id INTEGER PRIMARY KEY, digest TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        indexed_at TEXT NOT NULL, entry_count INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS source_file_entries (
        document_id INTEGER NOT NULL REFERENCES source_files(id), section TEXT NOT NULL,
        line INTEGER NOT NULL, country TEXT NOT NULL, name TEXT NOT NULL, name_key TEXT NOT NULL,
        sector TEXT NOT NULL, sector_key TEXT NOT NULL, url TEXT NOT NULL,
        PRIMARY KEY (document_id, section, line)
    )""",
    "CREATE INDEX IF NOT EXISTS source_file_names ON source_file_entries(name_key, country)",
)


def parse_index(file):
    raw = file.read(INDEX_LIMIT + 1)
    if len(raw) > INDEX_LIMIT:
        raise ImportProblem("L’index dépasse 4 Mio.")
    try:
        data = json.loads(raw)
        name = clean(data["name"], 180, "Nom du fichier", True)
        digest, rows = data["sha256"], data["rows"]
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ENTRIES
                or not name.lower().endswith((".csv", ".xlsx")) or "/" in name or "\\" in name):
            raise ValueError
        entries = {}
        for section, line, country, organization, sector, url in rows:
            if (not all(isinstance(value, str) for value in (section, country, organization, sector, url))
                    or (country and country not in COUNTRIES) or type(line) is not int or not 2 <= line <= 1_048_576):
                raise ValueError
            section = clean(section, 160, "Onglet")
            organization = clean(organization, 500, "Organisation", True)
            sector = clean(sector, 500, "Secteur")
            url = web_url(url, "Source de la ligne")[0] if url else ""
            key = (section, line)
            if key in entries:
                raise ImportProblem("L’index contient une ligne répétée pour un même onglet.")
            entries[key] = (section, line, country, organization, normalize(organization), sector, normalize(sector), url)
    except ImportProblem:
        raise
    except (ValueError, TypeError, KeyError) as error:
        raise ImportProblem("L’index d’organisations est illisible ou incomplet.") from error
    return name, digest, list(entries.values())


def save_index(store, name, digest, entries):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        return register_index(db, name, digest, entries)


def register_index(db, name, digest, entries):
    for statement in SCHEMA:
        db.execute(statement)
    existing = db.execute("SELECT id, entry_count FROM source_files WHERE digest = ?", (digest,)).fetchone()
    if existing:
        if existing["entry_count"] != len(entries):
            raise ImportProblem("Un index différent existe déjà pour ce fichier.")
        return existing["id"]
    document_id = db.execute("""
        INSERT INTO source_files(digest, name, indexed_at, entry_count) VALUES (?, ?, ?, ?)
    """, (digest, name, date.today().isoformat(), len(entries))).lastrowid
    for start in range(0, len(entries), 300):
        batch = json.dumps(entries[start:start + 300], ensure_ascii=False, separators=(",", ":"))
        db.execute("""
            INSERT INTO source_file_entries(document_id, section, line, country, name, name_key, sector, sector_key, url)
            SELECT ?, value ->> 0, value ->> 1, value ->> 2, value ->> 3,
                value ->> 4, value ->> 5, value ->> 6, value ->> 7 FROM json_each(?)
        """, (document_id, batch))
    return document_id


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/sources/fichiers")

    @router.get("")
    def files(request: Request, q: str = "", sector: str = "", country: str = "", page: int = 1, imported: int = 0):
        if country not in {"", *COUNTRIES} or len(q) > 150 or len(sector) > 150 or not 1 <= page <= 10000:
            raise HTTPException(400, "Filtre invalide.")
        documents, groups = [], {}
        search = normalize(q)
        industry = normalize(sector)
        with store.connect() as db:
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'source_files'").fetchone():
                documents = db.execute("SELECT id, name, indexed_at, entry_count FROM source_files ORDER BY id").fetchall()
                if search or industry or country:
                    matches = db.execute("""
                        WITH found AS (
                            SELECT country, name_key FROM source_file_entries
                            WHERE instr(name_key, ?) > 0 AND instr(sector_key, ?) > 0 AND (? = '' OR country = ?)
                            GROUP BY country, name_key ORDER BY name_key, country LIMIT ? OFFSET ?
                        )
                        SELECT e.*, f.name AS filename FROM found
                        JOIN source_file_entries e USING (country, name_key)
                        JOIN source_files f ON e.document_id = f.id
                        ORDER BY e.name_key, e.country, f.id, e.section, e.line
                    """, (search, industry, country, country, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
                    for row in matches:
                        groups.setdefault((row["country"], row["name_key"]), []).append(row)
        return render(request, "source_files.html", {
            "documents": documents, "groups": list(groups.values())[:PAGE_SIZE], "countries": COUNTRIES,
            "q": q, "sector": sector, "country": country, "page": page, "more": len(groups) > PAGE_SIZE,
            "filters": urlencode({"q": q, "sector": sector, "country": country}), "imported": imported,
        })

    @router.post("")
    def upload(token: str = Form(), index: UploadFile = File()):
        require_csrf(token)
        try:
            document_id = save_index(store, *parse_index(index.file))
        except ImportProblem as error:
            raise HTTPException(400, str(error)) from error
        return RedirectResponse(f"/sources/fichiers?imported={document_id}#fichier-{document_id}", status_code=303)

    return router
