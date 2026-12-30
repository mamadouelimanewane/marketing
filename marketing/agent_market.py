"""Read the public Appeldoffres awards catalogue without sending anything."""

from datetime import date
import json
import re
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .agent_web import CONTACT_DATA, ResearchError, public_source
from .prospect_import import ImportProblem, normalize


ENDPOINT = "https://appeloffres.vercel.app/api/referentiel"
AWARD = "Attribution publiée"
PAGE_SIZE = 100
MAX_PAGES = 6
MAX_RESPONSE_BYTES = 512 * 1024
MAX_BATCH = 5
SECTOR_TERMS = {
    "btp": ("travaux", "construction", "rehabilitation", "voirie", "genie civil", "batiment"),
    "travaux publics": ("btp", "voirie", "genie civil", "travaux routiers"),
    "bureau d etudes": ("etude", "ingenierie", "maitrise d oeuvre"),
    "bureaux d etudes": ("etude", "ingenierie", "maitrise d oeuvre"),
}
MISSING_NAME = {"", "inconnu", "non renseigne", "non disponible", "non attribue", "infructueux"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def read_page(offset):
    query = urlencode({"pays": "SN", "type": AWARD, "limit": PAGE_SIZE, "offset": offset})
    request = Request(f"{ENDPOINT}?{query}", headers={"Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=6) as response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
        if len(payload) > MAX_RESPONSE_BYTES:
            raise ValueError
        page = json.loads(payload)
        if (not isinstance(page, dict) or page.get("pays") != "SN" or page.get("offset") != offset
                or not isinstance(page.get("items"), list) or len(page["items"]) > PAGE_SIZE):
            raise ValueError
        next_offset = page.get("suivant")
        if next_offset is not None and (type(next_offset) is not int
                                        or not offset < next_offset <= offset + PAGE_SIZE):
            raise ValueError
        return page["items"], next_offset
    except (OSError, ValueError, RecursionError):
        raise ResearchError("Le référentiel Appeldoffres est indisponible ou son format a changé.") from None


def display(value, limit):
    return " ".join(value.split())[:limit].strip() if isinstance(value, str) else ""


def shortlist(mission, sources):
    sector = normalize(mission["sector"])
    terms = (sector, *SECTOR_TERMS.get(sector, ()))
    seen, checked, offset = {}, 0, 0
    for _ in range(MAX_PAGES):
        items, offset = read_page(offset)
        checked += len(items)
        for item in items:
            if not isinstance(item, dict) or item.get("type") != AWARD:
                continue
            name = display(item.get("entreprise"), 220)
            identity = normalize(name)
            if identity in MISSING_NAME or len(identity) < 2 or CONTACT_DATA.search(name):
                continue
            public_url = display(item.get("url"), 2001)
            try:
                url, _ = public_source(public_url, sources)
            except ImportProblem:
                continue
            title = display(item.get("objet"), 435)
            activity = display(item.get("secteur"), 100)
            subject = normalize(f"{activity} {title} {display(item.get('typeMarche'), 100)}")
            match = next((term for term in terms if term and re.search(r"\b" + re.escape(term) + r"\b", subject)), None)
            if match is None:
                continue
            date_value = display(item.get("date"), 30)
            raw_year = date_value[:4]
            year = raw_year if re.fullmatch(r"20\d{2}", raw_year) and int(raw_year) <= date.today().year else ""
            reference = display(item.get("reference"), 160)
            publisher = display(item.get("source"), 160)
            status = normalize(display(item.get("etat"), 100))
            kind = (" provisoire" if "provisoire" in status else
                    " définitive" if "definitive" in status else "")
            fact = f"Le référentiel cite cette organisation dans une attribution publiée{kind}"
            if title and not CONTACT_DATA.search(title):
                fact += f" pour « {title} »"
            fit = f"Correspondance avec le secteur recherché d’après la publication (« {match} »)."
            row = (identity, name, activity, url, f"{fact}.", fit, year, reference, publisher)
            priority = (int(year or 0), match == sector)
            if identity not in seen or priority > seen[identity][0]:
                seen[identity] = (priority, row)
        if offset is None:
            break
    ranked = sorted(seen.values(), key=lambda candidate: (-candidate[0][0], -candidate[0][1], candidate[1][0]))
    return [candidate[1] for candidate in ranked[:mission["result_limit"]]], checked
