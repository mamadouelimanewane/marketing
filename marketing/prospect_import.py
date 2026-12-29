from collections import Counter
import csv
from datetime import date
import io
import json
import re
import unicodedata
from urllib.parse import urlsplit

from .source_catalogue import COMPANY_FILE_SOURCE, COUNTRIES, SIGNALS


CSV_LIMIT = 1024 * 1024
SNAPSHOT_LIMIT = 24 * 1024 * 1024
MAX_ROWS = 500
CSV_COLUMNS = ("organisation", "pays", "url_source", "date_observation", "signal",
               "fait", "confiance", "secteur", "site_web", "identifiant", "reference",
               "annee_publication", "editeur_original")
REQUIRED = set(CSV_COLUMNS[:6])
CONFIDENCE = {"faible", "moyenne", "forte"}


class ImportProblem(ValueError):
    pass


def normalize(value):
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", plain))


def clean(value, size, label, required=False):
    value = " ".join(str(value or "").split())
    if len(value) > size or (required and not value):
        raise ImportProblem(f"{label} : valeur manquante ou trop longue.")
    return value


def web_url(value, label):
    if not value or len(value) > 2000 or not value.isascii() or re.search(r'[\s\\<>"\x00-\x1f]', value):
        raise ImportProblem(f"{label} : URL HTTP(S) publique attendue.")
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (url.scheme not in {"https", "http"} or url.username or url.password
                or url.port not in {None, 80, 443}
                or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)):
            raise ValueError
    except ValueError as error:
        raise ImportProblem(f"{label} : URL HTTP(S) publique attendue.") from error
    return value, host.removeprefix("www.")


def matches_host(host, domain):
    return host == domain or host.endswith("." + domain)


def blocked_source(value, sources):
    _, host = web_url(value, "URL de preuve")
    for source in sources:
        if source["mode"] != "reference" or source["slug"] == COMPANY_FILE_SOURCE:
            continue
        _, domain = web_url(source["url"], "Source")
        if not matches_host(host, domain):
            continue
        if domain == "vie-publique.sn" and not urlsplit(value).path.startswith(urlsplit(source["url"]).path):
            continue
        return source["name"]
    return None


