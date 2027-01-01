"""Pièces privées des contrats et abonnements."""
import hmac
import json
import os
from pathlib import PurePosixPath
import re
import secrets
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from . import sales_cycle_store as cycle
from .crm_storage import activity
from .sales_cycle import PAGE_SIZE, checked_text, contract_for, page_args, subscription_for


KEY_VARIABLE = "MARKETING_VAULT_KEY"
MAX_BYTES = 1024 * 1024
MIME = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
CATEGORIES = {"contract": "Contrat et avenant", "proof": "Justificatif de signature", "setup": "Mise en service",
              "support": "Correspondance et suivi", "billing": "Justificatif de facturation", "other": "Autre"}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS customer_documents (
        id INTEGER PRIMARY KEY,
        contract_id INTEGER NOT NULL REFERENCES customer_contracts(id),
        subscription_id INTEGER REFERENCES customer_subscriptions(id),
        category TEXT NOT NULL,
        title TEXT NOT NULL,
        filename TEXT NOT NULL,
        media_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK(size_bytes BETWEEN 1 AND 1048576),
        fingerprint TEXT NOT NULL,
        nonce BLOB NOT NULL UNIQUE CHECK(length(nonce) = 12),
        encrypted BLOB NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        archived_at TEXT,
        archive_note TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS customer_document_content
        ON customer_documents(contract_id, COALESCE(subscription_id, 0), category, fingerprint)""",
    """CREATE INDEX IF NOT EXISTS customer_documents_contract
        ON customer_documents(contract_id, subscription_id, id)""",
)
AD_FIELDS = ("contract_id", "subscription_id", "category", "title", "filename", "media_type", "size_bytes", "fingerprint")


def ensure_schema(db):
    cycle.ensure_schema(db)
    for query in SCHEMA:
        db.execute(query)


def vault_keys(*, required=True):
    configured = os.environ.get(KEY_VARIABLE, "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", configured):
        if required:
            raise HTTPException(503, "La clé du coffre privé reste à configurer.")
        return None
    keys = HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=b"Torodo customer vault v1").derive(bytes.fromhex(configured))
    return keys[:32], keys[32:]


def associated_data(record):
    return json.dumps([record[key] for key in AD_FIELDS], ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def checked_upload(file):
    basename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    ext = PurePosixPath(basename).suffix.lower()
    if (not basename or len(basename) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in basename)
            or ext not in MIME):
        raise HTTPException(400, "Choisissez un fichier PDF, PNG ou JPEG avec un nom valide.")
    content = file.file.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise HTTPException(413, "Le fichier dépasse la limite de 1 Mio.")
    signatures = {
        ".pdf": content.startswith(b"%PDF-") and b"%%EOF" in content[-1024:],
        ".png": content.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
        ".jpg": content.startswith(b"\xff\xd8\xff") and content.endswith(b"\xff\xd9"),
    }
    if not signatures[".jpg" if ext == ".jpeg" else ext]:
        raise HTTPException(400, "Le contenu du fichier ne correspond pas au format sélectionné.")
    return basename, MIME[ext], content


def context_for(db, kind, identifier):
    if kind == "contrats":
        contract, subscription = contract_for(db, identifier), None
    elif kind == "abonnements":
        subscription = subscription_for(db, identifier)
        contract = contract_for(db, subscription["contract_id"])
    else:
        raise HTTPException(404, "Coffre introuvable.")
    return contract, subscription["id"] if subscription else None


def scope_clause(subscription_id):
    return ("", ()) if subscription_id is None else (" AND (d.subscription_id IS NULL OR d.subscription_id = ?)",
                                                     (subscription_id,))


def document_for(db, contract_id, subscription_id, document_id, *, include_content=False):
    extra, params = scope_clause(subscription_id)
    fields = "d.*" if include_content else "d.id, d.subscription_id, d.archived_at, d.title, d.archive_note"
    record = db.execute(f"SELECT {fields} FROM customer_documents d WHERE d.contract_id = ? AND d.id = ?" + extra,
                        (contract_id, document_id, *params)).fetchone()
    if not record:
        raise HTTPException(404, "Pièce introuvable pour ce dossier.")
    return record


def routes(store, render, require_csrf):
    router = APIRouter()

    @router.get("/justificatifs")
    def vault_index(request: Request, product: int = 0, page: int = 1):
        limit, offset = page_args(product, page)
        with store.connect() as db:
            ensure_schema(db)
            records = db.execute("""
                SELECT c.id, v.organization, v.product_name, c.title,
                    COUNT(d.id) AS pieces, SUM(d.archived_at IS NOT NULL) AS archived
                FROM customer_contracts c JOIN quote_versions v ON v.id = c.quote_version_id
                JOIN opportunities o ON o.id = c.opportunity_id
                LEFT JOIN customer_documents d ON d.contract_id = c.id
                WHERE (? = 0 OR o.product_id = ?)
                GROUP BY c.id, v.organization, v.product_name, c.title
                ORDER BY pieces DESC, c.id DESC LIMIT ? OFFSET ?
            """, (product, product, limit, offset)).fetchall()
        return render(request, "vault_index.html", {
            "records": records[:PAGE_SIZE], "products": store.catalogue(), "product": product,
            "page": page, "more": len(records) > PAGE_SIZE, "ready": vault_keys(required=False) is not None,
        })

    @router.get("/{kind}/{identifier}/justificatifs")
    def list_documents(request: Request, kind: str, identifier: int, archived: bool = False, page: int = 1):
        if not 1 <= page <= 100000:
            raise HTTPException(400, "Page invalide.")
        with store.connect() as db:
            ensure_schema(db)
            contract, subscription = context_for(db, kind, identifier)
            extra, params = scope_clause(subscription)
            documents = db.execute("""
                SELECT d.id, d.category, d.title, d.filename, d.size_bytes, d.created_at, d.subscription_id,
                    d.archived_at, d.archive_note, s.cadence
                FROM customer_documents d LEFT JOIN customer_subscriptions s ON s.id = d.subscription_id
                WHERE d.contract_id = ? AND (d.archived_at IS NOT NULL) = ?
            """ + extra + " ORDER BY d.id DESC LIMIT ? OFFSET ?",
                (contract["id"], int(archived), *params, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
        return render(request, "vault.html", {
            "contract": contract, "subscription": subscription, "documents": documents[:PAGE_SIZE],
            "back": f"/{kind}/{identifier}", "root": f"/{kind}/{identifier}/justificatifs",
            "categories": CATEGORIES, "archived": archived, "ready": vault_keys(required=False) is not None,
            "page": page, "more": len(documents) > PAGE_SIZE,
        })

    @router.post("/{kind}/{identifier}/justificatifs")
    def store_document(kind: str, identifier: int, token: str = Form(), category: str = Form(),
                       title: str = Form(), file: UploadFile = File()):
        require_csrf(token)
        if category not in CATEGORIES:
            raise HTTPException(400, "Choisissez une catégorie de justificatif.")
        title = checked_text(title, 160, "Renseignez un titre de 160 caractères au maximum.", required=True)
        key, fingerprint_key = vault_keys()
        filename, media_type, data = checked_upload(file)
        fingerprint = hmac.digest(fingerprint_key, data, "sha256").hex()
        nonce = secrets.token_bytes(12)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            contract, subscription = context_for(db, kind, identifier)
            existing = db.execute("""
                SELECT id, archived_at FROM customer_documents
                WHERE contract_id = ? AND subscription_id IS ? AND category = ? AND fingerprint = ?
            """, (contract["id"], subscription, category, fingerprint)).fetchone()
            if existing:
                if existing["archived_at"]:
                    raise HTTPException(409, "Cette pièce existe dans les archives du dossier.")
            else:
                record = dict(zip(AD_FIELDS, (contract["id"], subscription, category, title, filename,
                                             media_type, len(data), fingerprint)))
                encrypted = AESGCM(key).encrypt(nonce, data, associated_data(record))
                db.execute("""
                    INSERT INTO customer_documents(contract_id, subscription_id, category, title, filename,
                        media_type, size_bytes, fingerprint, nonce, encrypted)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (*(record[name] for name in AD_FIELDS), nonce, encrypted))
                activity(db, contract["opportunity_id"], "Justificatif versé au coffre", title)
        return RedirectResponse(f"/{kind}/{identifier}/justificatifs", status_code=303)

    @router.get("/{kind}/{identifier}/justificatifs/{document_id}")
    def download(kind: str, identifier: int, document_id: int):
        with store.connect() as db:
            ensure_schema(db)
            contract, subscription = context_for(db, kind, identifier)
            record = document_for(db, contract["id"], subscription, document_id, include_content=True)
        key, _ = vault_keys()
        try:
            content = AESGCM(key).decrypt(record["nonce"], record["encrypted"], associated_data(record))
        except InvalidTag as error:
            raise HTTPException(503, "Cette pièce ne peut pas être déchiffrée avec la clé actuelle.") from error
        filename = quote(record["filename"], safe="")
        ext = PurePosixPath(record["filename"]).suffix.lower()
        return Response(content, media_type=record["media_type"], headers={
            "Content-Disposition": f'attachment; filename="justificatif-{document_id}{ext}"; filename*=UTF-8\'\'{filename}',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox", "Referrer-Policy": "no-referrer",
        })

    @router.post("/{kind}/{identifier}/justificatifs/{document_id}/etat")
    def change_state(kind: str, identifier: int, document_id: int, token: str = Form(), action: str = Form(),
                     reason: str = Form("")):
        require_csrf(token)
        if action not in {"archive", "restore"}:
            raise HTTPException(400, "Choisissez un état de justificatif.")
        reason = checked_text(reason, 600, "Indiquez le motif de l’archivage.", required=action == "archive")
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            contract, subscription = context_for(db, kind, identifier)
            record = document_for(db, contract["id"], subscription, document_id)
            if record["subscription_id"] != subscription:
                raise HTTPException(409, "Gérez la pièce depuis le dossier où elle a été déposée.")
            if action == "archive" and not record["archived_at"]:
                db.execute("UPDATE customer_documents SET archived_at = CURRENT_TIMESTAMP, archive_note = ? WHERE id = ?",
                           (reason, document_id))
                activity(db, contract["opportunity_id"], "Justificatif archivé", f"{record['title']} · {reason}")
            elif action == "restore" and record["archived_at"]:
                db.execute("UPDATE customer_documents SET archived_at = NULL, archive_note = '' WHERE id = ?", (document_id,))
                activity(db, contract["opportunity_id"], "Justificatif rétabli", record["title"])
        active = "?archived=1" if action == "archive" else ""
        return RedirectResponse(f"/{kind}/{identifier}/justificatifs{active}", status_code=303)

    return router
