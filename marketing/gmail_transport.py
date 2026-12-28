from base64 import urlsafe_b64encode
from email.message import EmailMessage
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .secure_local import transform


SCHEMA = """
CREATE TABLE IF NOT EXISTS gmail_connection (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    email TEXT NOT NULL,
    refresh_secret BLOB NOT NULL,
    connected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS whatsapp_setup (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    business_id TEXT NOT NULL,
    phone_id TEXT NOT NULL,
    graph_version TEXT NOT NULL,
    verified_number TEXT,
    verified_at TEXT
);
CREATE TABLE IF NOT EXISTS gmail_attempts (
    id INTEGER PRIMARY KEY,
    draft_id INTEGER NOT NULL REFERENCES outreach_drafts(id),
    review_id INTEGER NOT NULL REFERENCES outreach_reviews(id),
    sender TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','sent','rejected','uncertain')),
    message_id TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS gmail_attempts_active ON gmail_attempts(draft_id)
    WHERE state IN ('pending','sent','uncertain');
"""

OAUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS gmail_oauth_pending (
    state TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL,
    verifier TEXT NOT NULL,
    sender_email TEXT NOT NULL,
    client_id TEXT NOT NULL
);
"""

SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
PROFILE_URL = "https://openidconnect.googleapis.com/v1/userinfo"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
CALLBACK = "http://127.0.0.1:8765/integrations/gmail/callback"


class ProviderProblem(ValueError):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def provider_json(url, token=None, data=None, form=False):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        body = (urlencode(data) if form else json.dumps(data)).encode("utf-8")
    try:
        with build_opener(NoRedirect()).open(Request(url, body, headers), timeout=12) as response:
            payload = json.loads(response.read(1024 * 1024))
            if not isinstance(payload, dict):
                raise ValueError("Réponse JSON inattendue.")
            return payload
    except HTTPError as error:
        code = error.code
        error.close()
        raise ProviderProblem(f"Le fournisseur a répondu HTTP {code}.", uncertain=code >= 500) from None
    except (TimeoutError, URLError, OSError, ValueError):
        raise ProviderProblem("Impossible de confirmer la réponse du fournisseur.", uncertain=True) from None


def callback_uri(store):
    if store.path is not None:
        return CALLBACK
    host = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL", "")
    target = urlsplit(f"https://{host}")
    if not host or target.netloc != host or target.hostname != host:
        raise ProviderProblem("L’URL de production du CRM est indisponible.")
    return f"https://{host}/integrations/gmail/callback"


def client_config(store):
    try:
        if store.path is None:
            if not os.environ.get("MARKETING_GMAIL_KEY"):
                return None
            settings = json.loads(os.environ.get("MARKETING_GOOGLE_CLIENT_JSON", "{}"))
            client = settings.get("web")
        else:
            path = Path(os.environ.get("MARKETING_GOOGLE_CLIENT_FILE", store.path.parent / "google-client.json"))
            with path.open("r", encoding="utf-8-sig") as file:
                settings = json.load(file)
            client = settings.get("installed") or settings.get("web")
        if not isinstance(client, dict) or not isinstance(client.get("client_id"), str):
            return None
        if client is settings.get("web") and callback_uri(store) not in client.get("redirect_uris", []):
            return None
        if not client["client_id"].endswith(".apps.googleusercontent.com"):
            return None
        return {key: client[key] for key in ("client_id", "client_secret") if isinstance(client.get(key), str)}
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def sender_settings(db):
    return db.execute("SELECT * FROM channel_settings WHERE id = 1").fetchone()


def connected_sender(db):
    row = db.execute("SELECT email FROM gmail_connection WHERE id = 1").fetchone()
    settings = sender_settings(db)
    return row["email"] if row and settings and settings["sender_email"] == row["email"] else None


def protect_credential(store, value, *, encrypt):
    if store.path is not None:
        return transform(value, encrypt=encrypt)
    from cryptography.fernet import Fernet, InvalidToken

    try:
        box = Fernet(os.environ.get("MARKETING_GMAIL_KEY", "").encode("ascii"))
        return box.encrypt(value) if encrypt else box.decrypt(value)
    except (InvalidToken, ValueError) as error:
        raise OSError("Protection du jeton Gmail indisponible sur le serveur.") from error


def save_credential(store, address, refresh):
    encrypted = protect_credential(store, refresh.encode("utf-8"), encrypt=True)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        settings = sender_settings(db)
        if not settings or settings["sender_email"] != address:
            raise ProviderProblem("Le compte Google doit correspondre à l’adresse expéditrice du carnet.")
        db.execute("""
            INSERT INTO gmail_connection(id, email, refresh_secret) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET email = excluded.email, refresh_secret = excluded.refresh_secret,
                connected_at = CURRENT_TIMESTAMP
        """, (address, encrypted))


def access_token(store, expected):
    client = client_config(store)
    with store.connect() as db:
        if not client or connected_sender(db) != expected:
            raise ProviderProblem("Connectez l’adresse expéditrice à Gmail.")
        row = db.execute("SELECT refresh_secret FROM gmail_connection WHERE id = 1").fetchone()
    try:
        refresh = protect_credential(store, row["refresh_secret"], encrypt=False).decode("utf-8")
    except (OSError, ValueError):
        raise ProviderProblem("Reconnectez Gmail depuis les connexions du CRM.") from None
    result = provider_json(TOKEN_URL, data={**client, "refresh_token": refresh, "grant_type": "refresh_token"}, form=True)
    if not result.get("access_token"):
        raise ProviderProblem("Google n’a pas fourni de jeton Gmail utilisable.")
    scope = result.get("scope")
    if isinstance(scope, str) and SEND_SCOPE not in scope.split():
        raise ProviderProblem("Google ne confirme plus la permission d’envoi Gmail. Réautorisez le compte.")
    return result["access_token"]


def send_message(token, sender, recipient, subject, body):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    encoded = urlsafe_b64encode(message.as_bytes()).decode("ascii")
    result = provider_json(SEND_URL, token, {"raw": encoded})
    if not result.get("id"):
        raise ProviderProblem("Gmail n’a pas confirmé l’identifiant du message.", uncertain=True)
    return result["id"]