def prepare_row(raw, source, sources):
    name = clean(raw.get("organisation"), 220, "Organisation", required=True)
    normalized_name = normalize(name)
    if len(normalized_name) < 2 or "@" in name:
        raise ImportProblem("Un nom d’organisation est attendu.")
    country = clean(raw.get("pays"), 2, "Pays").upper()
    if country not in COUNTRIES or (source["country"] and source["country"] != country):
        raise ImportProblem("Le code pays est inconnu ou ne correspond pas à la source.")
    raw_url, host = web_url(str(raw.get("url_source") or "").strip(), "URL de preuve")
    restricted = blocked_source(raw_url, sources)
    if restricted:
        raise ImportProblem(f"Le registre réserve cette source à la consultation : {restricted}.")
    if source["category"] in {"procurement", "other"}:
        allowed_hosts = [web_url(source["url"], "Source")[1]]
        if source["category"] == "procurement" and source["terms_url"]:
            allowed_hosts.append(web_url(source["terms_url"], "Source")[1])
        if not any(matches_host(host, domain) for domain in allowed_hosts):
            raise ImportProblem("Le domaine de la preuve ne correspond pas à la source sélectionnée.")
    try:
        date_text = str(raw.get("date_observation") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
            raise ValueError
        observed = date.fromisoformat(date_text)
        if observed > date.today():
            raise ValueError
    except ValueError as error:
        raise ImportProblem("Date d’observation attendue au format AAAA-MM-JJ, sans date future.") from error
    signal = clean(raw.get("signal"), 20, "Signal").casefold()
    if signal not in SIGNALS:
        raise ImportProblem("Signal attendu : attribution, soumission, inscription ou organisation.")
    confidence = clean(raw.get("confiance"), 10, "Confiance").casefold() or "moyenne"
    if confidence not in CONFIDENCE:
        raise ImportProblem("Confiance attendue : faible, moyenne ou forte.")
    website = str(raw.get("site_web") or "").strip()
    domain = web_url(website, "Site web")[1] if website else ""
    identity = clean(raw.get("identifiant"), 100, "Identifiant")
    year = clean(raw.get("annee_publication"), 4, "Année de publication")
    if year and (not re.fullmatch(r"\d{4}", year) or not 1900 <= int(year) <= date.today().year):
        raise ImportProblem("Année de publication invalide.")
    return {
        "name": name, "name_key": normalized_name, "country": country, "url": raw_url,
        "observed_at": observed.isoformat(), "signal": signal, "confidence": confidence,
        "fact": clean(raw.get("fait"), 600, "Fait observé", required=True),
        "sector": clean(raw.get("secteur"), 100, "Secteur"), "domain": domain, "website": website,
        "registry_id": identity, "registry_key": normalize(identity).replace(" ", ""),
        "reference": clean(raw.get("reference"), 160, "Référence"),
        "publication_year": year, "upstream": clean(raw.get("editeur_original"), 160, "Éditeur original"),
    }


def prepare_all(numbered, source, sources):
    rows, issues, issue_count = [], [], 0
    for number, raw in numbered:
        try:
            rows.append({"number": number, **prepare_row(raw, source, sources)})
        except ImportProblem as error:
            issue_count += 1
            if len(issues) < 25:
                issues.append({"number": number, "message": str(error)})
    return rows, issues, issue_count


def parse_csv(data, source, sources):
    if not data or len(data) > CSV_LIMIT:
        raise ImportProblem("Sélectionnez un CSV UTF-8 de 1 Mio maximum.")
    try:
        text = data.decode("utf-8-sig")
        first_line = text.splitlines()[0]
        delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        columns = [column.strip().casefold() for column in next(reader, [])]
        if not REQUIRED.issubset(columns) or len(set(columns)) != len(columns):
            raise ImportProblem("Colonnes requises : " + ", ".join(CSV_COLUMNS[:6]) + ".")
        if set(columns) - set(CSV_COLUMNS):
            raise ImportProblem("Le CSV contient des colonnes non prises en charge. Utilisez le modèle organisationnel.")
        numbered = []
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue
            if len(numbered) >= MAX_ROWS:
                raise ImportProblem(f"Le CSV dépasse {MAX_ROWS} lignes. Scindez l’export.")
            if len(cells) != len(columns):
                numbered.append((reader.line_num, {}))
            else:
                numbered.append((reader.line_num, dict(zip(columns, cells))))
    except (UnicodeError, csv.Error, IndexError) as error:
        raise ImportProblem("Le fichier doit être un CSV UTF-8 valide.") from error
    return prepare_all(numbered, source, sources)


def parse_snapshot(data, country, offset, limit, source, sources):
    if not data or len(data) > SNAPSHOT_LIMIT:
        raise ImportProblem("Sélectionnez un export JSON public d’Appeldoffres de 24 Mio maximum.")
    try:
        snapshot = json.loads(data.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ImportProblem("Export JSON illisible.") from error
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("lignes"), list):
        raise ImportProblem("Format attendu : export des attributions d’Appeldoffres avec le champ 'lignes'.")
    if country not in COUNTRIES or snapshot.get("pays", "SN") != country:
        raise ImportProblem("Le pays choisi ne correspond pas au fichier Appeldoffres.")
    if not 0 <= offset <= 100000 or not 1 <= limit <= MAX_ROWS:
        raise ImportProblem(f"Choisissez une plage comprise entre 1 et {MAX_ROWS} publications par import.")
    counts = Counter()
    numbered = []
    rows = snapshot["lignes"]
    for index, item in enumerate(rows[offset:offset + limit], start=offset + 1):
        if not isinstance(item, dict):
            counts["Publication illisible"] += 1
            continue
        url = item.get("sourceUrl") or item.get("url")
        if not url and isinstance(item.get("avis"), str) and item["avis"].startswith(("https://", "http://")):
            url = item["avis"]
        winner = item.get("attributaire")
        if not isinstance(winner, str) or normalize(winner) in {"", "non renseigne", "inconnu", "non attribue", "infructueux"}:
            counts["Attributaire non identifié"] += 1
            continue
        if not url:
            counts["Lien de preuve manquant"] += 1
            continue
        description = item.get("objet") if isinstance(item.get("objet"), str) else ""
        description = " ".join(description[:1000].split())
        status = normalize(str(item.get("statut") or ""))
        wording = "Attributaire cité dans une publication"
        if status in {"provisoire", "definitive", "definitif"}:
            wording = "Attributaire cité dans une publication " + ("provisoire" if status == "provisoire" else "définitive")
        year = str(item.get("annee") or "")
        numbered.append((index, {
            "organisation": winner, "pays": country, "date_observation": date.today().isoformat(),
            "url_source": url, "signal": "attribution", "confiance": "moyenne",
            "secteur": str(item.get("secteur") or "")[:100], "reference": str(item.get("reference") or item.get("id") or "")[:160],
            "fait": (wording + (f" pour « {description} »." if description else "."))[:600],
            "annee_publication": year if re.fullmatch(r"20\d{2}", year) else "",
            "editeur_original": str(item.get("sourceLibelle") or item.get("source") or "")[:160],
        }))
    ready, issues, issue_count = prepare_all(numbered, source, sources)
    issues.extend({"number": "", "message": f"{label} : {count}"} for label, count in counts.items())
    return ready, issues, issue_count + sum(counts.values()), len(rows)
